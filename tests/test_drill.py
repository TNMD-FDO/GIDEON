"""Backup-drill orchestration contracts over a dict-backed host seam."""

import argparse
import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]
from derivedstores_fake import (
    LayoutStores,
    empty_store_secrets,
    level_store_result,
    matters_generation,
    opensearch_snapshot_entry,
    recovery_store_result,
)
from forms_harness import assert_logs_fix, command_form
from test_drillturn import ELAPSED, END, _body, _event, _head
from test_index_level import generation
from test_pgbackrest import info_json
from test_render import EXAMPLE, artifact_source_files, declared_source_files
from test_stores import OWUI_LARGE_OBJECT_FENCE

from gideon.evaluation.turns import doorclient
from gideon.host import (
    backuplock,
    backuproots,
    backupset,
    cas,
    derivedstores,
    drill,
    drillturn,
    nogpu,
    owui,
    pgbackrest,
    protectedcopy,
    report,
    sshtarget,
    stack,
    stores,
    worker,
)
from gideon.host.index import bindingcheck, reserve
from gideon.host.index.record import DemotionOutcome, GenerationRow
from gideon.host.render import ARTIFACTS
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.drill import (
    DRILL_OPENSEARCH_DATA_ROOT,
    DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
    DRILL_PROTECTED_ROOT,
    DRILL_QDRANT_DATA_ROOT,
    DRILL_QDRANT_SNAPSHOTS_ROOT,
    DRILL_ROOT,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_ROOT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_SNAPSHOTS_ROOT,
)
from gideon.host.render.owui import OWUI_DATA_DIR
from gideon.host.render.pgbackrest import (
    CIPHER_REPOSITORY_ROOT,
    PLAIN_REPOSITORY_ROOT,
    REPOSITORY_CIPHER,
    REPOSITORY_PATH,
)
from gideon.host.render.qdrant import (
    QDRANT_DATA_ROOT,
    QDRANT_SERVICE_NAME,
    QDRANT_SNAPSHOTS_ROOT,
)
from gideon.host.render.services.postgres import POSTGRES_SHM_SIZE_BYTES
from gideon.host.render.stackroots import DRILL_STACK
from gideon.host.render.systemd import (
    DRILL_ENGINE_WAIT_SECONDS,
    DRILL_RETRY_CALENDAR,
    DRILL_RETRY_TIME,
    NIGHTLY_SERVICE_UNIT,
)
from gideon.host.report import Problem, StageResult
from gideon.host.steps.disk import data_directory_permissions
from gideon.host.sysio import Command, Host, PathLike
from gideon.turn import events
from gideon.turn.states import State, TurnFailure

ROOT = Path(__file__).resolve().parent.parent
RENDERED = "/etc/gideon/rendered"
SITE_PATH = "/etc/gideon/site.yaml"
PROTECTED_PATH = "/fictitious/protected copies"
COPY = "fictitious protected copy"
SET_LABEL = "20260902T110000Z"
NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)
NIGHTLY_STATE_ARGV = ("systemctl", "show", "--property=ActiveState", "--value", NIGHTLY_SERVICE_UNIT)
TARBALL = b"drill tarball"
TARBALL_SHA256 = hashlib.sha256(TARBALL).hexdigest()
CANONICAL_TEXT = "fictitious café Ω canonical text"
STORE_OBJECTS = {hashlib.sha256(data).hexdigest(): data for data in (b"fictitious source", CANONICAL_TEXT.encode())}
STORE_LISTING = "".join(f"{name}\t{len(data)}\n" for name, data in sorted(STORE_OBJECTS.items()))
STORE_PIN = backupset.ListingPin(
    "data-bulk-cas.listing", len(STORE_LISTING), hashlib.sha256(STORE_LISTING.encode()).hexdigest(),
    len(STORE_OBJECTS), sum(map(len, STORE_OBJECTS.values())),
)
DOCUMENT_ID = hashlib.sha256(b"fictitious document").hexdigest()
GENERATION_MIGRATION = next((ROOT / "migrations").glob("*_index_generations.sql"))
GIDEON_IDS = backupset.AccountIds(4201, 4202)
SNAPSHOT_METADATA = "fictitious snapshot metadata from a store"
TURN_TEXT = "fictitious passage and answer text from the drill"
RECIPIENT = "age1" + "a" * 58
AGE_HEADER = (
    b"age-encryption.org/v1\n"
    b"-> X25519 abcdef\n"
    b"wrapped-key\n"
    b"--- mac\n"
    b"ciphertext"
)
AGE_HEADER_TWO = (
    b"age-encryption.org/v1\n"
    b"-> X25519 abcdef\n"
    b"wrapped-key\n"
    b"-> X25519 ghijkl\n"
    b"wrapped-key\n"
    b"--- mac\n"
    b"ciphertext"
)

SITE = f"""\
office:
  name: Test Office
  short_name: TEST
  timezone: Etc/UTC
hostname: gideon.test
lan_cidrs: [192.0.2.0/24]
jurisdiction: {json.dumps(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))["jurisdiction"])}
auth:
  ldap:
    host: ad.test
backup:
  target:
    host: nas.test
    path: /backup/snapshots
alerts:
  smtp:
    host: smtp.test
    from: gideon@test
  recipients: [csa@test]
"""

TEMPLATE_PATHS = tuple(
    dict.fromkeys(
        path
        for artifact in ARTIFACTS
        for path in artifact.template_paths
    )
)


def completed(
    argv: Sequence[str], *, returncode: int = 0, stdout: str = "", stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


def _door_lines(*records: Mapping[str, object]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def _turn_failure(state: State) -> str:
    failure = TurnFailure(state)
    return _door_lines(_head(failure.status, "application/json"), _body(failure.to_body()), ELAPSED)


def _turn_answer(end: events.EndWord = "complete") -> str:
    return _door_lines(
        _head(200, "text/event-stream"),
        _event(events.passage(
            1, "fictitious-chunk", 1, name=TURN_TEXT, citation=TURN_TEXT, document=TURN_TEXT,
            payload={"doc_id": "fictitious-opinion", "section_type": "majority", "case": "99001", "writing": "majority"},
        )),
        _event(events.answer(TURN_TEXT, end, {})), END, ELAPSED,
    )


def entry(path: str, *, digest: str = "a" * 64) -> backupset.Entry:
    return backupset.Entry(path, "f", 10, 1000, 1000, 0o644, 100.0, digest)


def make_manifest(*, snapshots: Sequence[str] = ()) -> backupset.Manifest:
    return backupset.Manifest(
        1,
        SET_LABEL,
        backupset.Kind.NIGHTLY,
        NOW - timedelta(hours=2),
        NOW - timedelta(hours=1),
        "0.0.18",
        os.fspath(ROOT),
        "commit",
        "gideon.test",
        None,
        "20260902-110000F",
        "full",
        NOW - timedelta(hours=1),
        {
            "gideon": {"public.users": 2},
            "openwebui": {"public.files": 1},
        },
        {
            "etc-gideon": (entry("config.yaml"),),
            "checkout": (entry("gideon/__init__.py"),),
            "data-registry": (entry("image.blob"),),
            "data-bulk-openwebui": (entry("uploads/data.bin"),),
            CIPHER_REPOSITORY_ROOT: (entry("backup.info"),),
            **{
                root.name: (entry("fictitious-snapshot"),)
                for root in backupset.inventory_roots(os.fspath(ROOT))
                if root.source in snapshots
            },
        },
        TARBALL_SHA256,
        (RECIPIENT, "age1" + "b" * 58),
        backupset.LinkVerdict(1, 1),
        "b" * 64,
        listings={"data-bulk-cas": STORE_PIN},
    )


STORE_COPY = backupset.store_copy(backupset.STAGING, backupset.set_dir(SET_LABEL), make_manifest(), "data-bulk-cas")


class FakeClient:
    def __init__(self, ready: bool) -> None:
        self.ready = ready

    def request(self, method: str, path: str) -> owui.Response:
        del method, path
        return owui.Response(200, {"status": self.ready})


class FakeHost:
    """A recording Host with files and command outcomes in dictionaries."""

    def __init__(
        self,
        *,
        manifest: backupset.Manifest | None = None,
        euid: int = 0,
        leftover: bool = False,
        fail_audit: bool = False,
        protected_path: str | None = None,
        protected_listing: tuple[int, str] = (0, ""),
        fail_tarball: bool = False,
        fail_age_probe: bool = False,
        fail_verify: bool = False,
        fail_postgres: bool = False,
        fail_counts: bool = False,
        fail_inventory: bool = False,
        planted_object: bool = False,
        fail_listing_pin: bool = False,
        no_gpu: bool = False,
        generations: Sequence[GenerationRow] = (),
        has_index_generations: bool = True,
    ) -> None:
        self.manifest = manifest or make_manifest()
        self.euid = euid
        self.fail_audit = fail_audit
        self.protected_listing = protected_listing
        self.free_bytes = 200
        self.transferred_bytes = 73
        self.fetch_code = 0
        self.fetch_error: Exception | None = None
        self.fail_cleanup = False
        self.snapshot_files: dict[str, str] = {}
        self.stray_store_file: str | None = None
        self.snapshot_bytes: dict[str, bytes] = {}
        self.verify_documents: list[str] = []
        self.protected_failure = ""
        self.fetched = False
        self.fail_tarball = fail_tarball
        self.fail_age_probe = fail_age_probe
        self.fail_verify = fail_verify
        self.repository_info = info_json()
        self.fail_postgres = fail_postgres
        self.fail_counts = fail_counts
        self.fail_inventory = fail_inventory
        self.fail_down = False
        self.nightly_reply = (0, "inactive\n")
        self.counts = {database: dict(counts) for database, counts in self.manifest.row_counts.items()}
        self.tables = {database: set(counts) for database, counts in self.counts.items()}
        self.count_output: dict[str, str] = {}
        self.chunk: tuple[str, ...] | None = (
            hashlib.sha256(b"fictitious chunk").hexdigest(), DOCUMENT_ID,
            hashlib.sha256(CANONICAL_TEXT.encode()).hexdigest(), "11", "17",
            hashlib.sha256(CANONICAL_TEXT[11:17].encode()).hexdigest(), "3",
        )
        self.fail_listing_pin = fail_listing_pin
        self.running: set[str] = set()
        self.locks: dict[str, str] = {}
        self.inaccessible_locks: set[str] = set()
        self.lock_events: list[tuple[str, str, int]] = []
        self.lock_records: list[str] = []
        self.door_replies = [(0, _turn_failure(State.NO_LIVE_GENERATION)), (0, _turn_answer())]
        self.turn_ids: list[str] = []
        self.turn_row_ids: list[str] = []
        self.turn_row: drillturn.TurnRow | None = drillturn.TurnRow(drillturn.COMPLETE_END, None, 2)
        self.turn_row_delay = 0
        self.recovery_polls_remaining = 0
        self.generations = {row.gen_id: row for row in generations}
        self.tenant: str | None = None
        self.bindings: list[list[object]] = []
        self.matter_stores = LayoutStores()
        self.fail_selection = False
        self.has_index_generations = has_index_generations
        self.copied_snapshots: set[str] = set()
        self.index_counts: dict[str, dict[str, int | None]] = {
            QDRANT_SERVICE_NAME: {}, OPENSEARCH_SERVICE_NAME: {},
        }
        self.index_aliases: dict[str, dict[str, tuple[str, ...]]] = {}
        self.documents = [(DOCUMENT_ID, *STORE_OBJECTS)]
        self.store_copy = backupset.store_copy(backupset.STAGING, backupset.set_dir(SET_LABEL), self.manifest, "data-bulk-cas")
        self.object_bytes = {os.fspath(cas.object_path(name, self.store_copy)): data for name, data in STORE_OBJECTS.items()}
        if planted_object:
            planted_path = os.fspath(cas.object_path(sorted(STORE_OBJECTS)[0], self.store_copy))
            self.object_bytes[planted_path] = b"x" * len(self.object_bytes[planted_path])
        self.calls: list[
            tuple[tuple[str, ...], str | None, str | None, float | None]
        ] = []
        self.writes: list[tuple[str, str, int]] = []
        self.mkdir_calls: list[tuple[str, int]] = []
        self.chmod_calls: list[tuple[str, int]] = []
        self.lchown_calls: list[tuple[str, int, int]] = []
        self.snapshot_links: dict[str, backupset.Entry] = {}
        self.fail_owner: str | None = None
        self.chown_calls: list[tuple[str, int, int]] = []
        self.files: dict[str, str] = {
            SITE_PATH: SITE,
            os.path.join(RENDERED, "compose.yaml"): "services: {}\n",
            "/usr/bin/bash": "",
            os.path.join(
                backupset.set_dir(SET_LABEL), backupset.MANIFEST_NAME
            ): self.manifest.to_json(),
        }
        if protected_path is not None:
            self.files[SITE_PATH] = SITE.replace(
                "    path: /backup/snapshots\n",
                f"    path: /backup/snapshots\n    protected_path: {json.dumps(protected_path)}\n",
            )
        self.files[os.path.join(backupset.set_dir(SET_LABEL), STORE_PIN.file)] = STORE_LISTING
        if leftover:
            self.files[os.path.join(DRILL_ROOT, "compose.yaml")] = "old\n"
        for relative in ("host.lock", "images.lock", "models.lock"):
            path = ROOT / relative
            self.files[os.fspath(path)] = path.read_text(encoding="utf-8")
        for relative in TEMPLATE_PATHS:
            path = ROOT / "compose" / relative
            self.files[os.fspath(path)] = path.read_text(encoding="utf-8")
        self.files.update(artifact_source_files())
        self.files.update(declared_source_files())
        self.files.update(empty_store_secrets())
        courts_path = ROOT / "courts.yaml"
        self.files[str(courts_path)] = courts_path.read_text(encoding="utf-8")
        self.files[str(GENERATION_MIGRATION)] = GENERATION_MIGRATION.read_text(encoding="utf-8")
        if no_gpu:
            self.files[str(nogpu.NO_GPU_PATH)] = "fictitious no-GPU marker"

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
        del check, env
        command = tuple(argv)
        self.calls.append(
            (command, input, None if cwd is None else os.fspath(cwd), timeout)
        )
        if command and command[0] == "docker" and "gideon_audit" in command:
            return completed(command, returncode=int(self.fail_audit))
        if command[0] == "ssh":
            code, listing = self.protected_listing
            return completed(command, returncode=code, stdout=listing, stderr=command[-1] if code else "")
        if command[:4] == ("stat", "-c", "%f", "--"):
            kinds = (
                "81a4" if path in self.files or path.endswith("/" + backupset.TARBALL_NAME) else "41ed"
                for path in command[4:]
            )
            return completed(command, stdout="".join(f"{kind}\n" for kind in kinds))
        if command == (*reserve.DATA_DF_ARGV[:-1], DRILL_ROOT):
            return completed(command, stdout=f"Size Avail\n1000 {self.free_bytes}\n")
        if command[:2] == ("rm", "-rf") and command[-1].startswith(DRILL_ROOT + "/"):
            path = command[-1]
            if path == DRILL_PROTECTED_ROOT and self.fail_cleanup and any(key in self.files for key in self.snapshot_files):
                return completed(command, returncode=1, stderr="fictitious cleanup failure")
            for tree in (self.files, self.object_bytes):
                for key in tuple(tree):
                    if key == path or key.startswith(path + "/"):
                        del tree[key]
            return completed(command)
        if command[:2] == ("rsync", "-aH"):
            if "--dry-run" not in command:
                self.fetched = True
                self.files.update(self.snapshot_files)
                self.object_bytes.update(self.snapshot_bytes)
                self.fail_tarball = self.protected_failure == "tarball"
                self.fail_verify = self.protected_failure == "verify"
                self.fail_postgres = self.protected_failure == "postgres"
                self.fail_counts = self.protected_failure == "counts"
                if self.protected_failure == "cas-walk":
                    self.documents = [(DOCUMENT_ID, hashlib.sha256(b"fictitious absent object").hexdigest(), "")]
                self.fail_down = self.protected_failure == "teardown"
                if self.fetch_error:
                    raise self.fetch_error
                if self.fetch_code:
                    return completed(command, returncode=self.fetch_code, stdout=command[-2], stderr=command[-2])
            return completed(
                command, stdout=f"Total file size: 100 bytes\nTotal transferred file size: {self.transferred_bytes} bytes\n",
            )
        if command == NIGHTLY_STATE_ARGV:
            returncode, stdout = self.nightly_reply
            return completed(command, returncode=returncode, stdout=stdout)
        if self.fail_down and command == tuple(stack.compose_argv(DRILL_ROOT, "down", "-v", "--remove-orphans")):
            return completed(command, returncode=1, stderr="fictitious compose teardown failure")
        if "id" in command:
            value = "1000" if "-u" in command else "1001"
            return completed(command, stdout=value + "\n")
        if command == ("getent", "group", "gideon"):
            return completed(command, stdout=f"gideon:x:{GIDEON_IDS.gid}:\n")
        if command == ("getent", "passwd", "gideon"):
            return completed(command, stdout=f"gideon:x:{GIDEON_IDS.uid}:{GIDEON_IDS.gid}::/home/gideon:/bin/bash\n")
        if command[:2] == ("rsync", "-a"):
            if command[-1].rstrip("/") in (DRILL_QDRANT_SNAPSHOTS_ROOT, DRILL_OPENSEARCH_SNAPSHOTS_ROOT):
                self.copied_snapshots.add(command[-1].rstrip("/"))
            return completed(command)
        if command[:1] == ("find",) and command[2:] == ("-printf", backupset.FIND_FORMAT):
            base = command[1].rstrip("/") + "/"
            listing = "".join(
                f"f\t{len(data)}\t1000\t1000\t644\t100.0\t{path.removeprefix(base)}\0"
                for path, data in self.object_bytes.items() if path.startswith(base)
            )
            if self.fetched:
                for path, link in self.snapshot_links.items():
                    if path.startswith(base):
                        listing += (
                            f"l\t{link.size}\t{link.uid}\t{link.gid}\t{link.mode:o}\t{link.mtime}\t{link.path}\0"
                        )
            return completed(command, stdout=listing)
        if command[:2] == ("find", "."):
            if "-quit" in command and self.fetched and self.stray_store_file:
                return completed(command, stdout=f"./{self.stray_store_file}\n")
            if "-fprintf" in command:
                assert cwd is not None
                path = command[command.index("-fprintf") + 1]
                self.files[path] = "".join(
                    f"{os.path.basename(name)}\t{len(data)}\n"
                    for name, data in self.object_bytes.items()
                    if name.startswith(os.fspath(cwd) + "/")
                )
            return completed(command)
        if command[:3] == ("env", "LC_ALL=C", "sort"):
            path = command[-1]
            self.files[path] = "".join(line + "\n" for line in sorted(self.files[path].splitlines()))
            return completed(command)
        if command and command[0] == "awk":
            lines = self.files[command[-1]].splitlines()
            total = sum(int(line.split("\t")[1]) for line in lines)
            return completed(command, stdout=f"{len(lines)} {total}\n")
        if command and command[0] == "sha256sum":
            if len(command) > 1 and command[1] == "-c":
                assert input is not None and cwd is not None
                check_lines: list[str] = []
                failed = False
                for line in input.splitlines():
                    name, path = line.split("  ", 1)
                    data = self.read_bytes(os.path.join(os.fspath(cwd), path))
                    okay = hashlib.sha256(data).hexdigest() == name
                    failed |= not okay
                    check_lines.append(f"{path}: {'OK' if okay else 'FAILED'}\n")
                return completed(command, returncode=int(failed), stdout="".join(check_lines))
            path = command[-1]
            if path.endswith(".listing"):
                digest = hashlib.sha256(self.files[path].encode()).hexdigest()
                if self.fail_listing_pin:
                    digest = hashlib.sha256(b"fictitious mismatched listing").hexdigest()
                return completed(command, stdout=f"{digest}  {path}\n")
            digest = "0" * 64 if self.fail_tarball else TARBALL_SHA256
            return completed(command, stdout=f"{digest}  {path}\n")
        if command[:2] == ("bash", "-c"):
            return completed(
                command,
                returncode=int(self.fail_age_probe),
                stdout="" if self.fail_age_probe else base64.b64encode(AGE_HEADER_TWO).decode(),
            )
        if "pgbackrest" in command and "verify" in command:
            self.verify_documents.append(self.files[os.path.join(DRILL_ROOT, "compose.yaml")])
            return completed(command, returncode=int(self.fail_verify), stdout="status: error\n" if self.fail_verify else "status: ok\n")
        if "pgbackrest" in command and "info" in command and "--output=json" in command:
            return completed(command, stdout=self.repository_info)
        if "pgbackrest" in command and "restore" in command:
            return completed(command, returncode=int(self.fail_postgres))
        if command[:2] == ("docker", "compose") and "up" in command:
            self.running.update(command[command.index("-d") + 1 :])
            return completed(command)
        if command and command[0] == "docker" and "ps" in command:
            return completed(
                command,
                stdout=json.dumps([
                    {"Service": service, "State": "running", "Health": "healthy"}
                    for service in sorted(self.running)
                ]),
            )
        if doorclient.__name__ in command:
            assert set(self.index_counts) | {API_SERVICE_NAME} <= self.running
            assert backuplock.ENGINE_LOCK.path in self.locks
            assert input is not None
            message_id = json.loads(input)["body"]["message_id"]
            assert message_id not in self.turn_ids
            self.turn_ids.append(message_id)
            returncode, stdout = self.door_replies[len(self.turn_ids) - 1]
            return completed(command, returncode=returncode, stdout=stdout, stderr=TURN_TEXT)
        if "psql" in command and "-d" in command:
            database = command[command.index("-d") + 1]
            if "gideon_audit" in command:
                return completed(command)
            if input is not None and "pg_stat_user_tables" in input:
                assert "ON_ERROR_STOP=1" in command
                assert input == "SELECT schemaname||'.'||relname FROM pg_stat_user_tables ORDER BY schemaname, relname;\n"
                return completed(command, returncode=int(self.fail_inventory), stdout="".join(table + "\n" for table in sorted(self.tables[database])))
            if input is not None and "SELECT row_to_json(held)" in input:
                assert command == tuple(worker.psql_argv(DRILL_ROOT))
                name = input.splitlines()[0].removeprefix("\\set v_name '").removesuffix("'")
                row = self.generations[name]
                assert row.collection == "matters" and row.state == "live"
                self.generations[name] = replace(
                    row, state="building", lexical_built_at=None, dense_built_at=None, built_at=None, promoted_at=None,
                )
                return completed(command, stdout=json.dumps(asdict(self.generations[name])) + "\n")
            if input is not None and "FROM public.kb_documents" in input:
                assert command == tuple(worker.psql_argv(DRILL_ROOT))
                if "ORDER BY greatest(" in input:
                    return completed(command, returncode=int(self.fail_selection), stdout=json.dumps(self.tenant) + "\n")
                assert self.tenant and input.startswith(worker.bind("tenant", self.tenant))
                return completed(command, stdout="".join(json.dumps(row) + "\n" for row in self.bindings))
            if input is not None and "FROM public.procrastinate_jobs" in input:
                assert command == tuple(worker.psql_argv(DRILL_ROOT))
                assert self.tenant and input.startswith(worker.bind("tenant", self.tenant))
                return completed(command)
            if input is not None and "pg_terminate_backend" in input:
                return completed(command, stdout="0\n0\n")
            if database == "openwebui" and input == stores._owner_revoke_sql():
                return completed(command)
            if input is not None and "count(*)" in input:
                assert "ON_ERROR_STOP=1" in command
                requested = [line.split("'")[1] for line in input.splitlines()]
                output = self.count_output.get(database, "".join(f"{table}|{self.counts[database][table]}\n" for table in requested))
                return completed(command, returncode=int(self.fail_counts), stdout=output)
            if input is not None and "FROM chunks" in input:
                assert "ON_ERROR_STOP=1" in command
                assert "JOIN documents d ON d.doc_id = c.doc_id" in input
                assert "ORDER BY c.chunk_id LIMIT 1" in input
                return completed(command, stdout="" if self.chunk is None else "|".join(self.chunk) + "\n")
            if input is not None and "FROM documents" in input:
                assert "ON_ERROR_STOP=1" in command
                assert "coalesce(sha256, '')" in input
                assert "coalesce(canonical_text_sha256, '')" in input
                assert "WHERE sha256 IS NOT NULL OR canonical_text_sha256 IS NOT NULL" in input
                return completed(command, stdout="".join("|".join(row) + "\n" for row in self.documents))
            assert input is not None
            return self._put_back_sql(command, input)
        if command[:2] == ("find", DRILL_QDRANT_SNAPSHOTS_ROOT):
            assert DRILL_QDRANT_SNAPSHOTS_ROOT in self.copied_snapshots
            return completed(command, stdout="".join(f"{name}/fictitious.snapshot\0" for name in self.generations))
        if input is not None and any(
            command[:len(prefix)] == prefix
            for prefix in (tuple(stack.exec_argv(DRILL_ROOT, name)) for name in self.index_counts)
        ):
            return self._store_reply(command, input)
        return completed(command)

    def _put_back_sql(self, command: tuple[str, ...], sql: str) -> subprocess.CompletedProcess[str]:
        assert str(Path(DRILL_ROOT) / "compose.yaml") in command
        if "FROM public.turn_log" in sql:
            match = re.fullmatch(r"\\set v_message_id '([^']+)'", sql.splitlines()[0])
            assert match is not None
            message_id = match[1]
            assert len(self.turn_ids) == 2 and message_id == self.turn_ids[-1]
            self.turn_row_ids.append(message_id)
            if self.turn_row is None or len(self.turn_row_ids) <= self.turn_row_delay:
                return completed(command)
            return completed(command, stdout=json.dumps(asdict(self.turn_row)) + "\n")
        if "pg_is_in_recovery()" in sql:
            recovering = self.recovery_polls_remaining > 0
            self.recovery_polls_remaining -= int(recovering)
            return completed(command, stdout="t\n" if recovering else "f\n")
        if "pg_last_xact_replay_timestamp()" in sql:
            assert self.recovery_polls_remaining == 0
            return completed(command, stdout="\t0/3000000\t000000010000000000000002\t16777216\n")
        if "FROM pg_roles" in sql:
            return completed(command, stdout="".join(f"{role.name}\n" for role in stores.ROLE_SPECS))
        if sql.startswith("SELECT datname FROM pg_database"):
            return completed(command, stdout="".join(f"{database.name}\n" for database in stores.DATABASE_SPECS))
        if "FROM schema_migrations" in sql:
            return completed(command, stdout=GENERATION_MIGRATION.stem + "\n" if self.has_index_generations else "")
        if "INSERT INTO schema_migrations" in sql:
            assert GENERATION_MIGRATION.stem in sql
            self.has_index_generations = True
            return completed(command)
        if sql == OWUI_LARGE_OBJECT_FENCE:
            return completed(command)
        if sql.startswith(("CREATE TABLE IF NOT EXISTS schema_migrations", "GRANT ", "ALTER ROLE ", "REVOKE ", "DO $$")):
            return completed(command)
        if "FROM public.index_generations" in sql and "ORDER BY gen_id;" in sql:
            assert "WHERE collection = 'caselaw' AND state = 'live'" in sql
            if not self.has_index_generations:
                return completed(command, returncode=1)
            return completed(command, stdout="".join(
                f"{row.gen_id}\n" for row in self.generations.values()
                if row.collection == "caselaw" and row.state == "live"
            ))
        if "SELECT row_to_json(generation)" in sql:
            return completed(command, stdout="".join(json.dumps(asdict(row)) + "\n" for row in self.generations.values()))
        if "DO $demotion$" in sql:
            payload = json.loads(sql.splitlines()[0].removeprefix("\\set v_payload '").removesuffix("'"))
            row = self.generations[payload["name"]]
            outcome = DemotionOutcome(row.gen_id, row.state, payload["lexical_short"], payload["dense_short"])
            self.generations[row.gen_id] = replace(
                row, state="building", built_at=None, promoted_at=None,
                lexical_built_at=None if outcome.lexical_cleared else row.lexical_built_at,
                dense_built_at=None if outcome.dense_cleared else row.dense_built_at,
            )
            return completed(command, stdout=json.dumps(asdict(outcome)) + "\n")
        raise AssertionError(f"unexpected psql statement: {sql}")

    def _store_reply(self, command: tuple[str, ...], request: str) -> subprocess.CompletedProcess[str]:
        level_reply = level_store_result(
            command, request, DRILL_ROOT, counts=self.index_counts, aliases=self.index_aliases,
        )
        if level_reply is not None:
            return level_reply

        if any(row.collection == "matters" and row.gen_id in request for row in self.generations.values()) and any(
            path in request for path in ("/points/", "/_refresh", "/_search", "/_delete_by_query", "/_count")
        ):
            reply = self.matter_stores.result(command, request, DRILL_ROOT, files=self.files)
            assert reply is not None
            return reply

        snapshot = opensearch_snapshot_entry(
            "fictitious-snapshot", 1, "SUCCESS", total=1, successful=1, failed=0, indices=tuple(self.generations),
        )
        snapshot["metadata"] = SNAPSHOT_METADATA
        recovered = recovery_store_result(command, request, DRILL_ROOT, opensearch_snapshots=(snapshot,))
        assert recovered is not None
        if QDRANT_SERVICE_NAME in command:
            name = request.split("/", 3)[2]
            row = self.generations[name]
            self.index_counts[QDRANT_SERVICE_NAME][name] = (
                len(self.matter_stores.points) if row.collection == "matters" else row.counts["dense_total"]
            )
        elif "_restore?wait_for_completion=true" in request:
            assert DRILL_OPENSEARCH_SNAPSHOTS_ROOT in self.copied_snapshots
            self.index_counts[OPENSEARCH_SERVICE_NAME].update({
                name: row.counts["indexed"] + row.counts["present"] if row.collection != "matters"
                else len(self.matter_stores.documents) for name, row in self.generations.items()
            })
        return recovered

    def read_pieces(self, path: PathLike, piece_size: int) -> Generator[bytes, None, None]:
        data = self.read_bytes(path)
        for start in range(0, len(data), piece_size):
            yield data[start : start + piece_size]

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key == backuplock.LOCK_TABLE:
            return "".join(f"{inode}: FLOCK ADVISORY WRITE 1 00:00:{inode} 0 EOF\n"
                           for inode, _ in enumerate(self.locks, start=1))
        if key in self.locks:
            return self.locks[key]
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def read_bytes(self, path: PathLike) -> bytes:
        key = os.fspath(path)
        if key not in self.object_bytes:
            raise FileNotFoundError(key)
        return self.object_bytes[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding
        key = os.fspath(path)
        if self.fetched and self.protected_failure == "compose" and key == os.path.join(DRILL_ROOT, "compose.yaml"):
            raise OSError("fictitious document refusal")
        self.files[key] = text
        self.writes.append((key, text, mode))

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path)
        if key == backupset.SETS_DIR:
            return [SET_LABEL]
        prefix = key + "/"
        names = {name[len(prefix):].split("/", 1)[0] for name in self.files if name.startswith(prefix)}
        if not names:
            raise FileNotFoundError(key)
        return sorted(names)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.locks:
            inode = tuple(self.locks).index(key) + 1
            return os.stat_result((0o100600, inode, 0, 1, 0, 0, 0, 0, 0, 0))
        if key == self.store_copy or any(name.startswith(key + "/") for name in self.files):
            return os.stat_result((0o40700, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        if key in self.files:
            return os.stat_result((0o100644, 0, 0, 1, 0, 0, len(self.files[key].encode()), 0, 0, 0))
        if key in self.object_bytes:
            return os.stat_result((0o100440, 0, 0, 1, 0, 0, len(self.object_bytes[key]), 0, 0, 0))
        raise FileNotFoundError(key)

    def chmod(self, path: PathLike, mode: int) -> None:
        self.chmod_calls.append((os.fspath(path), mode))

    def lchown(self, path: PathLike, uid: int, gid: int) -> None:
        self.lchown_calls.append((os.fspath(path), uid, gid))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        if self.fetched and self.protected_failure == "directory" and os.fspath(path) == os.path.join(DRILL_ROOT, "postgres"):
            raise OSError("fictitious directory refusal")
        self.chown_calls.append((os.fspath(path), uid, gid))
        if os.fspath(path) == self.fail_owner:
            raise PermissionError(errno.EACCES, f"denied {path}", path)

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del parents, exist_ok
        self.mkdir_calls.append((os.fspath(path), mode))

    def geteuid(self) -> int:
        return self.euid

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_events.append(("take", key, len(self.calls)))
        self.lock_records.append(record)
        if key in self.inaccessible_locks:
            raise PermissionError("fictitious lock access failure")
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_events.append(("release", key, len(self.calls)))
        self.locks.pop(key)


def run(
    host: FakeHost,
    *,
    ready: bool = True,
    now: datetime | None = NOW,
    clock: Callable[[], float] = lambda: 0.0,
    sleep: Callable[[float], None] = lambda seconds: None,
) -> int:
    return drill.run_backup_drill(
        argparse.Namespace(),
        host=host,
        root=ROOT,
        now=now,
        clock=clock,
        sleep=sleep,
        client_factory=lambda: cast(owui.Client, FakeClient(ready)),
    )


class Header(unittest.TestCase):
    def test_age_header_shapes(self) -> None:
        self.assertIsNone(drill.parse_age_header(AGE_HEADER, 1))
        self.assertIsNone(drill.parse_age_header(AGE_HEADER_TWO, 2))
        one_against_two = drill.parse_age_header(AGE_HEADER, 2)
        self.assertIsNotNone(one_against_two)
        assert one_against_two is not None
        self.assertIn("1 X25519", one_against_two.problem)
        self.assertIn("manifest names 2", one_against_two.problem)
        two_against_one = drill.parse_age_header(AGE_HEADER_TWO, 1)
        self.assertIsNotNone(two_against_one)
        assert two_against_one is not None
        self.assertIn("2 X25519", two_against_one.problem)
        self.assertIn("manifest names 1", two_against_one.problem)
        self.assertIsNotNone(drill.parse_age_header(b"wrong\n-> X25519 x\n---", 1))
        self.assertIsNotNone(drill.parse_age_header(b"age-encryption.org/v1\n---", 1))
        self.assertIsNotNone(
            drill.parse_age_header(b"age-encryption.org/v1\n-> X25519 x\nbody", 1)
        )


class Preconditions(unittest.TestCase):
    def test_newest_plaintext_set_refuses_before_any_drill_row(self) -> None:
        value = make_manifest()
        inventory = dict(value.inventory)
        inventory[PLAIN_REPOSITORY_ROOT] = inventory.pop(CIPHER_REPOSITORY_ROOT)
        host = FakeHost(manifest=replace(value, inventory=inventory))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(run(host), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"set {value.label} predates the repository cipher (made by release {value.release}).", err.getvalue())
        self.assertIn(f"Run {report.command('backup run --full')}, then retry.", err.getvalue())
        self.assertIn("docs/runbooks/backup-restore.md §9", err.getvalue())
        self.assertFalse(any("pgbackrest" in argv for argv, *_ in host.calls))
        self.assertEqual(host.locks, {})

    def test_refusals_name_their_fixes(self) -> None:
        cases = (
            ("root", FakeHost(euid=1000), "backup drill as root"),
            ("site", FakeHost(), "Create /etc/gideon/site.yaml"),
            ("compose", FakeHost(), "gideon apply"),
            ("bash", FakeHost(), "host provision --only host-tools"),
            ("set", FakeHost(), "backup run"),
            ("audit", FakeHost(), "logs postgres"),
        )
        cases[1][1].files.pop(SITE_PATH)
        cases[2][1].files.pop(os.path.join(RENDERED, "compose.yaml"))
        cases[3][1].files.pop("/usr/bin/bash")
        cases[4][1].files.pop(
            os.path.join(backupset.set_dir(SET_LABEL), backupset.MANIFEST_NAME)
        )
        cases[5][1].fail_audit = True
        for name, host, expected in cases:
            with self.subTest(name=name):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = run(host)
                self.assertEqual(code, 1)
                self.assertIn(expected, err.getvalue())
                self.assertEqual(host.locks, {})
                if name == "root":
                    self.assertEqual(host.lock_events, [])

    def test_naive_clock_is_refused_before_the_drill_lock(self) -> None:
        host = FakeHost()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(run(host, now=NOW.replace(tzinfo=None)), 1)
        self.assertIn("clock value must be timezone-aware", err.getvalue())
        self.assertEqual(host.lock_events, [])

    def test_second_drill_refuses_before_touching_the_first_drills_project(self) -> None:
        host = FakeHost(leftover=True)
        lock = backuplock.DRILL_LOCK.path
        holder = backuplock.Record("fictitious first drill", os.getpid() + 1, NOW)
        host.locks[lock] = holder.to_json()
        host.running = {"postgres"}
        files = dict(host.files)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(host, "read_text", side_effect=AssertionError("the context must stay unread")),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            self.assertEqual(run(host), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"the drill lock is held by {holder.command}", err.getvalue())
        self.assertIn(f"ps -p {holder.pid}", err.getvalue())
        self.assertEqual((host.files, host.running, host.calls), (files, {"postgres"}, []))
        self.assertEqual(host.locks, {lock: holder.to_json()})

    def test_drill_leaves_its_same_process_hold_in_place(self) -> None:
        host = FakeHost(no_gpu=True)
        lock = backuplock.DRILL_LOCK.path
        record = backuplock.Record("fictitious enclosing drill", os.getpid(), NOW).to_json()
        host.locks[lock] = record
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(host), 0)
        self.assertEqual(host.lock_events, [("take", lock, 0)])
        self.assertEqual(host.locks, {lock: record})

    def test_drill_releases_its_lock_on_an_exception(self) -> None:
        host = FakeHost()
        lock = backuplock.DRILL_LOCK.path

        def fail_read(path: PathLike) -> bool:
            self.assertIn(lock, host.locks)
            raise RuntimeError(f"fictitious inspection failure at {path}")

        with (
            mock.patch.object(host, "exists", side_effect=fail_read),
            self.assertRaisesRegex(RuntimeError, "fictitious inspection failure"),
        ):
            run(host)
        self.assertEqual(host.lock_events, [("take", lock, 0), ("release", lock, 0)])
        self.assertEqual(host.locks, {})


class DrillReading(unittest.TestCase):
    def _observe(
        self, host: FakeHost, *, now: datetime | None = NOW, clock: Callable[[], float] = lambda: 0.0,
        sleep: Callable[[float], None] = lambda seconds: None,
    ) -> tuple[int, str, Mapping[str, object]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(drill.audit, "write_rows", return_value=None) as writer:
            code = run(host, now=now, clock=clock, sleep=sleep)
        writer.assert_called_once()
        return code, out.getvalue(), writer.call_args.args[2][0].detail


def protected_host(label: str | None, *, code: int = 0) -> FakeHost:
    listing = f"copy\t{COPY}\t1\n"
    if label:
        listing += f"snapshot\t{COPY}\t{label}\t1\n"
    return FakeHost(protected_path=PROTECTED_PATH, protected_listing=(code, listing))


class ProtectedPass(DrillReading):
    def test_outcome_separates_the_local_result_and_protected_state(self) -> None:
        for host, expected in (
            (FakeHost(), drill.DrillOutcome(True, "unset")),
            (protected_host(None), drill.DrillOutcome(True, "no-copy")),
            (FakeHost(fail_counts=True), drill.DrillOutcome(False, "unset")),
            (FakeHost(fail_audit=True), drill.DrillOutcome(False, "not-run")),
            (FakeHost(euid=1), drill.DrillOutcome(False, "not-run")),
        ):
            with (
                self.subTest(expected=expected, audit_failure=host.fail_audit),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                outcome = drill.run_backup_drill_outcome(
                    argparse.Namespace(), host=host, root=ROOT, now=NOW,
                    client_factory=lambda: cast(owui.Client, FakeClient(True)),
                )
                self.assertEqual(outcome, expected)
                self.assertEqual(outcome.ok, expected.local_ok and expected.protected_state == "unset")
                self.assertEqual(host.locks, {})
        self.assertTrue(drill.DrillOutcome(True, "ok").ok)
        self.assertFalse(drill.DrillOutcome(False, "ok").ok)

    def test_failed_audit_write_fails_the_local_exit_and_keeps_the_pass_state(self) -> None:
        with (
            mock.patch.object(drill.audit, "write_rows", return_value="fictitious write refusal") as writer,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            outcome = drill.run_backup_drill_outcome(
                argparse.Namespace(), host=FakeHost(), root=ROOT, now=NOW,
                client_factory=lambda: cast(owui.Client, FakeClient(True)),
            )
        writer.assert_called_once()
        self.assertEqual(writer.call_args.args[2][0].detail["result"], "pass")
        self.assertEqual(outcome, drill.DrillOutcome(False, "unset"))
        self.assertFalse(outcome.ok)

    def test_unset_does_no_work(self) -> None:
        host = FakeHost()
        context = drill._context(host, rendered_dir=RENDERED, site_path=SITE_PATH, checkout=ROOT)
        assert context is not None
        host.calls.clear()
        clock = mock.Mock(side_effect=AssertionError("unexpected clock read"))
        stage, record = drill._protected_stage(
            host, context, rendered_dir=RENDERED, now=NOW, clock=clock, sleep=mock.Mock(),
        )
        self.assertTrue(stage.ok)
        self.assertEqual(stage.detail, protectedcopy.protected_unset_sentence())
        self.assertTrue(record.passed)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.writes, [])
        self.assertEqual(host.mkdir_calls, [])
        clock.assert_not_called()
        code, output, detail = self._observe(host, clock=clock)
        self.assertEqual(code, 0)
        self.assertIn("protected: ok", output)
        self.assertFalse(any(call[0][0] == "ssh" for call in host.calls))
        self.assertEqual(detail["protected"], {
            "state": "unset", "snapshot_label": None, "snapshot_age_hours": None,
            "set_label": None, "checks": {}, "seconds": {"fetch": None, "total": None},
            "fetched_bytes": None,
        })

    def test_selection_keeps_the_local_reading_and_target_private(self) -> None:
        _, _, local = self._observe(FakeHost())
        age = protectedcopy.PROTECTED_MAX_AGE_HOURS + 1
        stale = backupset.nightly_label(NOW - timedelta(hours=age))
        for state, code, label in (
            ("unreadable", 1, SET_LABEL), ("no-copy", 0, None),
            ("stale", 0, stale), ("failed", 0, SET_LABEL),
        ):
            with self.subTest(state=state):
                host = protected_host(label, code=code)
                with mock.patch.object(
                    drill._ProtectedPass, "audit_detail", autospec=True, side_effect=drill._ProtectedPass.audit_detail,
                ) as project:
                    exit_code, output, detail = self._observe(host)
                self.assertEqual(exit_code, 1)
                self.assertIn(f"protected: refuse — {state}", output)
                if state == "failed":
                    self.assertIn("space pass", output)
                    self.assertIn(drill._protected_pass_fix(), output)
                else:
                    self.assertIn(protectedcopy.protected_fix("backup drill"), output)
                for key in ("result", "checks", "seconds", "duration_s"):
                    self.assertEqual(detail[key], local[key])
                record, = project.call_args.args
                self.assertEqual(record.state, state)
                self.assertEqual(record.checks["select"], "pass" if state == "failed" else "failed")
                self.assertEqual(detail["protected"], record.audit_detail())
                if state == "stale":
                    self.assertEqual(record.snapshot_label, stale)
                    self.assertEqual(record.snapshot_age_hours, age)
                    self.assertIn(stale, output)
                target = yaml.safe_load(host.files[SITE_PATH])["backup"]["target"]
                for value in (COPY, PROTECTED_PATH, target["host"]):
                    for text in (output, repr(detail), repr(record)):
                        self.assertNotIn(value, text)

    def test_local_finish_precedes_selection_even_after_a_local_failure(self) -> None:
        host = FakeHost(fail_counts=True, protected_path=PROTECTED_PATH)
        finished = NOW + timedelta(seconds=17)
        with (
            mock.patch.object(drill, "aware_now", return_value=NOW),
            mock.patch.object(drill, "datetime", wraps=datetime) as dates,
        ):
            dates.now.side_effect = (finished, finished + timedelta(hours=1))
            code, output, detail = self._observe(host, now=None, clock=mock.Mock(side_effect=(1.0, 61.0)))
        self.assertEqual(code, 1)
        self.assertIn("protected: refuse — no-copy", output)
        self.assertEqual(detail["result"], "failed")
        self.assertEqual(detail["duration_s"], (finished - NOW).total_seconds())
        self.assertEqual(cast(dict[str, object], detail["protected"])["seconds"], {"fetch": None, "total": 60.0})

    def test_either_failed_teardown_prevents_selection(self) -> None:
        for leftover in (True, False):
            with self.subTest(leftover=leftover):
                host = FakeHost(leftover=leftover, protected_path=PROTECTED_PATH)
                host.fail_down = True
                code, output, detail = self._observe(host)
                self.assertEqual(code, 1)
                self.assertNotIn("protected:", output)
                self.assertFalse(any(call[0][0] == "ssh" for call in host.calls))
                self.assertEqual(cast(dict[str, object], detail["protected"])["state"], "not-run")


def snapshot_host(*, listed: str = SET_LABEL, snapshot: str | None = None, newest: str = SET_LABEL) -> FakeHost:
    host = protected_host(listed)
    push = backupset.PushRecord(snapshot or listed, NOW, newest, NOW)
    set_path = os.path.join(backupset.sets_dir(DRILL_PROTECTED_ROOT), SET_LABEL)
    data = b"fictitious fetched data"
    digest = hashlib.sha256(data).hexdigest()
    inventory = {
        name: tuple(replace(item, size=len(data), sha256=digest) for item in entries)
        for name, entries in host.manifest.inventory.items()
    }
    manifest = replace(host.manifest, inventory=inventory)
    ref = backupset.SetRef(manifest.label, set_path, manifest.finished, True, manifest)
    for root in backuproots.held(host, backupset.inventory_roots(manifest.checkout), ref):
        for item in root.entries:
            host.snapshot_bytes[os.path.join(root.copy, item.path)] = data
    store = backupset.store_copy(DRILL_PROTECTED_ROOT, set_path, manifest, "data-bulk-cas")
    host.snapshot_bytes.update({os.fspath(cas.object_path(name, store)): value for name, value in STORE_OBJECTS.items()})
    host.snapshot_files = {
        os.path.join(DRILL_PROTECTED_ROOT, backupset.PUSH_RECORD_NAME): push.to_json(),
        os.path.join(set_path, backupset.MANIFEST_NAME): manifest.to_json(),
        os.path.join(set_path, STORE_PIN.file): STORE_LISTING,
    }
    return host


class ProtectedFetch(DrillReading):
    def _refusal(
        self, host: FakeHost, check: str, *, local_row: Mapping[str, object] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, output, detail = self._observe(host)
        self.assertEqual(code, 1, output)
        self.assertEqual(detail["result"], "pass")
        if local_row is not None:
            for key in ("result", "checks", "seconds", "duration_s"):
                self.assertEqual(detail[key], local_row[key])
        protected = cast(dict[str, Any], detail["protected"])
        self.assertEqual(protected["state"], "failed")
        self.assertEqual(protected["checks"][check], "failed")
        self.assertIn(f"{check} failed", output)
        for value in (COPY, PROTECTED_PATH, "nas.test", DRILL_PROTECTED_ROOT):
            for text in (output, err.getvalue(), repr(detail)):
                self.assertNotIn(value, text)
        self.assertEqual(host.lock_events, [
            ("take", backuplock.DRILL_LOCK.path, 0),
            ("release", backuplock.DRILL_LOCK.path, len(host.calls)),
        ])
        if check != "space":
            self.assertEqual(protected["checks"]["teardown"], "pass")
            self.assertTrue(host.snapshot_files.keys().isdisjoint(host.files))
            self.assertTrue(host.snapshot_bytes.keys().isdisjoint(host.object_bytes))
            self._assert_clean(host)
        return output, protected

    def _assert_clean(self, host: FakeHost) -> None:
        names = {
            "compose.yaml", "postgres", "openwebui", "walk", os.path.basename(DRILL_PROTECTED_ROOT),
            *(os.path.basename(path) for path in (
                DRILL_QDRANT_DATA_ROOT, DRILL_QDRANT_SNAPSHOTS_ROOT,
                DRILL_OPENSEARCH_DATA_ROOT, DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
            )),
        }
        cleanup = [argv for argv, *_ in host.calls[-len(names):]]
        self.assertCountEqual(cleanup, [("rm", "-rf", os.path.join(DRILL_ROOT, name)) for name in names])
        self.assertFalse(any(path.startswith(DRILL_ROOT + "/") for path in (*host.files, *host.object_bytes)))

    def _pass_commands(self, host: FakeHost) -> list[tuple[str, ...]]:
        start = next(index for index, call in enumerate(host.calls) if call[0][0] == "ssh")
        return [argv for argv, *_ in host.calls[start:]]

    def test_space_below_twice_the_total_runs_only_the_dry_run(self) -> None:
        host = snapshot_host()
        host.free_bytes -= 1
        output, record = self._refusal(host, "space")
        self.assertIn(f"{host.free_bytes} bytes free", output)
        self.assertIsNone(record["fetched_bytes"])
        self.assertIsNone(record["seconds"]["fetch"])
        dry, = [argv for argv, *_ in host.calls if argv[:2] == ("rsync", "-aH")]
        self.assertIn("--dry-run", dry)
        self.assertIn("--stats", dry)
        self.assertIn(f"--timeout={protectedcopy.REMOTE_TIMEOUT_SECONDS}", dry)

    def test_failed_fetch_hides_both_streams_and_keeps_the_local_reading(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = snapshot_host()
                host.fetch_code = 23
                output, record = self._refusal(host, "fetch")
                self.assertIn(f"rsync exited with status {host.fetch_code}", output)
                self.assertIsNone(record["fetched_bytes"])
                self.assertIn(report.command("backup push"), output)
                self.assertIn(report.command("backup drill"), output)
                self.assertIn("docs/runbooks/backup-restore.md §3", output)
                self.assertEqual(record["seconds"], {"fetch": 0.0, "total": 0.0})
                dry, fetch = [argv for argv, *_ in host.calls if argv[:2] == ("rsync", "-aH")]
                self.assertEqual(dry[-2:], fetch[-2:])
                self.assertTrue(fetch[-2].endswith(f":{PROTECTED_PATH}/{COPY}/{SET_LABEL}/"))
                self.assertEqual(fetch[-1], DRILL_PROTECTED_ROOT + "/")
                for option in (
                    "--delete", "--checksum", "--stats", f"--timeout={protectedcopy.REMOTE_TIMEOUT_SECONDS}",
                    "-e", sshtarget.rsync_ssh_option(),
                ):
                    self.assertIn(option, fetch)
                self.assertFalse(any(word.startswith("--link-dest") for word in fetch))
                self.assertNotIn("--dry-run", fetch)

    def test_settled_tree_is_removed_and_only_the_local_drill_takes_locks(self) -> None:
        local = FakeHost(
            manifest=make_manifest(snapshots=(QDRANT_SNAPSHOTS_ROOT, OPENSEARCH_SNAPSHOTS_ROOT)),
            generations=(generation("live"),),
        )
        label = backupset.nightly_label(NOW)
        target = snapshot_host(listed=label)
        host = FakeHost(
            manifest=local.manifest, generations=(generation("live"),),
            protected_path=PROTECTED_PATH, protected_listing=target.protected_listing,
        )
        host.snapshot_files = target.snapshot_files
        host.snapshot_bytes = target.snapshot_bytes
        local_code, _, local_row = self._observe(local)
        self.assertEqual(local_code, 0)
        code, output, detail = self._observe(host, clock=mock.Mock(side_effect=AssertionError("unexpected clock read")))
        self.assertEqual(code, 0, output)
        for key in ("result", "checks", "seconds", "duration_s"):
            self.assertEqual(detail[key], local_row[key])
        record = cast(dict[str, Any], detail["protected"])
        self.assertEqual(record["state"], "ok")
        self.assertEqual(record["checks"], {
            "select": "pass", "space": "pass", "fetch": "pass", "set": "pass", "settle": "pass",
            "tarball": "pass", "manifest": "pass", "verify": "pass", "postgres": "pass",
            "counts": "pass", "cas_walk": "pass", "teardown": "pass",
        })
        self.assertEqual(host.lock_events[:-1], local.lock_events[:-1])
        self.assertEqual(host.lock_events[-1], ("release", backuplock.DRILL_LOCK.path, len(host.calls)))
        self.assertEqual(host.locks, {})
        self.assertTrue(host.snapshot_files.keys().isdisjoint(host.files))
        self.assertTrue(host.snapshot_bytes.keys().isdisjoint(host.object_bytes))
        self._assert_clean(host)
        row, = [line for line in output.splitlines() if line.startswith("protected:")]
        self.assertIn("protected: ok — ok", row)
        self.assertNotIn("Fix:", row)
        for name, word in record["checks"].items():
            self.assertIn(f"{name} {word}", row)
        for key, prefix, expected in (("snapshot_label", "snapshot", label), ("set_label", "set", SET_LABEL)):
            self.assertEqual(record[key], expected)
            self.assertIn(f"{prefix} {record[key]}", row)
        self.assertEqual(record["seconds"], {"fetch": 0.0, "total": 0.0})
        self.assertEqual(record["fetched_bytes"], host.transferred_bytes)
        self.assertIn(f"{record['fetched_bytes']} bytes fetched", row)
        self.assertIn("fetch 0.0 s, 0.0 s", row)
        local_document, fetched_document = map(yaml.safe_load, host.verify_documents)
        local_mounts = local_document["services"]["postgres"]["volumes"]
        mounts = fetched_document["services"]["postgres"]["volumes"]
        source = os.path.join(DRILL_PROTECTED_ROOT, os.path.relpath(REPOSITORY_PATH, backupset.STAGING))
        self.assertIn(f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro", local_mounts)
        self.assertIn(f"{source}:{REPOSITORY_PATH}:ro", mounts)
        self.assertNotIn(f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro", mounts)
        commands = self._pass_commands(host)
        self.assertEqual([argv[argv.index("-d") + 1:] for argv in commands if "up" in argv], [("postgres",)])
        self.assertFalse(any(argv[0] == "rsync" and "-a" in argv for argv in commands))
        self.assertTrue(any("verify" in argv and "pgbackrest" in argv for argv in commands))
        self.assertEqual(sum("down" in argv for argv in commands), 1)
        self.assertEqual(sum("FROM chunks" in (sql or "") for _, sql, *_ in host.calls), 1)
        self.assertEqual(len(host.turn_ids), len(local.turn_ids))
        self.assertEqual(host.mkdir_calls.count((os.path.join(DRILL_ROOT, "postgres"), 0o750)), 2)
        frontend_mode = data_directory_permissions(OWUI_DATA_DIR)[2]
        self.assertEqual(host.mkdir_calls.count((os.path.join(DRILL_ROOT, "openwebui"), frontend_mode)), 1)

    def test_protected_settle_applies_the_inventory_without_naming_entries_in_argv(self) -> None:
        host = snapshot_host()
        directory = os.path.join(backupset.sets_dir(DRILL_PROTECTED_ROOT), SET_LABEL)
        record = os.path.join(directory, backupset.MANIFEST_NAME)
        manifest = backupset.parse_manifest(host.snapshot_files[record])
        assert isinstance(manifest, backupset.Manifest)
        link = backupset.Entry("example-link", "l", 1, 1000, 1000, 0o777, 100.0, None)
        inventory = dict(manifest.inventory)
        inventory["etc-gideon"] = (*inventory["etc-gideon"], link)
        files = backupset.files_dir(directory)
        link_path = os.path.join(files, "etc-gideon", link.path)
        host.snapshot_links[link_path] = link
        host.snapshot_files[record] = replace(manifest, inventory=inventory).to_json()

        code, output, _ = self._observe(host)
        self.assertEqual(code, 0, output)
        self.assertIn("settle pass", output)
        self.assertEqual(host.lchown_calls, [(link_path, link.uid, link.gid)])
        self.assertNotIn(link_path, [path for path, _ in host.chmod_calls])
        self.assertNotIn(link_path, [path for path, _, _ in host.chown_calls])
        self.assertIn((directory, 0, 0), host.chown_calls)
        self.assertIn((directory, 0o755), host.chmod_calls)
        for name, entries in inventory.items():
            for item in entries:
                for argv, *_ in host.calls:
                    self.assertFalse(any(item.path in arg for arg in argv), argv)
                if name != CIPHER_REPOSITORY_ROOT and item.kind == "f":
                    path = os.path.join(files, name, item.path)
                    self.assertIn((path, item.uid, item.gid), host.chown_calls)
                    self.assertIn((path, item.mode), host.chmod_calls)

    def test_protected_seconds_include_the_measured_store_walk_and_teardown(self) -> None:
        host = snapshot_host()
        context = drill._context(host, rendered_dir=RENDERED, site_path=SITE_PATH, checkout=ROOT)
        assert context is not None
        times = iter((1.0, 2.0, 5.5, 10.0, 11.0, 18.0))
        stage, record = drill._protected_stage(
            host, context, rendered_dir=RENDERED, now=NOW, clock=lambda: next(times), sleep=lambda _: None,
        )
        self.assertTrue(stage.ok, stage.detail)
        self.assertEqual(stage.fix, "")
        self.assertEqual(record.audit_detail()["seconds"], {"fetch": 3.5, "total": 17.0})
        self.assertIn("fetch 3.5 s, 17.0 s", stage.detail)
        self._assert_clean(host)

    def test_manifest_refuses_changed_bytes_and_an_extra_upload_without_printing_a_name(self) -> None:
        private = "fictitious client correspondence.pdf"
        for unexpected in (False, True):
            with self.subTest(unexpected=unexpected):
                host = snapshot_host()
                roots = backupset.inventory_roots(host.manifest.checkout)
                uploads = next(root for root in roots if root.source == backupset.FRONTEND_UPLOADS)
                base = Path(backupset.files_dir(os.path.join(backupset.sets_dir(DRILL_PROTECTED_ROOT), SET_LABEL))) / uploads.name
                path = base / host.manifest.inventory[uploads.name][0].path
                if unexpected:
                    host.snapshot_bytes[str(base / private)] = b"fictitious extra file"
                else:
                    original = host.snapshot_bytes[str(path)]
                    host.snapshot_bytes[str(path)] = b"x" * len(original)
                stderr = io.StringIO()
                with (
                    contextlib.redirect_stderr(stderr),
                    mock.patch.object(drill._ProtectedPass, "audit_detail", autospec=True, side_effect=drill._ProtectedPass.audit_detail) as project,
                ):
                    code, output, detail = self._observe(host)
                self.assertEqual(code, 1, output)
                self.assertEqual(detail["result"], "pass")
                self.assertIn(f"{uploads.name} does not match the manifest", output)
                self.assertIn(drill._protected_pass_fix(), output)
                record, = project.call_args.args
                self.assertEqual(record.checks["manifest"], "failed")
                self.assertEqual(record.checks["teardown"], "pass")
                self.assertNotIn("verify", record.checks)
                for text in (output, stderr.getvalue(), repr(detail), repr(record)):
                    self.assertNotIn(private, text)
                    self.assertNotIn(DRILL_PROTECTED_ROOT, text)
                self.assertFalse(any("down" in argv for argv in self._pass_commands(host)))
                self._assert_clean(host)

    def test_stray_store_name_stays_out_of_both_streams_and_the_audit_detail(self) -> None:
        host = snapshot_host()
        private = "fictitious client correspondence.pdf"
        host.stray_store_file = private
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, output, detail = self._observe(host)
        self.assertEqual(code, 1, output)
        self.assertEqual(detail["result"], "pass")
        protected = cast(dict[str, Any], detail["protected"])
        self.assertEqual(protected["checks"]["cas_walk"], "failed")
        self.assertEqual(protected["checks"]["teardown"], "pass")
        self.assertIn("the fetched store copy does not match its listing or the restored documents", output)
        self.assertIn(drill._protected_pass_fix(), output)
        for text in (output, err.getvalue(), repr(detail)):
            self.assertNotIn(private, text)
            self.assertNotIn(DRILL_PROTECTED_ROOT, text)
        self._assert_clean(host)

    def test_restore_stops_at_the_first_refusal_and_keeps_the_local_checks(self) -> None:
        local = FakeHost()
        _, _, local_row = self._observe(local)
        for failure in ("tarball", "compose", "directory", "verify", "postgres", "counts", "cas-walk"):
            with self.subTest(failure=failure):
                host = snapshot_host()
                host.protected_failure = failure
                check = "verify" if failure in ("compose", "directory") else failure.replace("-", "_")
                output, protected = self._refusal(host, check, local_row=local_row)
                self.assertEqual(list(protected["checks"])[-2:], [check, "teardown"])
                commands = self._pass_commands(host)
                self.assertEqual(sum("down" in argv for argv in commands), int(failure not in ("tarball", "compose")))
                self.assertEqual(host.lock_events[:-1], local.lock_events[:-1])
                if failure == "compose":
                    self.assertIn("fictitious document refusal", output)
                    self.assertIn(drill._PREPARE_FIX, output)
                elif failure == "directory":
                    self.assertIn("fictitious directory refusal", output)
                    self.assertIn(drill._PREPARE_FIX, output)
                else:
                    self.assertIn(drill._protected_pass_fix(), output)
                    if failure == "tarball":
                        self.assertIn("tarball hash does not match the manifest", output)
                    elif failure == "cas-walk":
                        self.assertIn("the fetched store copy does not match its listing or the restored documents", output)

    def test_teardown_refusal_preserves_the_first_failure(self) -> None:
        for earlier in (False, True):
            with self.subTest(earlier=earlier):
                host = snapshot_host()
                host.protected_failure = "teardown"
                if earlier:
                    name = next(iter(STORE_OBJECTS))
                    path, = (path for path in host.snapshot_bytes if path.endswith(name))
                    host.snapshot_bytes[path] = b"fictitious corrupt object"
                code, output, detail = self._observe(host)
                self.assertEqual(code, 1, output)
                self.assertEqual(detail["result"], "pass")
                record = cast(dict[str, Any], detail["protected"])
                self.assertEqual(record["checks"]["teardown"], "failed")
                if earlier:
                    self.assertEqual(record["checks"]["cas_walk"], "failed")
                    self.assertNotIn("fictitious compose teardown failure", output)
                    self.assertIn(drill._protected_pass_fix(), output)
                else:
                    self.assertIn("fictitious compose teardown failure", output)
                    self.assertIn(drill._PREPARE_FIX, output)
                    self.assertEqual(record["checks"]["cas_walk"], "pass")
                self._assert_clean(host)

    def test_fetch_exception_exposes_only_its_type(self) -> None:
        host = snapshot_host()
        host.fetch_error = subprocess.TimeoutExpired([COPY, PROTECTED_PATH], 1)
        output, _ = self._refusal(host, "fetch")
        self.assertIn(type(host.fetch_error).__name__, output)

    def test_damaged_newest_set_cannot_fall_back_to_an_older_manifest(self) -> None:
        host = snapshot_host()
        earlier = backupset.nightly_label(NOW - timedelta(days=1))
        older = replace(
            host.manifest, label=earlier, started=NOW - timedelta(days=1, hours=1),
            finished=NOW - timedelta(days=1),
        )
        sets = Path(backupset.sets_dir(DRILL_PROTECTED_ROOT))
        host.snapshot_files[str(sets / earlier / backupset.MANIFEST_NAME)] = older.to_json()
        host.snapshot_files[str(sets / SET_LABEL / backupset.MANIFEST_NAME)] = COPY
        output, record = self._refusal(host, "set")
        self.assertIn(earlier, output)
        self.assertIn(SET_LABEL, output)
        self.assertNotIn("settle", record["checks"])

    def test_push_record_must_agree_with_snapshot_and_set(self) -> None:
        other = backupset.nightly_label(NOW - timedelta(days=2))
        for host in (snapshot_host(snapshot=other), snapshot_host(newest=other)):
            with self.subTest(push=host.snapshot_files):
                output, record = self._refusal(host, "set")
                self.assertIn(other, output)
                self.assertNotIn("settle", record["checks"])

    def test_fetched_plaintext_set_uses_the_pass_fix_before_settle(self) -> None:
        host = snapshot_host()
        inventory = dict(host.manifest.inventory)
        inventory[PLAIN_REPOSITORY_ROOT] = inventory.pop(CIPHER_REPOSITORY_ROOT)
        plain = replace(host.manifest, inventory=inventory)
        path = Path(backupset.sets_dir(DRILL_PROTECTED_ROOT)) / SET_LABEL / backupset.MANIFEST_NAME
        host.snapshot_files[str(path)] = plain.to_json()
        output, record = self._refusal(host, "set")
        self.assertIn(backupset.predates_cipher_detail(plain), output)
        self.assertIn(drill._protected_pass_fix(), output)
        self.assertEqual(record["set_label"], plain.label)
        self.assertNotIn("settle", record["checks"])

    def test_protected_owner_failure_keeps_the_fixed_settle_wording(self) -> None:
        host = snapshot_host()
        directory = os.path.join(backupset.sets_dir(DRILL_PROTECTED_ROOT), SET_LABEL)
        root = "data-bulk-openwebui"
        item, = host.manifest.inventory[root]
        host.fail_owner = os.path.join(backupset.files_dir(directory), root, item.path)
        output, record = self._refusal(host, "settle")
        self.assertEqual(host.chown_calls[-1], (host.fail_owner, item.uid, item.gid))
        self.assertIn("the fetched tree could not be re-owned to its manifest", output)
        self.assertIn(drill._protected_pass_fix(), output)
        for text in (output, repr(record)):
            self.assertNotIn(item.path, text)
            self.assertNotIn("PermissionError", text)

    def test_settle_failure_uses_the_fetched_tree_and_the_pass_fix(self) -> None:
        for fix in ("", "Repair the fictitious owner."):
            with self.subTest(fix=fix):
                host = snapshot_host()
                problem = Problem("unexpected path under the root: fictitious client letter.pdf", fix)
                with mock.patch.object(backuproots, "settle", return_value=problem) as settle:
                    output, record = self._refusal(host, "settle")
                settle.assert_called_once()
                _, roots, tree, sets, ids, rendered = settle.call_args.args
                self.assertEqual(roots, backupset.inventory_roots(host.manifest.checkout))
                self.assertEqual(tree, DRILL_PROTECTED_ROOT)
                self.assertEqual(sets[0].path, os.path.join(backupset.sets_dir(tree), SET_LABEL))
                self.assertEqual((ids, rendered), (GIDEON_IDS, RENDERED))
                self.assertIn("the fetched tree could not be re-owned to its manifest", output)
                self.assertNotIn("fictitious client letter", output)
                self.assertNotIn("fictitious client letter", repr(record))
                self.assertIn(drill._protected_pass_fix(), output)
                if fix:
                    self.assertNotIn(fix, output)
                self.assertEqual(record["fetched_bytes"], host.transferred_bytes)
                self.assertIn(f"{host.transferred_bytes} bytes fetched", output)
                self.assertEqual(record["set_label"], SET_LABEL)

    def test_cleanup_failure_is_secondary_to_a_failed_fetch(self) -> None:
        for code in (0, 23):
            with self.subTest(code=code):
                host = snapshot_host()
                host.fetch_code = code
                host.fail_cleanup = True
                exit_code, output, detail = self._observe(host)
                self.assertEqual(exit_code, 1)
                checks = cast(dict[str, Any], detail["protected"])["checks"]
                self.assertEqual(checks["teardown"], "failed")
                if code:
                    self.assertIn(f"rsync exited with status {code}", output)
                    self.assertNotIn("cleanup exited", output)
                else:
                    self.assertEqual(checks["settle"], "pass")
                    self.assertIn("cleanup exited", output)


class StoreChecks(DrillReading):
    def test_walk_row_and_audit_hold_objects_documents_and_zero_seconds_with_supplied_now(self) -> None:
        host = FakeHost()
        code, output, detail = self._observe(host, clock=mock.Mock(side_effect=AssertionError("clock must not run")))
        self.assertEqual(code, 0)
        self.assertIn(
            f"cas-walk: ok — walked {STORE_PIN.objects} object(s) ({STORE_PIN.bytes} bytes), "
            f"every object hashes to its name; {len(host.documents)} document row(s) name objects the set holds; 0.0 s",
            output,
        )
        self.assertEqual(detail["objects"], STORE_PIN.objects)
        self.assertEqual(detail["seconds"], {
            "cas_walk": 0.0, "retrieval_read": 0.0, "put_back": 0.0, "served_turn": 0.0,
        })
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["cas_walk"], "pass")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "pass")
        self.assertIn((os.path.join(DRILL_ROOT, "walk"), 0o700), host.mkdir_calls)
        self.assertTrue(any(call[0] == ("sha256sum", "-c", "-") for call in host.calls))
        for data in STORE_OBJECTS.values():
            self.assertNotIn(data.decode(), output)
            self.assertNotIn(data.decode(), str(detail))

    def test_monotonic_seconds_reach_row_and_audit(self) -> None:
        clock = mock.Mock(side_effect=(20.0, 21.25, 25.0, 25.75, 30.0, 32.5))
        code, output, detail = self._observe(FakeHost(), now=None, clock=clock)
        self.assertEqual(code, 0)
        self.assertIn("; 1.2 s", output)
        self.assertIn("; 0.8 s", output)
        self.assertIn("; 2.5 s", output)
        self.assertEqual(detail["seconds"], {
            "cas_walk": 1.25, "retrieval_read": 0.75, "put_back": 2.5, "served_turn": 0.0,
        })
        self.assertEqual(clock.call_count, 6)

    def test_read_row_uses_code_point_offsets_and_audit_contains_no_text(self) -> None:
        host = FakeHost()
        assert host.chunk is not None
        chunk_id, doc_id, name, start, end, _, tokens = host.chunk
        content = CANONICAL_TEXT[int(start):int(end)]
        self.assertNotEqual(len(content), len(content.encode()))
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0)
        self.assertIn(
            f"retrieval-read: ok — read chunk {chunk_id} of document {doc_id}: {len(content)} character(s), "
            f"{tokens} token(s), from object {name}; 0.0 s",
            output,
        )
        self.assertNotIn(content, output)
        self.assertNotIn(content, str(detail))
        self.assertFalse(any(content in text for _, text, _ in host.writes))

    def test_no_chunk_passes_with_nothing_to_read(self) -> None:
        host = FakeHost()
        host.chunk = None
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0)
        self.assertIn("retrieval-read: ok — the restored record holds no chunk; nothing to read\n", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "pass")

    def test_wrong_content_hash_and_empty_slice_fail_with_read_fix(self) -> None:
        for empty in (False, True):
            with self.subTest(empty=empty):
                host = FakeHost()
                assert host.chunk is not None
                fields = list(host.chunk)
                if empty:
                    fields[3:5] = (str(len(CANONICAL_TEXT)), str(len(CANONICAL_TEXT) + 1))
                else:
                    fields[5] = hashlib.sha256(b"fictitious different slice").hexdigest()
                host.chunk = tuple(fields)
                code, output, detail = self._observe(host)
                self.assertEqual(code, 1)
                self.assertIn(f"chunk {fields[0]} text does not hash to its content hash", output)
                self.assertIn("Fix: Run sudo python3 -m gideon backup run, then retry.", output)
                self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "failed")
                self.assertIn("teardown: ok", output)

    def test_store_read_refusal_uses_its_problem_and_the_read_fix(self) -> None:
        host = FakeHost()
        assert host.chunk is not None
        name = host.chunk[2]
        path = os.fspath(cas.object_path(name, STORE_COPY))
        ordinary_read = host.read_bytes
        reads = 0

        def read_bytes(object_path: PathLike) -> bytes:
            nonlocal reads
            if os.fspath(object_path) == path:
                reads += 1
                if reads > 1:
                    raise FileNotFoundError(path)
            return ordinary_read(object_path)

        with mock.patch.object(host, "read_bytes", side_effect=read_bytes):
            code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn(f"no object {name} at {path}", output)
        self.assertIn("Fix: Run sudo python3 -m gideon backup run, then retry.", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "failed")

    def test_non_utf8_object_fails_without_echoing_its_bytes(self) -> None:
        host = FakeHost()
        assert host.chunk is not None
        data = b"fictitious invalid UTF-8: \xff"
        name = hashlib.sha256(data).hexdigest()
        host.object_bytes[os.fspath(cas.object_path(name, STORE_COPY))] = data
        content = "".join(
            f"{os.path.basename(path)}\t{len(value)}\n" for path, value in sorted(host.object_bytes.items())
        )
        pin = replace(STORE_PIN, size=len(content), sha256=hashlib.sha256(content.encode()).hexdigest(),
                      objects=len(host.object_bytes), bytes=sum(map(len, host.object_bytes.values())))
        host.manifest = replace(host.manifest, listings={"data-bulk-cas": pin})
        host.files[os.path.join(backupset.set_dir(SET_LABEL), backupset.MANIFEST_NAME)] = host.manifest.to_json()
        host.files[os.path.join(backupset.set_dir(SET_LABEL), pin.file)] = content
        fields = list(host.chunk)
        fields[2] = name
        host.chunk = tuple(fields)
        host.documents = [(DOCUMENT_ID, next(iter(STORE_OBJECTS)), name)]
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn(f"object {name} is not UTF-8", output)
        self.assertNotIn("fictitious invalid UTF-8", output)
        self.assertNotIn("fictitious invalid UTF-8", str(detail))

    def test_chunk_row_grammar_refuses_malformed_rows_without_echoing_text(self) -> None:
        host = FakeHost()
        assert host.chunk is not None
        cases: list[tuple[str, ...]] = [host.chunk[:-1], (*host.chunk, "extra")]
        for index, value in (
            (0, "fictitious bad id"), (1, DOCUMENT_ID.upper()), (2, ""), (5, "fictitious bad hash"),
            (3, "-1"), (4, "11"), (6, "0"), (6, "1.5"),
        ):
            fields = list(host.chunk)
            fields[index] = value
            cases.append(tuple(fields))
        for row in cases:
            with self.subTest(row=row):
                host = FakeHost()
                host.chunk = row
                code, output, _ = self._observe(host)
                self.assertEqual(code, 1)
                self.assertIn("chunk query returned a malformed row", output)
                self.assertNotIn("fictitious bad", output)

    def test_planted_object_fails_naming_it_and_teardown_runs(self) -> None:
        host = FakeHost(planted_object=True)
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn(f"1 object(s) do not hash to their names: {sorted(STORE_OBJECTS)[0]}", output)
        self.assertEqual(detail["result"], "failed")
        self.assertEqual(detail["objects"], STORE_PIN.objects)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["cas_walk"], "failed")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "skipped")
        self.assertFalse(any("FROM documents" in (call[1] or "") for call in host.calls))
        self.assertIn(("rm", "-rf", os.path.join(DRILL_ROOT, "walk")), [call[0] for call in host.calls])
        self.assertIn("teardown: ok", output)
        self.assertIn("Remove the named object's path from the set's copy", output)
        self.assertIn("backup run", output)

    def test_listing_pin_failure_precedes_object_hashing(self) -> None:
        host = FakeHost(fail_listing_pin=True)
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn("does not match its manifest pin", output)
        self.assertFalse(any(call[0] == ("sha256sum", "-c", "-") for call in host.calls))
        self.assertNotIn("objects", detail)
        self.assertIn("teardown: ok", output)

    def test_staging_copy_walk_ignores_extra_objects_and_names_a_failing_listed_one(self) -> None:
        value = replace(make_manifest(), version=backupset.MANIFEST_VERSION)
        extra = hashlib.sha256(b"fictitious object pinned by a different set").hexdigest()
        for failed in (False, True):
            with self.subTest(failed=failed):
                host = FakeHost(manifest=value, planted_object=failed)
                host.object_bytes[os.fspath(cas.object_path(extra, host.store_copy))] = b"fictitious damaged unlisted bytes"
                code, output, detail = self._observe(host)
                self.assertEqual(code, int(failed), output)
                self.assertEqual(detail["objects"], STORE_PIN.objects)
                self.assertNotIn(extra, output)
                self.assertFalse(any("-fprintf" in argv for argv, _, _, _ in host.calls))
                hashes = [call for call in host.calls if call[0] == ("sha256sum", "-c", "-") and call[2] == host.store_copy]
                self.assertEqual(hashes, [(
                    ("sha256sum", "-c", "-"),
                    "".join(f"{name}  {name[:2]}/{name[2:4]}/{name}\n" for name in sorted(STORE_OBJECTS)),
                    host.store_copy, None,
                )])
                if failed:
                    self.assertIn(f"1 object(s) do not hash to their names: {sorted(STORE_OBJECTS)[0]}", output)
                    self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "skipped")
                else:
                    self.assertEqual(cast(Mapping[str, str], detail["checks"])["retrieval_read"], "pass")
                self.assertIn("teardown: ok", output)

    def test_missing_object_counts_document_rows_and_names_at_most_ten_ids(self) -> None:
        host = FakeHost()
        absent = hashlib.sha256(b"fictitious absent object").hexdigest()
        ids = [hashlib.sha256(f"fictitious missing document {i}".encode()).hexdigest() for i in range(12)]
        host.documents = [(doc_id, absent, absent) for doc_id in ids]
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn(f"{len(ids)} document row(s) name objects the set lacks: {', '.join(ids[:10])}", output)
        for doc_id in ids[10:]:
            self.assertNotIn(doc_id, output)
        self.assertEqual(detail["objects"], STORE_PIN.objects)

    def test_no_listing_pin_refuses_with_backup_run_fix(self) -> None:
        host = FakeHost(manifest=replace(make_manifest(), listings={}))
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn("the set predates the store listing", output)
        self.assertIn("Fix: Run sudo python3 -m gideon backup run, then retry.", output)
        self.assertNotIn("Remove the named object's path", output)
        self.assertNotIn("objects", detail)
        self.assertFalse(any(call[0] == ("sha256sum", "-c", "-") for call in host.calls))

    def test_earlier_failure_skips_walk_and_omits_objects(self) -> None:
        host = FakeHost(fail_counts=True)
        clock = mock.Mock(side_effect=AssertionError("skipped walk must not use clock"))
        code, output, detail = self._observe(host, now=None, clock=clock)
        self.assertEqual(code, 1)
        self.assertNotIn("cas-walk:", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["cas_walk"], "skipped")
        self.assertNotIn("objects", detail)
        self.assertEqual(detail["seconds"], {
            "cas_walk": 0.0, "retrieval_read": 0.0, "put_back": 0.0, "served_turn": 0.0,
        })

    def test_empty_reference_names_pass_and_malformed_document_rows_refuse_without_echoing_text(self) -> None:
        host = FakeHost()
        host.documents = [(DOCUMENT_ID, "", next(iter(STORE_OBJECTS)))]
        self.assertEqual(self._observe(host)[0], 0)
        for row in (
            ("fictitious malformed document", "", ""),
            (DOCUMENT_ID, "fictitious malformed name", ""),
            (DOCUMENT_ID, "", "fictitious malformed name"),
            (DOCUMENT_ID, "", "", "extra field"),
        ):
            with self.subTest(row=row):
                host = FakeHost()
                host.documents = [row]
                code, output, _ = self._observe(host)
                self.assertEqual(code, 1)
                self.assertIn("document object query returned a malformed line", output)
                self.assertNotIn("fictitious malformed", output)

    def test_no_gpu_skips_put_back_after_retrieval_and_does_not_load_gpu_inputs(self) -> None:
        host = FakeHost(no_gpu=True)
        del host.files[str(ROOT / "courts.yaml")]
        with mock.patch.object(drill.render_command, "gather_source_digests", side_effect=AssertionError):
            code, output, detail = self._observe(host)
        self.assertEqual(code, 0)
        row = next(line for line in output.splitlines() if line.startswith("put-back:"))
        self.assertTrue(row.startswith("put-back: ok — skipped"), row)
        self.assertIn("a no-GPU host renders no gideon-api", row)
        self.assertLess(output.index("retrieval-read: ok"), output.index(row))
        self.assertNotIn(("getent", "group", "gideon"), [call[0] for call in host.calls])
        self.assertFalse(any("pg_is_in_recovery()" in (sql or "") for _, sql, _, _ in host.calls))
        self.assertEqual(host.running, {"postgres", "open-webui"})
        checks = cast(Mapping[str, str], detail["checks"])
        self.assertEqual((checks["put_back"], checks["served_turn"]), ("skipped", "skipped"))
        seconds = cast(Mapping[str, float], detail["seconds"])
        self.assertEqual((seconds["put_back"], seconds["served_turn"]), (0.0, 0.0))
        self.assertNotIn("indexes", detail)
        self.assertNotIn("level", detail)

    def test_recovery_and_convergence_precede_the_live_query_on_an_old_record(self) -> None:
        host = FakeHost(has_index_generations=False)
        host.recovery_polls_remaining = 1
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0)
        statements = [sql for _, sql, _, _ in host.calls if sql is not None]
        recovery_polls = [index for index, sql in enumerate(statements) if "pg_is_in_recovery()" in sql]
        self.assertEqual(len(recovery_polls), 2)
        reach = next(index for index, sql in enumerate(statements) if "pg_last_xact_replay_timestamp()" in sql)
        converge = next(index for index, sql in enumerate(statements) if "FROM pg_roles" in sql)
        migration = next(index for index, sql in enumerate(statements) if "INSERT INTO schema_migrations" in sql)
        live_query = next(index for index, sql in enumerate(statements) if "SELECT gen_id FROM public.index_generations" in sql)
        self.assertLess(recovery_polls[-1], reach)
        self.assertLess(reach, converge)
        self.assertLess(converge, migration)
        self.assertLess(migration, live_query)
        self.assertIn("put-back: ok", output)
        self.assertIn("level: no generation recorded", output)
        self.assertIn("no matters generation recorded", output)
        self.assertFalse(any(sql and "greatest(" in sql for _, sql, _, _ in host.calls))
        self.assertIn(derivedstores.no_snapshot_clause(QDRANT_SERVICE_NAME), output)
        self.assertIn(derivedstores.no_snapshot_clause(OPENSEARCH_SERVICE_NAME), output)
        self.assertEqual(detail["level"], {})
        self.assertIn("served-turn: ok — the restored record holds no live generation and there is no turn to serve", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["served_turn"], "pass")
        self.assertNotIn("turn", detail)
        self.assertNotIn(API_SERVICE_NAME, host.running)
        self.assertEqual(host.lock_events, [
            ("take", backuplock.DRILL_LOCK.path, 0),
            ("release", backuplock.DRILL_LOCK.path, len(host.calls)),
        ])
        self.assertNotIn(NIGHTLY_STATE_ARGV, [call[0] for call in host.calls])
        self.assertEqual(host.turn_ids, [])

    def test_put_back_recovers_the_drill_copies_and_leaves_the_generation_live(self) -> None:
        sources = {
            QDRANT_SNAPSHOTS_ROOT: DRILL_QDRANT_SNAPSHOTS_ROOT,
            OPENSEARCH_SNAPSHOTS_ROOT: DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
        }
        live = generation("live")
        host = FakeHost(manifest=make_manifest(snapshots=tuple(sources)), generations=(live,))
        with mock.patch.object(derivedstores, "recover_all", wraps=derivedstores.recover_all) as recover:
            code, output, detail = self._observe(host)
        self.assertEqual(code, 0)
        recover.assert_called_once_with(
            host, DRILL_ROOT, present_sources=set(sources.values()),
            qdrant_root=DRILL_QDRANT_SNAPSHOTS_ROOT, opensearch_root=DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
        )
        self.assertEqual(host.generations[live.gen_id].state, "live")
        for root in backupset.inventory_roots(host.manifest.checkout):
            if root.source in sources:
                copy = Path(backupset.files_dir(backupset.set_dir(host.manifest.label))) / root.name
                self.assertIn(("rsync", "-a", f"{copy}/", f"{sources[root.source]}/"), [call[0] for call in host.calls])
        for source, destination in {
            **sources, QDRANT_DATA_ROOT: DRILL_QDRANT_DATA_ROOT, OPENSEARCH_DATA_ROOT: DRILL_OPENSEARCH_DATA_ROOT,
        }.items():
            uid, gid, mode = data_directory_permissions(source, gideon_ids=(GIDEON_IDS.uid, GIDEON_IDS.gid))
            self.assertIn((destination, mode), host.mkdir_calls)
            self.assertIn((destination, uid, gid), host.chown_calls)
        index_audit = cast(Mapping[str, Mapping[str, object]], detail["indexes"])
        self.assertEqual(set(index_audit), {QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME})
        for entry in index_audit.values():
            self.assertEqual(set(entry), {"names", "seconds"})
            self.assertEqual(entry["names"], [live.gen_id])
        level_audit = cast(Mapping[str, Mapping[str, object]], detail["level"])[live.gen_id]
        self.assertEqual(level_audit["outcome"], "aliased")
        self.assertEqual(level_audit["lexical_count"], live.counts["indexed"] + live.counts["present"])
        self.assertEqual(level_audit["dense_count"], live.counts["dense_total"])
        for value in (SNAPSHOT_METADATA, *empty_store_secrets().values()):
            self.assertNotIn(value.strip(), output)
            self.assertNotIn(value.strip(), str(detail))

    def _restored_matter(
        self, *, snapshots: Sequence[str] = (QDRANT_SNAPSHOTS_ROOT, OPENSEARCH_SNAPSHOTS_ROOT),
    ) -> tuple[FakeHost, GenerationRow]:
        row = matters_generation("invented-space", "live")
        return FakeHost(manifest=make_manifest(snapshots=snapshots), generations=(row,)), row

    def test_put_back_repairs_only_the_selected_matter_and_audits_counts(self) -> None:
        host, row = self._restored_matter()
        host.tenant = "invented-tenant"
        removed = {"kb_id": host.tenant, "doc_id": "a" * 64}
        other = {"kb_id": "another-tenant", "doc_id": "b" * 64}
        host.bindings = [[host.tenant, "c" * 64, "pending", 1]]
        host.matter_stores.points = [removed, other]
        host.matter_stores.documents = [removed, other]
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0, output)
        self.assertEqual(host.generations[row.gen_id].state, "building")
        self.assertEqual(host.matter_stores.points, [other])
        self.assertEqual(host.matter_stores.documents, [other])
        audit = cast(Mapping[str, Mapping[str, object]], detail["level"])[row.gen_id]
        points = cast(dict[str, int], audit["points"])
        self.assertEqual(points["tenants"], 1)
        self.assertEqual(points["unbound"], 1)
        self.assertEqual((points["dense_deleted"], points["lexical_deleted"], points["asked"]), (1, 1, 0))
        self.assertRegex(output, bindingcheck.binding_clause_pattern())
        self.assertIn("deleted qdrant 1 opensearch 1", output)
        statements = [sql for _, sql, _, _ in host.calls if sql]
        self.assertEqual(sum("ORDER BY greatest(" in sql for sql in statements), 1)
        self.assertFalse(any("binding_ask(" in sql for sql in statements))
        self.assertNotIn(removed["doc_id"], output + str(detail))

    def test_put_back_with_no_binding_skips_the_scan(self) -> None:
        host, row = self._restored_matter()
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0, output)
        self.assertIn("no binding", output)
        self.assertEqual(host.matter_stores.events, [])
        self.assertNotIn("points", cast(Mapping[str, Mapping[str, object]], detail["level"])[row.gen_id])

    def test_put_back_refuses_a_failed_selection_with_the_drill_fix(self) -> None:
        host, row = self._restored_matter()
        host.fail_selection = True
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1, output)
        self.assertIn("put-back: refuse", output)
        self.assertIn("binding read failed", output)
        self.assertIn(report.command("backup drill"), output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")

    def test_missing_matter_store_names_the_unchecked_generation_and_passes(self) -> None:
        host, row = self._restored_matter(snapshots=(OPENSEARCH_SNAPSHOTS_ROOT,))
        host.tenant = "invented-tenant"
        host.bindings = [[host.tenant, "c" * 64, "indexed", 1]]
        code, output, detail = self._observe(host)
        self.assertEqual(code, 0, output)
        self.assertIn(f"{row.gen_id}: points not checked", output)
        self.assertIn("qdrant absent", output)
        self.assertFalse(any(sql and "greatest(" in sql for _, sql, _, _ in host.calls))
        self.assertEqual(host.matter_stores.events, [])
        self.assertEqual(cast(Mapping[str, Mapping[str, object]], detail["level"])[row.gen_id]["outcome"], "demoted")

    def test_put_back_refuses_when_removed_points_survive_both_deletes(self) -> None:
        host, row = self._restored_matter()
        host.tenant = "invented-tenant"
        host.bindings = [[host.tenant, "c" * 64, "pending", 1]]
        host.matter_stores.points = [{"kb_id": host.tenant, "doc_id": "a" * 64}]
        host.matter_stores.ignored_deletes[QDRANT_SERVICE_NAME] = 2
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1, output)
        self.assertIn("put-back: refuse", output)
        self.assertIn("still have points after two deletes", output)
        self.assertIn(report.command("backup drill"), output)
        self.assertEqual(host.generations[row.gen_id].state, "building")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")

    def test_missing_snapshot_demotes_the_live_generation_and_refuses_with_full_backup_fix(self) -> None:
        live = generation("live")
        host = FakeHost(manifest=make_manifest(snapshots=(OPENSEARCH_SNAPSHOTS_ROOT,)), generations=(live,))
        with mock.patch.object(derivedstores, "recover_all", wraps=derivedstores.recover_all) as recover:
            code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertEqual(host.copied_snapshots, {DRILL_OPENSEARCH_SNAPSHOTS_ROOT})
        self.assertEqual(recover.call_args.kwargs["present_sources"], {DRILL_OPENSEARCH_SNAPSHOTS_ROOT})
        row = next(line for line in output.splitlines() if line.startswith("put-back:"))
        self.assertTrue(row.startswith("put-back: refuse"), row)
        self.assertIn(derivedstores.no_snapshot_clause(QDRANT_SERVICE_NAME), row)
        self.assertIn(f"level {live.gen_id}: live -> building", row)
        self.assertIn("backup run --full", row)
        self.assertEqual(host.generations[live.gen_id].state, "building")
        self.assertEqual(cast(Mapping[str, Mapping[str, object]], detail["level"])[live.gen_id]["outcome"], "demoted")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")

    def test_more_than_one_live_generation_refuses_before_store_start(self) -> None:
        host = FakeHost(generations=(generation("live"), generation("live", label="corpus-2099-02-01")))
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn("put-back: refuse — the restored record has multiple live caselaw generations", output)
        self.assertIn("teardown: ok", output)
        self.assertEqual(host.running, {"postgres", "open-webui"})
        self.assertFalse(host.copied_snapshots)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")

    def _live_host(self) -> FakeHost:
        return FakeHost(
            manifest=make_manifest(snapshots=(QDRANT_SNAPSHOTS_ROOT, OPENSEARCH_SNAPSHOTS_ROOT)),
            generations=(generation("live"),),
        )

    def _assert_engine_released_before_teardown(self, host: FakeHost) -> None:
        lock = backuplock.ENGINE_LOCK.path
        release, = [index for action, path, index in host.lock_events if action == "release" and path == lock]
        self.assertEqual(host.calls[release][0], tuple(stack.compose_argv(DRILL_ROOT, "down", "-v", "--remove-orphans")))
        self.assertNotIn(lock, host.locks)

    def test_served_turn_waits_for_its_row_without_adding_the_wait_to_elapsed(self) -> None:
        host = self._live_host()
        host.turn_row_delay = 2
        moments = iter((20.0, 21.0, 25.0, 26.0, 30.0, 32.5, 35.5))
        sleeps: list[float] = []

        def clock() -> float:
            moment = next(moments)
            if moment == 30.0:
                self.assertIn(API_SERVICE_NAME, host.running)
                self.assertTrue(set(host.index_counts).isdisjoint(host.running))
            if moment == 35.5:
                self.assertEqual(len(host.turn_ids), 2)
                self.assertEqual(host.turn_row_ids, [])
            return moment

        code, output, detail = self._observe(host, now=None, clock=clock, sleep=sleeps.append)
        self.assertEqual(code, 0, output)
        commands = [call[0] for call in host.calls]
        api_start = next(index for index, argv in enumerate(commands) if "up" in argv and API_SERVICE_NAME in argv)
        stores_start = commands.index(tuple(stack.compose_argv(
            DRILL_ROOT, "up", "-d", QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME,
        )))
        lost, served = [index for index, argv in enumerate(commands) if doorclient.__name__ in argv]
        recovery = next(index for index, argv in enumerate(commands) if argv[:2] == ("find", DRILL_QDRANT_SNAPSHOTS_ROOT))
        self.assertLess(api_start, stores_start)
        self.assertTrue(any("ps" in argv for argv in commands[api_start + 1:stores_start]))
        self.assertTrue(any("ps" in argv for argv in commands[stores_start + 1:lost]))
        self.assertLess(lost, recovery)
        self.assertLess(recovery, served)
        self.assertEqual(host.turn_row_ids, [host.turn_ids[1]] * (host.turn_row_delay + 1))
        self.assertEqual(len(sleeps), host.turn_row_delay)
        self.assertGreater(sum(sleeps), 0)
        assert host.turn_row is not None
        self.assertIn(f"code {drillturn.NO_LIVE_GENERATION}", output)
        self.assertIn("; 2.5 s", next(line for line in output.splitlines() if line.startswith("put-back:")))
        self.assertIn(
            f"served-turn: ok — end {drillturn.COMPLETE_END}, "
            f"{host.turn_row.citation_count} rendered citation(s), 1 passage(s); 5.5 s",
            output,
        )
        self.assertEqual(cast(Mapping[str, float], detail["seconds"])["put_back"], 2.5)
        self.assertEqual(cast(Mapping[str, float], detail["seconds"])["served_turn"], 5.5)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["served_turn"], "pass")
        self.assertEqual(detail["turn"], {
            "lost_index": drillturn.NO_LIVE_GENERATION,
            "end": drillturn.COMPLETE_END, "citation_count": host.turn_row.citation_count, "passage_count": 1,
        })
        for text in (drillturn.QUESTION, TURN_TEXT, drillturn.SEARCH_UNAVAILABLE):
            self.assertNotIn(text, output)
            self.assertNotIn(text, repr(detail))
        self._assert_engine_released_before_teardown(host)

    def test_lost_index_must_be_unavailable_before_recovery(self) -> None:
        for returncode, stdout, expected, fix in (
            (0, _turn_answer(), "answered", "backup run --full"),
            (127, "", "code 127", "engine verify"),
            (0, _turn_failure(State.STORE_UNAVAILABLE), State.STORE_UNAVAILABLE.value, "engine verify"),
        ):
            with self.subTest(reply=expected):
                host = self._live_host()
                host.door_replies[0] = (returncode, stdout)
                with mock.patch.object(derivedstores, "recover_all") as recover:
                    code, output, detail = self._observe(host)
                recover.assert_not_called()
                self.assertEqual(code, 1)
                row = next(line for line in output.splitlines() if line.startswith("put-back: refuse"))
                self.assertIn(expected, row)
                self.assertIn(report.command(fix), row)
                self.assertNotIn("served-turn:", output)
                self.assertEqual(len(host.turn_ids), 1)
                self.assertEqual(host.turn_row_ids, [])
                checks = cast(Mapping[str, str], detail["checks"])
                self.assertEqual((checks["put_back"], checks["served_turn"]), ("failed", "skipped"))
                self.assertEqual(detail["result"], "failed")
                self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(detail))
                self.assertIn("audit: ok — backup drill failed", output)
                for text in (drillturn.QUESTION, TURN_TEXT):
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(detail))
                self._assert_engine_released_before_teardown(host)

    def test_waiting_engine_claim_announces_the_holder_before_polling_and_takes_the_lock(self) -> None:
        host = self._live_host()
        lock = backuplock.ENGINE_LOCK.path
        holder = backuplock.Record("fictitious running evaluation", os.getpid() + 1, NOW)
        host.locks[lock] = holder.to_json()
        sleeps: list[float] = []
        message = f"waiting for the engine lock held by {holder.command} (pid {holder.pid})"

        def sleep(seconds: float) -> None:
            self.assertIn(message, cast(io.StringIO, sys.stdout).getvalue())
            self.assertNotIn(API_SERVICE_NAME, host.running)
            self.assertEqual(host.copied_snapshots, {DRILL_QDRANT_SNAPSHOTS_ROOT, DRILL_OPENSEARCH_SNAPSHOTS_ROOT})
            sleeps.append(seconds)
            if len(sleeps) == 2:
                del host.locks[lock]

        code, output, _ = self._observe(host, sleep=sleep)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(message), 1)
        self.assertEqual(sleeps, [drill._ENGINE_POLL_SECONDS] * 2)
        claim_record = backuplock.parse(host.lock_records[-1])
        assert claim_record is not None
        self.assertEqual(claim_record.command, report.command_name("backup drill"))
        self._assert_engine_released_before_teardown(host)

    def test_engine_wait_refuses_at_the_bound_with_the_last_holder(self) -> None:
        host = self._live_host()
        lock = backuplock.ENGINE_LOCK.path
        zone = ZoneInfo("America/Chicago")
        host.files[SITE_PATH] = SITE.replace("Etc/UTC", zone.key)
        scheduled = datetime.combine(NOW.date(), DRILL_RETRY_TIME, tzinfo=zone)
        finished = scheduled.astimezone(UTC) + timedelta(minutes=5)
        started = finished - timedelta(seconds=DRILL_ENGINE_WAIT_SECONDS)
        first = backuplock.Record("fictitious first evaluation", os.getpid() + 1, started)
        last = backuplock.Record("fictitious last evaluation", first.pid + 1, started)
        host.locks[lock] = first.to_json()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            host.locks[lock] = last.to_json()

        with (
            mock.patch.object(drill, "aware_now", return_value=started),
            mock.patch.object(drill, "datetime", wraps=datetime) as wall_clock,
        ):
            wall_clock.now.return_value = finished
            code, output, detail = self._observe(host, now=None, sleep=sleep)
        self.assertEqual(code, 1)
        self.assertEqual(sum(sleeps), DRILL_ENGINE_WAIT_SECONDS)
        self.assertTrue(all(delay == drill._ENGINE_POLL_SECONDS for delay in sleeps))
        self.assertEqual(output.count(f"waiting for the engine lock held by {first.command}"), 1)
        row = next(line for line in output.splitlines() if line.startswith("put-back: refuse"))
        self.assertIn(last.command, row)
        self.assertIn(f"ps -p {last.pid}", row)
        self.assertIn("teardown: ok", output)
        self.assertEqual(host.locks, {lock: last.to_json()})
        self.assertEqual(host.running, {"postgres", "open-webui"})
        self.assertEqual(host.turn_ids, [])
        checks = cast(Mapping[str, str], detail["checks"])
        self.assertEqual((checks["put_back"], checks["served_turn"]), ("refused", "skipped"))
        self.assertEqual(detail["result"], "failed")
        self.assertEqual(detail["refused_lock"], "engine")
        retry = scheduled + timedelta(days=1)
        self.assertEqual(detail["retry_at"], retry.isoformat())
        self.assertEqual(detail["duration_s"], DRILL_ENGINE_WAIT_SECONDS)
        self.assertIn(f"audit: ok — backup drill refused on the engine lock and runs again at {retry:%Y-%m-%d %H:%M %Z}", output)
        self.assertNotIn(first.command, repr(detail))
        self.assertNotIn(last.command, repr(detail))

    def test_engine_lock_access_failure_is_not_retried(self) -> None:
        host = self._live_host()
        host.inaccessible_locks.add(backuplock.ENGINE_LOCK.path)
        sleeps: list[float] = []
        code, output, detail = self._observe(host, sleep=sleeps.append)
        self.assertEqual(code, 1)
        self.assertIn("the engine lock could not be taken: fictitious lock access failure", output)
        self.assertIn("Repair access to the engine lock, then retry.", output)
        self.assertIn("audit: ok — backup drill failed", output)
        self.assertEqual(detail["result"], "failed")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")
        self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(detail))
        self.assertEqual((sleeps, host.locks), ([], {}))

    def test_engine_refusal_with_failed_teardown_has_no_retry(self) -> None:
        host = self._live_host()
        host.fail_down = True
        host.nightly_reply = (0, "activating\n")
        code, output, detail = self._observe(host)
        self.assertEqual(code, 1)
        self.assertIn("teardown: refuse", output)
        self.assertIn("audit: ok — backup drill failed", output)
        self.assertEqual(detail["result"], "failed")
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "refused")
        self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(detail))
        self.assertEqual(host.locks, {})

    def test_active_nightly_keeps_the_engine_unclaimed_at_the_bound(self) -> None:
        host = self._live_host()
        host.nightly_reply = (0, "activating\n")
        sleeps: list[float] = []
        code, output, detail = self._observe(host, sleep=sleeps.append)
        self.assertEqual(code, 1)
        self.assertEqual(sum(sleeps), DRILL_ENGINE_WAIT_SECONDS)
        self.assertEqual([call[0] for call in host.calls].count(NIGHTLY_STATE_ARGV), len(sleeps) + 1)
        self.assertEqual(output.count(f"waiting for the engine lock held by {NIGHTLY_SERVICE_UNIT}"), 1)
        self.assertIn("the engine lock is kept for the nightly run", output)
        self.assertIn("Wait for the nightly run to finish, then retry.", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "refused")
        self.assertEqual(detail["refused_lock"], "engine")
        self.assertEqual(host.lock_events, [
            ("take", backuplock.DRILL_LOCK.path, 0),
            ("release", backuplock.DRILL_LOCK.path, len(host.calls)),
        ])

    def test_nightly_ending_during_the_wait_allows_the_engine_take(self) -> None:
        host = self._live_host()
        host.nightly_reply = (0, "activating\n")
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            self.assertNotIn(backuplock.ENGINE_LOCK.path, host.locks)
            self.assertNotIn(API_SERVICE_NAME, host.running)
            sleeps.append(seconds)
            if len(sleeps) == 2:
                host.nightly_reply = (0, "inactive\n")

        code, output, detail = self._observe(host, sleep=sleep)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual([call[0] for call in host.calls].count(NIGHTLY_STATE_ARGV), len(sleeps) + 1)
        self.assertEqual(output.count(f"waiting for the engine lock held by {NIGHTLY_SERVICE_UNIT}"), 1)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "pass")
        self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(detail))
        self._assert_engine_released_before_teardown(host)

    def test_unreadable_nightly_state_refuses_without_retry_or_engine_take(self) -> None:
        host = self._live_host()
        host.nightly_reply = (1, "inactive\n")
        sleeps: list[float] = []
        code, output, detail = self._observe(host, sleep=sleeps.append)
        self.assertEqual(code, 1)
        self.assertIn(f"could not read the state of {NIGHTLY_SERVICE_UNIT}", output)
        self.assertIn(f"Fix: Run systemctl status {NIGHTLY_SERVICE_UNIT}", output)
        self.assertIn("audit: ok — backup drill failed", output)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["put_back"], "failed")
        self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(detail))
        self.assertEqual(sleeps, [])
        self.assertTrue(all(path != backuplock.ENGINE_LOCK.path for _, path, _ in host.lock_events))

    def test_served_turn_refusals_have_their_fixes_and_release_the_lock(self) -> None:
        for returncode, stdout, count, reason, fix in (
            (0, _turn_failure(State.NO_LIVE_GENERATION), 2, drillturn.NO_LIVE_GENERATION, "backup run --full"),
            (0, _turn_answer("truncated"), 2, "end truncated", "engine verify"),
            (0, _turn_answer(), 0, "0 rendered citation(s)", "engine verify"),
            (127, "", 0, "code 127", "engine verify"),
            (0, _turn_failure(State.STORE_UNAVAILABLE), 0, State.STORE_UNAVAILABLE.value, "engine verify"),
        ):
            with self.subTest(reason=reason):
                host = self._live_host()
                host.door_replies[1] = (returncode, stdout)
                host.turn_row = drillturn.TurnRow(drillturn.COMPLETE_END, None, count)
                code, output, detail = self._observe(host)
                self.assertEqual(code, 1)
                row = next(line for line in output.splitlines() if line.startswith("served-turn: refuse"))
                self.assertIn(reason, row)
                self.assertIn(report.command(fix), row)
                if fix == "engine verify":
                    self.assertIn(report.command("backup drill"), row)
                self.assertEqual(len(host.turn_ids), 2)
                self.assertEqual(cast(Mapping[str, str], detail["checks"])["served_turn"], "failed")
                for text in (drillturn.QUESTION, TURN_TEXT, drillturn.SEARCH_UNAVAILABLE):
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(detail))
                self._assert_engine_released_before_teardown(host)

    def test_missing_turn_row_spends_the_wait_without_resending(self) -> None:
        host = self._live_host()
        host.turn_row = None
        sleeps: list[float] = []
        clock = mock.Mock(side_effect=(20.0, 21.0, 25.0, 26.0, 30.0, 32.5, 35.5))
        code, output, detail = self._observe(host, now=None, clock=clock, sleep=sleeps.append)
        self.assertEqual(code, 1)
        self.assertEqual(sum(sleeps), drillturn.ROW_WAIT_SECONDS)
        self.assertEqual(len(host.turn_ids), 2)
        self.assertEqual(host.turn_row_ids, [host.turn_ids[1]] * len(sleeps))
        self.assertEqual(cast(Mapping[str, float], detail["seconds"])["served_turn"], 5.5)
        row = next(line for line in output.splitlines() if line.startswith("served-turn: refuse"))
        self.assertIn(f"no turn_log row arrived within {drillturn.ROW_WAIT_SECONDS} s", row)
        self.assertIn(report.command("engine verify"), row)
        self._assert_engine_released_before_teardown(host)

    def test_slow_empty_turn_row_query_does_not_count_against_the_wait(self) -> None:
        host = self._live_host()
        host.turn_row = None
        wait = drillturn.ROW_WAIT_SECONDS
        query_seconds = wait / 2
        wall_now = 0.0
        sleeps: list[float] = []
        read_sql = host._put_back_sql

        def query(command: tuple[str, ...], sql: str) -> subprocess.CompletedProcess[str]:
            nonlocal wall_now
            if "FROM public.turn_log" in sql and not host.turn_row_ids:
                wall_now += query_seconds
            return read_sql(command, sql)

        def sleep(seconds: float) -> None:
            nonlocal wall_now
            sleeps.append(seconds)
            wall_now += seconds

        with mock.patch.object(host, "_put_back_sql", side_effect=query):
            code, output, detail = self._observe(host, now=None, clock=lambda: wall_now, sleep=sleep)
        self.assertEqual(code, 1)
        timeouts = [timeout for _, sql, _, timeout in host.calls if sql is not None and "FROM public.turn_log" in sql]
        self.assertEqual(timeouts, list(range(wait, 0, -1)))
        self.assertEqual(sum(sleeps), wait)
        self.assertEqual(wall_now, query_seconds + wait)
        self.assertEqual(len(host.turn_ids), 2)
        row = next(line for line in output.splitlines() if line.startswith("served-turn: refuse"))
        self.assertIn(f"no turn_log row arrived within {wait} s", row)
        self.assertIn(report.command("engine verify"), row)
        self.assertEqual(cast(Mapping[str, str], detail["checks"])["served_turn"], "failed")
        self._assert_engine_released_before_teardown(host)


class Counts(unittest.TestCase):
    def _stage(self, host: FakeHost) -> StageResult:
        return drill._counts_stage(cast(Host, host), manifest=host.manifest)

    def test_matching_counts_include_the_manifest_table_count(self) -> None:
        host = FakeHost()
        result = self._stage(host)
        tables = sum(map(len, host.manifest.row_counts.values()))
        self.assertEqual(result, StageResult("counts", True, f"restored row counts match the manifest ({tables} tables)", ""))

    def test_positive_and_negative_drift_pass_in_name_order_across_databases(self) -> None:
        manifest = replace(make_manifest(), row_counts={"gideon": {"public.users": 4}, "openwebui": {"public.files": 1}})
        host = FakeHost(manifest=manifest)
        host.counts["gideon"]["public.users"] = 2
        host.counts["openwebui"]["public.files"] = 3
        result = self._stage(host)
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "2 table(s) drift from the manifest: public.files +2, public.users -2 (the writer's rows since the boundary)")

    def test_absent_and_emptied_tables_each_pass_with_their_clause(self) -> None:
        host = FakeHost()
        host.tables["gideon"].clear()
        result = self._stage(host)
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "absent from the restored database: public.users")
        self.assertFalse(any(call[1] and "count(*)" in call[1] and "public.users" in call[1] for call in host.calls))
        host = FakeHost()
        host.counts["gideon"]["public.users"] = 0
        result = self._stage(host)
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "restored empty: public.users")

    def test_drift_absent_and_empty_clauses_keep_their_order(self) -> None:
        manifest = replace(make_manifest(), row_counts={"gideon": {"public.z_drift": 1, "public.a_absent": 1}, "openwebui": {"public.b_empty": 1}})
        host = FakeHost(manifest=manifest)
        host.tables["gideon"].remove("public.a_absent")
        host.counts["gideon"]["public.z_drift"] = 2
        host.counts["openwebui"]["public.b_empty"] = 0
        result = self._stage(host)
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "1 table(s) drift from the manifest: public.z_drift +1 (the writer's rows since the boundary); absent from the restored database: public.a_absent; restored empty: public.b_empty")

    def test_short_malformed_unrequested_and_duplicate_count_results_refuse(self) -> None:
        for output in ("", "public.users|-1\n", "public.users|1|extra\n", "public.other|1\n", "public.users|2\npublic.users|2\n"):
            with self.subTest(output=output):
                host = FakeHost()
                host.count_output["gideon"] = output
                result = self._stage(host)
                self.assertFalse(result.ok)
                self.assertEqual(result.fix, drill._COUNTS_FIX)

    def test_listing_and_count_failures_are_refusals(self) -> None:
        for inventory in (True, False):
            with self.subTest(inventory=inventory):
                host = FakeHost(fail_inventory=inventory, fail_counts=not inventory)
                result = self._stage(host)
                self.assertFalse(result.ok)
                self.assertIn("table listing failed" if inventory else "row count query failed", result.detail)
                self.assertEqual(result.fix, drill._COUNTS_FIX)
                self.assertEqual(len(host.calls), 1 if inventory else 2)

    def test_listing_and_count_exceptions_are_refusals_and_unlisted_names_are_skipped(self) -> None:
        for inventory in (True, False):
            with self.subTest(inventory=inventory):
                host = FakeHost()
                responses: list[subprocess.CompletedProcess[str] | OSError] = [OSError("fictitious query failure")]
                if not inventory:
                    responses.insert(0, completed((), stdout="".join(table + "\n" for table in sorted(host.tables["gideon"]))))
                with mock.patch.object(host, "run", side_effect=responses):
                    result = self._stage(host)
                self.assertFalse(result.ok)
                self.assertEqual(result.fix, drill._COUNTS_FIX)
        host = FakeHost()
        host.tables["gideon"] = {"fictitious unlisted table"}
        result = self._stage(host)
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "absent from the restored database: public.users")


class RetryTime(unittest.TestCase):
    def test_next_retry_uses_the_scheduled_local_time_across_both_clock_changes(self) -> None:
        zone = ZoneInfo("America/Chicago")
        self.assertEqual(DRILL_RETRY_CALENDAR.split(), ["*-*-*", DRILL_RETRY_TIME.isoformat()])
        for previous_day, hours in ((date(2026, 3, 7), 23), (date(2026, 10, 31), 25)):
            with self.subTest(previous_day=previous_day):
                finished = datetime.combine(previous_day, DRILL_RETRY_TIME, tzinfo=zone)
                retry = drill.next_drill_retry(finished, zone)
                self.assertEqual(retry.date(), previous_day + timedelta(days=1))
                self.assertEqual(retry.time(), DRILL_RETRY_TIME)
                self.assertEqual(retry.astimezone(UTC) - finished.astimezone(UTC), timedelta(hours=hours))

    def test_finishing_before_the_retry_time_keeps_the_same_day(self) -> None:
        zone = ZoneInfo("America/Chicago")
        retry = datetime.combine(NOW.date(), DRILL_RETRY_TIME, tzinfo=zone)
        finished = retry.astimezone(UTC) - timedelta(microseconds=1)
        self.assertEqual(drill.next_drill_retry(finished, zone).isoformat(), retry.isoformat())


class DrillContracts(unittest.TestCase):
    def test_document_prepare_identity_upload_and_teardown(self) -> None:
        host = FakeHost(leftover=True)
        operations = mock.Mock(wraps=host)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run(operations), 0)
        document = yaml.safe_load(host.verify_documents[0])
        self.assertEqual(document["name"], "gideon-drill")
        self.assertIn("command", document["services"]["postgres"])
        self.assertEqual(document["services"]["postgres"]["shm_size"], POSTGRES_SHM_SIZE_BYTES)
        self.assertTrue(
            any(
                value.startswith(
                    f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro"
                )
                for value in document["services"]["postgres"]["volumes"]
            )
        )
        self.assertEqual(document["services"]["open-webui"]["ports"], ["127.0.0.1:18090:8080"])
        self.assertIn((os.path.join(DRILL_ROOT, "postgres"), 0o750), host.mkdir_calls)
        self.assertIn((os.path.join(DRILL_ROOT, "postgres"), 1000, 1001), host.chown_calls)
        frontend = os.path.join(DRILL_ROOT, Path(OWUI_DATA_DIR).name)
        uid, gid, mode = data_directory_permissions(OWUI_DATA_DIR)
        source = f"{backupset.set_dir(SET_LABEL)}/files/data-bulk-openwebui/"
        self.assertIn((frontend, mode), host.mkdir_calls)
        operations.assert_has_calls([
            mock.call.mkdir(frontend, mode=mode, parents=True, exist_ok=True),
            mock.call.run(["rsync", "-a", source, frontend + "/"], input=None, timeout=None),
            mock.call.chmod(frontend, mode),
            mock.call.chown(frontend, uid, gid),
        ])
        commands = [call[0] for call in host.calls]
        self.assertEqual(sum(command[0:2] == ("docker", "compose") and "down" in command for command in commands), 2)
        for path in (
            *(f"{DRILL_ROOT}/{name}" for name in ("postgres", "openwebui", "compose.yaml", "walk")),
            DRILL_PROTECTED_ROOT,
            DRILL_QDRANT_DATA_ROOT, DRILL_QDRANT_SNAPSHOTS_ROOT,
            DRILL_OPENSEARCH_DATA_ROOT, DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
        ):
            self.assertEqual(commands.count(("rm", "-rf", path)), 2)
        self.assertIn("cas-walk: ok — walked", out.getvalue())
        self.assertIn("retrieval-read: ok — read chunk", out.getvalue())

    def test_frontend_mode_failure_refuses_prepare_with_its_fix(self) -> None:
        host = FakeHost()
        out = io.StringIO()
        with (
            mock.patch.object(host, "chmod", side_effect=PermissionError("invented denial")) as chmod,
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(run(host), 1)
        _, _, mode = data_directory_permissions(OWUI_DATA_DIR)
        chmod.assert_called_once_with(os.path.join(DRILL_ROOT, Path(OWUI_DATA_DIR).name), mode)
        self.assertIn("prepare: refuse", out.getvalue())
        self.assertIn("invented denial", out.getvalue())
        self.assertIn(drill._PREPARE_FIX, out.getvalue())
        self.assertNotIn("tarball: ok", out.getvalue())

    def test_tarball_bash_probe_and_verify_restore_argv(self) -> None:
        host = FakeHost()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run(host), 0)
        bash = next(call[0] for call in host.calls if call[0][:2] == ("bash", "-c"))
        self.assertIn("set -o pipefail", bash[2])
        self.assertIn("base64 -w0", bash[2])
        self.assertIn("secrets.tar.age", bash[2])
        self.assertIn("tarball hash and age header passed for 2 recipient stanza(s)", out.getvalue())
        self.assertIn(f"verify: ok — pgBackRest repository verification reported status: ok; repository cipher {REPOSITORY_CIPHER}\n", out.getvalue())
        self.assertNotIn("tar -", bash[2])
        verify = next(
            call[0] for call in host.calls if "pgbackrest" in call[0] and "verify" in call[0]
        )
        commands = [call[0] for call in host.calls]
        info = tuple(pgbackrest.run_argv(DRILL_ROOT, "info", "--output=json"))
        self.assertEqual(commands[commands.index(verify) + 1], info)
        self.assertEqual(
            verify,
            tuple(
                stack.compose_argv(
                    DRILL_ROOT,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-u",
                    "postgres",
                    "postgres",
                    "pgbackrest",
                    "--stanza=gideon",
                    "verify",
                    "--output=text",
                    "--verbose",
                )
            ),
        )
        restore = next(
            call[0] for call in host.calls if "pgbackrest" in call[0] and "restore" in call[0]
        )
        self.assertIn("--set=20260902-110000F", restore)
        self.assertIn("--type=immediate", restore)
        self.assertIn("--archive-mode=off", restore)
        self.assertIn("--target-action=promote", restore)
        no_gpu = FakeHost(no_gpu=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(no_gpu), 0)
        no_gpu_restore = next(
            call[0] for call in no_gpu.calls if "pgbackrest" in call[0] and "restore" in call[0]
        )
        self.assertEqual(no_gpu_restore, tuple(arg for arg in restore if arg != "--target-action=promote"))

    def test_drill_refuses_a_verified_but_unreadable_or_wrong_cipher_repository(self) -> None:
        for reading, fix in ((info_json(99), "docs/runbooks/backup-restore.md §4"), (info_json(cipher="none"), report.apply_fix())):
            with self.subTest(reading=reading):
                host = FakeHost()
                host.repository_info = reading
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(run(host), 1)
                self.assertIn("verify: refuse", out.getvalue())
                self.assertIn(fix, out.getvalue())
                commands = [call[0] for call in host.calls]
                verify = tuple(pgbackrest.verify_argv(DRILL_ROOT))
                info = tuple(pgbackrest.run_argv(DRILL_ROOT, "info", "--output=json"))
                self.assertEqual(commands[commands.index(verify) + 1], info)
                self.assertFalse(any("pgbackrest" in argv and "restore" in argv for argv in commands))

    def test_tarball_and_verify_fail_before_postgres_and_teardown_runs(self) -> None:
        for failure in ("tarball", "verify"):
            host = FakeHost(
                fail_tarball=failure == "tarball",
                fail_verify=failure == "verify",
            )
            self.assertEqual(run(host), 1)
            commands = [call[0] for call in host.calls]
            self.assertFalse(any("restore" in command for command in commands))
            self.assertTrue(any(command[0:2] == ("docker", "compose") and "down" in command for command in commands))

    def test_failed_teardown_before_writes_a_failed_row_with_every_check_skipped(self) -> None:
        host = FakeHost(leftover=True)
        host.fail_down = True
        out = io.StringIO()
        with (
            mock.patch.object(drill.audit, "write_rows", wraps=drill.audit.write_rows) as writer,
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(run(host), 1)
        writer.assert_called_once()
        row, = writer.call_args.args[2]
        self.assertEqual(row.kind, "backup_drill")
        self.assertEqual(row.detail["result"], "failed")
        checks = cast(Mapping[str, str], row.detail["checks"])
        self.assertTrue(checks)
        self.assertEqual(set(checks.values()), {"skipped"})
        self.assertTrue({"refused_lock", "retry_at"}.isdisjoint(row.detail))
        self.assertEqual([line.split(":", 1)[0] for line in out.getvalue().splitlines()], ["teardown-before", "audit"])
        self.assertIn("teardown-before: refuse", out.getvalue())
        self.assertIn("audit: ok — backup drill failed", out.getvalue())
        self.assertEqual(host.lock_events, [
            ("take", backuplock.DRILL_LOCK.path, 0),
            ("release", backuplock.DRILL_LOCK.path, len(host.calls)),
        ])
        self.assertEqual(host.locks, {})

    def test_counts_drift_names_only_the_table_and_frontend_can_fail(self) -> None:
        host = FakeHost()
        host.counts["gideon"]["public.users"] += 1
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run(host), 0)
        self.assertIn("public.users", out.getvalue())
        self.assertNotIn("public.files", out.getvalue().split("counts:", 1)[-1].split("teardown:", 1)[0])

        host = FakeHost()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run(host, ready=False), 1)
        self.assertIn("frontend: refuse", out.getvalue())
        self.assertIn("logs open-webui", out.getvalue())

    def test_frontend_and_derived_store_log_reads_in_both_forms(self) -> None:
        services = (QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME)
        start = tuple(stack.compose_argv(DRILL_ROOT, "up", "-d", *services))
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(run(FakeHost(), ready=False), 1)
                row = next(line for line in out.getvalue().splitlines() if line.startswith("frontend: refuse"))
                assert_logs_fix(self, row.partition(" Fix: ")[2], ("open-webui",), DRILL_STACK)

                host = FakeHost()
                original_run = host.run

                def fail_store_start(
                    argv: Command, *, original_run=original_run, **kwargs: Any,
                ) -> subprocess.CompletedProcess[str]:
                    if tuple(argv) == start:
                        return completed(argv, returncode=1, stderr="fictitious derived store start failure")
                    return original_run(argv, **kwargs)

                out = io.StringIO()
                with mock.patch.object(host, "run", side_effect=fail_store_start), contextlib.redirect_stdout(out):
                    self.assertEqual(run(host), 1)
                row = next(line for line in out.getvalue().splitlines() if line.startswith("put-back: refuse"))
                self.assertIn("fictitious derived store start failure", row)
                assert_logs_fix(self, row.partition(" Fix: ")[2], services, DRILL_STACK)

    def test_audit_contains_checks_and_result(self) -> None:
        host = FakeHost()
        self.assertEqual(run(host), 0)
        audit_inputs = [call[1] or "" for call in host.calls if "gideon_audit" in call[0]]
        self.assertTrue(any('backup_drill' in value and '"result": "pass"' in value for value in audit_inputs))


if __name__ == "__main__":
    unittest.main()
