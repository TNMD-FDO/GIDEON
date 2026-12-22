"""Contracts for the CI sibling stack tool."""

import ast
import contextlib
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from derivedstores_fake import (
    LayoutStores,
    empty_store_secrets,
    matters_record_result,
    opensearch_authinfo_result,
    turn_reader_secrets,
)
from forms_harness import assert_logs_fix, command_form
from regenerate_render_fixtures import fixture_lockfile_inputs
from test_index_record import row_for
from test_owui import Frontend, factory_for
from test_render import artifact_source_files, trial_inputs
from test_render_ci import inputs

from gideon.host import cas, nogpu, owui, report, worker
from gideon.host import stack as host_stack
from gideon.host.index import matters
from gideon.host.index.record import GenerationRow
from gideon.host.index.sample import sample_name
from gideon.host.render import ARTIFACTS, RenderInputs
from gideon.host.render.api import (
    API_COURTS_PATH,
    API_INSTRUCTION_PATH,
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.ci import (
    CI_CAS_ROOT,
    CI_CASELAW_CAS_ROOT,
    CI_COURTS_DIGEST_LABEL,
    CI_OPENSEARCH_DATA_ROOT,
    CI_OPENSEARCH_RENDERED_DIR,
    CI_PORT,
    CI_QDRANT_DATA_ROOT,
    CI_ROOT,
    CI_SECRETS_DIR,
    CI_SKIPPED_SECRETS,
    CI_SPOOL_ROOT,
    CI_STACK,
    CI_WIPE_PATHS,
    CI_WORK_ROOT,
    EMBED_RELAY_SERVICE_NAME,
    RECORD_RELAY_SERVICE_NAME,
    RELAY_SERVICE_NAME,
    RERANK_RELAY_SERVICE_NAME,
    SIBLING_READER_ROLE,
    SIBLING_READER_SECRET_NAME,
    ci_compose_document,
    ci_instruction,
    ci_manifest,
    ci_relays,
)
from gideon.host.render.compose import container_name, network_name
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.engine import (
    EMBED_SECRET_NAME,
    ENGINE_SECRET_NAME,
    INTEGRATION_NETWORK_NAME,
    RERANK_SECRET_NAME,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_GID,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
    OPENSEARCH_UID,
)
from gideon.host.render.owui import EVAL_IDENTITY, GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.render.parse import (
    PARSE_CLIENT_DIRECTORY,
    PARSE_GID,
    PARSE_PRIVATE_DIR_MODE,
    PARSE_SPOOL_ROOT_MODE,
    PARSE_UID,
    parse_spool_paths,
)
from gideon.host.render.relay import RELAY_CONTAINER_PATH, RELAY_SOURCE
from gideon.host.render.searxng import SEARXNG_SECRET_NAME
from gideon.host.render.worker import DIR_MODE, WORKER_SERVICE_NAME
from gideon.host.report import StageResult
from gideon.host.secrets import PRODUCTION_SECRETS_DIR, EnsureResult
from gideon.host.steps.command import INSTALL_HOME
from gideon.host.sysio import Command, PathLike
from gideon.worker import corpuscheck
from tools.cistack import cli
from tools.cistack import run as cistack_run

ROOT = Path(__file__).resolve().parents[1]
SITE_PATH = Path("/etc/gideon/site.yaml")
TEMPLATE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
)
CI_SPOOL_DIRECTORIES = tuple(
    f"{CI_SPOOL_ROOT}/{path.name}" for path in (*parse_spool_paths(), PARSE_CLIENT_DIRECTORY)
)


def completed(
    argv: Sequence[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


class FakeHost:
    """A dict-backed Host whose command results are explicit and inspectable."""

    def __init__(self, *, euid: int = 0, network_returncode: int = 0) -> None:
        self.euid = euid
        self.network_returncode = network_returncode
        self.network_results: dict[str, int | OSError | subprocess.CompletedProcess[str]] = {}
        self.network_containers: dict[str, dict[str, object]] = {}
        self.job_id: int | None = None
        self.job_returncode = 0
        self.corpus_check_result: subprocess.CompletedProcess[str] | OSError | None = None
        self.generation_reply: tuple[int, str] = (0, "")
        self.manifest_replies: dict[str, tuple[int, str]] = {}
        self.turn_reader_authorized = True
        self.matters_rows: dict[str, GenerationRow] = {}
        self.matters_stores = LayoutStores()
        self.job_read_locks: list[bool] = []
        self.engine_lock_reads: list[tuple[str, bool]] = []
        self.failing_programs: set[str] = set()
        self.events: list[tuple[str, str]] = []
        self.files: dict[str, str] = {
            cistack_run.backuplock.LOCK_TABLE: "",
            os.fspath(SITE_PATH): (ROOT / "config/site.example.yaml").read_text(
                encoding="utf-8"
            ),
            **{
                str(PRODUCTION_SECRETS_DIR / name): f"fictitious production {name}\n"
                for name in (ENGINE_SECRET_NAME, EMBED_SECRET_NAME, RERANK_SECRET_NAME, SIBLING_READER_SECRET_NAME)
            },
        }
        self.stats: dict[str, os.stat_result | OSError] = {}
        self.read_errors: dict[str, OSError] = {}
        self.directories: set[str] = {CI_ROOT, CI_SECRETS_DIR, cistack_run.backuplock.LOCK_DIR}
        self.commands: list[tuple[str, ...]] = []
        self.inputs: list[tuple[tuple[str, ...], str | None]] = []
        self.locks: dict[str, str] = {}
        self.lock_events: list[tuple[str, str]] = []
        self.writes: list[tuple[str, int]] = []
        self.mkdirs: list[tuple[str, int]] = []
        self.chowns: list[tuple[str, int, int]] = []
        self.chmods: list[tuple[str, int]] = []
        self._seed_checkout()

    def _seed_checkout(self) -> None:
        for relative in ("host.lock", "images.lock", "models.lock"):
            path = ROOT / relative
            self.files[os.fspath(path)] = path.read_text(encoding="utf-8")
        self.files.update(artifact_source_files())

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
        self.commands.append(command)
        self.inputs.append((command, input))
        self.engine_lock_reads.append(
            (command[0], cistack_run.backuplock.ENGINE_LOCK.path in self.locks)
        )
        if command[0] in self.failing_programs:
            return completed(command, returncode=1, stderr="fixture failure\n")
        if command == tuple(host_stack.exec_argv(CI_ROOT, WORKER_SERVICE_NAME, "python", "-m", "gideon.worker.corpuscheck")):
            if isinstance(self.corpus_check_result, OSError):
                raise self.corpus_check_result
            if self.corpus_check_result is not None:
                return self.corpus_check_result
            return completed(command)
        generation_reply = matters_record_result(
            command, input, CI_ROOT, rows=self.matters_rows, events=self.matters_stores.events,
        )
        if generation_reply is not None:
            return generation_reply
        if command[:3] == ("docker", "network", "inspect"):
            network = command[3]
            outcome = self.network_results.get(network, self.network_returncode)
            if isinstance(outcome, OSError):
                raise outcome
            if isinstance(outcome, subprocess.CompletedProcess):
                return outcome
            return completed(
                command,
                returncode=outcome,
                stdout=json.dumps([{"Containers": self.network_containers.get(network, {})}]) + "\n",
                stderr="network unavailable\n" if outcome else "",
            )
        if input is not None and "FROM procrastinate_jobs" in input:
            self.events.append(("read-job", ""))
            self.job_read_locks.append(cistack_run.backuplock.ENGINE_LOCK.path in self.locks)
            return completed(
                command,
                returncode=self.job_returncode,
                stdout=f"{self.job_id}\n" if self.job_id is not None else "",
                stderr="record unavailable\n" if self.job_returncode else "",
            )
        if input is not None and "FROM public.index_generations" in input:
            code, stdout = self.generation_reply
            return completed(command, returncode=code, stdout=stdout, stderr="private diagnostic" if code else "")
        if input is not None and "FROM public.generation_documents" in input:
            [(code, stdout)] = [reply for name, reply in self.manifest_replies.items()
                                if worker.bind("v_name", name) in input]
            return completed(command, returncode=code, stdout=stdout, stderr="private diagnostic" if code else "")
        if command[:2] == ("docker", "compose") and "ps" in command:
            declared = host_stack.declared_services(self, command[3])
            if not isinstance(declared, tuple):
                return completed(command, returncode=1, stderr=declared.problem)
            rows = "\n".join(
                f'{{"Service":"{name}","State":"running","Health":"healthy"}}'
                for name in declared
            )
            return completed(command, stdout=rows + "\n")
        if command and command[0] == "rm" and len(command) == 3:
            self.remove(command[2])
        if command[:2] == ("getent", "group"):
            return completed(command, stdout="gideon:x:1001:\n")
        authinfo = opensearch_authinfo_result(
            command, input, CI_ROOT, authorized=self.turn_reader_authorized,
        )
        if authinfo is not None:
            return authinfo
        layout = self.matters_stores.result(command, input, CI_ROOT, files=self.files)
        if layout is not None:
            return layout
        return completed(command)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key in self.read_errors:
            raise self.read_errors[key]
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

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
        self.files[key] = text
        self.directories.add(os.path.dirname(key))
        self.writes.append((key, mode))
        self.events.append(("write", key))

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        self.engine_lock_reads.append(("exists", cistack_run.backuplock.ENGINE_LOCK.path in self.locks))
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path)
        if not self.exists(key):
            raise FileNotFoundError(key)
        prefix = key.rstrip("/") + "/"
        children: set[str] = set()
        for candidate in (*self.files, *self.directories):
            if not candidate.startswith(prefix):
                continue
            remainder = candidate.removeprefix(prefix)
            if remainder and "/" not in remainder:
                children.add(remainder)
        return sorted(children)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.stats:
            value = self.stats[key]
            if isinstance(value, OSError):
                raise value
            return value
        if not self.exists(path):
            raise FileNotFoundError(os.fspath(path))
        mode = 0o040755 if key in self.directories else 0o100644
        return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def hold_backup_lock(self, record: str) -> None:
        path = cistack_run.backuplock.BACKUP_LOCK.path
        info = os.stat_result((0o100600, 24680, os.makedev(0xAB, 0xCD), 1, 0, 0, 0, 0, 0, 0))
        self.stats[path] = info
        self.files[path] = record
        self.locks[path] = record
        self.files[cistack_run.backuplock.LOCK_TABLE] = (
            f"1: FLOCK ADVISORY WRITE 12345 "
            f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino} 0 EOF\n"
        )

    def chmod(self, path: PathLike, mode: int) -> None:
        self.chmods.append((os.fspath(path), mode))
        self.events.append(("chmod", os.fspath(path)))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chowns.append((os.fspath(path), uid, gid))
        self.events.append(("chown", os.fspath(path)))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del parents, exist_ok
        key = os.fspath(path)
        self.directories.add(key)
        self.mkdirs.append((key, mode))
        self.events.append(("mkdir", key))

    def remove(self, path: str) -> None:
        prefix = path.rstrip("/") + "/"
        self.files = {
            key: value
            for key, value in self.files.items()
            if key != path and not key.startswith(prefix)
        }
        self.directories = {
            key for key in self.directories if key != path and not key.startswith(prefix)
        }

    def geteuid(self) -> int:
        return self.euid

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_events.append(("take", key))
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        self.events.append(("take-lock", key))
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_events.append(("release", key))
        self.locks.pop(key, None)
        self.events.append(("release-lock", key))


def ci_stack() -> cistack_run.CiStack:
    return cistack_run.CiStack(
        project_dir=Path(CI_ROOT),
        secrets_dir=Path(CI_SECRETS_DIR),
        base_url=f"http://127.0.0.1:{CI_PORT}",
        checkout=ROOT,
    )


class Preconditions(unittest.TestCase):
    def result(self, host: FakeHost) -> StageResult:
        return cistack_run._preconditions(ci_stack(), host, site_path=SITE_PATH)

    def test_available_production_networks_are_named_in_the_row(self) -> None:
        host = FakeHost()

        result = self.result(host)

        self.assertTrue(result.ok)
        for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME):
            self.assertIn(f"{key} network", result.detail)
        self.assertEqual(
            host.commands,
            [("docker", "network", "inspect", network_name(key))
             for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME)],
        )

    def test_each_production_network_refusal_names_the_network_and_apply_fix(self) -> None:
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            with patch.object(report, "_installed_form", installed):
                for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME):
                    for outcome in (1, OSError("docker unavailable")):
                        with self.subTest(installed=installed, network=key, outcome=outcome):
                            host = FakeHost()
                            command = ("docker", "network", "inspect", network_name(key))
                            host.network_results[network_name(key)] = outcome

                            result = self.result(host)

                            self.assertFalse(result.ok)
                            self.assertEqual(result.name, "preconditions")
                            self.assertIn(f"{key} Docker network", result.detail)
                            self.assertEqual(result.fix, f"Run {prefix} apply, then retry.")
                            self.assertEqual(host.commands[-1], command)
                            self.assertEqual(host.writes, [])

    def test_refusal_matrix_names_the_fix_and_stops_at_preconditions(self) -> None:
        cases = (
            ("root", FakeHost(euid=1000), "tools.cistack up"),
            ("no GPU", self._no_gpu_host(), "no-gpu"),
            ("data root", self._missing_data_host(), "host provision"),
            ("network", FakeHost(network_returncode=1), "gideon apply"),
        )
        for name, host, expected in cases:
            with self.subTest(name=name):
                result = self.result(host)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.fix)
                self.assertEqual(result.name, "preconditions")
                if name == "network":
                    self.assertIn("integration Docker network", result.detail)
                    self.assertEqual(result.fix, "Run sudo python3 -m gideon apply, then retry.")
                elif name == "data root":
                    self.assertEqual(result.fix, "Run sudo python3 -m gideon host provision, then retry.")

    @staticmethod
    def _no_gpu_host() -> FakeHost:
        host = FakeHost()
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        return host

    @staticmethod
    def _missing_data_host() -> FakeHost:
        host = FakeHost()
        host.directories.remove(CI_ROOT)
        return host

    def test_foreign_render_file_refuses_before_writing(self) -> None:
        host = FakeHost()
        foreign = f"{CI_ROOT}/notes.txt"
        host.files[foreign] = "hand-written\n"
        fake_inputs = cast(RenderInputs, object())
        with (
            patch.object(cistack_run, "ci_compose_document", return_value={"services": {}}),
            patch.object(cistack_run, "ci_env_file", return_value=""),
            patch.object(cistack_run, "ci_manifest", return_value=""),
        ):
            result = cistack_run._render_stage(ci_stack(), host, fake_inputs)
        self.assertFalse(result.ok)
        self.assertIn("notes.txt", result.detail)
        self.assertEqual(host.writes, [])

    def test_foreign_file_in_the_api_directory_refuses_before_writing(self) -> None:
        host = FakeHost()
        host.directories.add(f"{CI_ROOT}/{API_SERVICE_NAME}")
        host.files[f"{CI_ROOT}/{API_INSTRUCTION_PATH}"] = "fixture instruction\n"
        host.files[f"{CI_ROOT}/{API_COURTS_PATH}"] = "fixture court file\n"
        host.files[f"{CI_ROOT}/{API_SERVICE_NAME}/notes.txt"] = "hand-written\n"

        result = cistack_run._render_stage(ci_stack(), host, inputs())

        self.assertFalse(result.ok)
        self.assertIn(f"{API_SERVICE_NAME}/notes.txt", result.detail)
        self.assertNotIn(API_INSTRUCTION_PATH, result.detail)
        self.assertNotIn(API_COURTS_PATH, result.detail)
        self.assertEqual(host.writes, [])

    def test_foreign_file_in_opensearch_directories_refuses_before_writing(self) -> None:
        for relative in ("opensearch/notes.txt", "opensearch/security/notes.txt"):
            with self.subTest(path=relative):
                host = FakeHost()
                host.directories.update(
                    {CI_OPENSEARCH_RENDERED_DIR, f"{CI_OPENSEARCH_RENDERED_DIR}/security"}
                )
                host.files[f"{CI_ROOT}/{relative}"] = "hand-written\n"

                result = cistack_run._render_stage(ci_stack(), host, inputs())

                self.assertFalse(result.ok)
                self.assertEqual(result.name, "render")
                self.assertIn(relative, result.detail)
                self.assertEqual(host.writes, [])

    def test_render_writes_store_files_and_creates_data_roots(self) -> None:
        host = FakeHost()
        lockfiles, case_law_dates = fixture_lockfile_inputs()
        render_inputs = inputs(
            checkout=str(ROOT), lockfile_courts=lockfiles, lockfile_case_law_dates=case_law_dates,
        )
        court_artifact, = (artifact for artifact in ARTIFACTS if artifact.relative_path == API_COURTS_PATH)
        opensearch_artifacts = tuple(
            artifact
            for artifact in ARTIFACTS
            if OPENSEARCH_SERVICE_NAME in artifact.owners
        )

        result = cistack_run._render_stage(ci_stack(), host, render_inputs)

        self.assertTrue(result.ok)
        self.assertIn(f"{CI_ROOT}/{API_SERVICE_NAME}", host.directories)
        self.assertIn("API instruction", result.detail)
        self.assertIn("court file", result.detail)
        self.assertIn("OpenSearch settings and security files", result.detail)
        self.assertIn("Qdrant and OpenSearch data roots", result.detail)
        self.assertIn("case-law store", result.detail)
        self.assertEqual(len(opensearch_artifacts), 7)
        self.assertEqual(
            host.writes,
            [
                (f"{CI_ROOT}/compose.yaml", 0o644),
                (f"{CI_ROOT}/open-webui/env", 0o600),
                (f"{CI_ROOT}/open-webui/manifest.yaml", 0o644),
                (f"{CI_ROOT}/{API_INSTRUCTION_PATH}", 0o644),
                (f"{CI_ROOT}/{API_COURTS_PATH}", 0o644),
            ]
            + [
                (f"{CI_ROOT}/{artifact.relative_path}", 0o644)
                for artifact in opensearch_artifacts
            ],
        )
        for artifact in opensearch_artifacts:
            with self.subTest(artifact=artifact.name):
                self.assertEqual(artifact.mode, 0o644)
                self.assertEqual(
                    host.files[f"{CI_ROOT}/{artifact.relative_path}"],
                    artifact.emit(render_inputs),
                )
        self.assertEqual(
            host.files[f"{CI_ROOT}/{API_INSTRUCTION_PATH}"],
            ci_instruction(render_inputs),
        )
        self.assertEqual(court_artifact.owners, (API_SERVICE_NAME,))
        court_text = host.files[f"{CI_ROOT}/{API_COURTS_PATH}"]
        self.assertEqual(court_text, court_artifact.emit(render_inputs))
        compose = yaml.safe_load(host.files[f"{CI_ROOT}/compose.yaml"])
        relay_source = ROOT / RELAY_SOURCE
        self.assertTrue(relay_source.is_file(), relay_source)
        for row in ci_relays(render_inputs):
            self.assertEqual(
                compose["services"][row.service_name]["volumes"],
                [f"{relay_source}:{RELAY_CONTAINER_PATH}:ro"],
            )
        self.assertEqual(
            compose["services"][API_SERVICE_NAME]["labels"][CI_COURTS_DIGEST_LABEL],
            hashlib.sha256(court_text.encode("utf-8")).hexdigest(),
        )
        self.assertIn((CI_QDRANT_DATA_ROOT, 0o750), host.mkdirs)
        self.assertIn((CI_OPENSEARCH_DATA_ROOT, 0o700), host.mkdirs)
        self.assertIn((CI_OPENSEARCH_RENDERED_DIR, 0o755), host.mkdirs)
        self.assertIn((f"{CI_OPENSEARCH_RENDERED_DIR}/security", 0o755), host.mkdirs)
        service_gid = cistack_run.secrets.service_group_gid(host)
        assert service_gid is not None
        self.assertIn((CI_QDRANT_DATA_ROOT, 0, service_gid), host.chowns)
        self.assertIn((CI_OPENSEARCH_DATA_ROOT, OPENSEARCH_UID, OPENSEARCH_GID), host.chowns)
        roots = ((CI_WORK_ROOT, DIR_MODE), (CI_CAS_ROOT, cas.DIRECTORY_MODE),
                 (CI_CASELAW_CAS_ROOT, cas.DIRECTORY_MODE))
        for root, mode in roots:
            self.assertEqual([entry for entry in host.mkdirs if entry[0] == root], [(root, mode)])
            self.assertEqual([entry for entry in host.chowns if entry[0] == root], [(root, 0, service_gid)])
            self.assertEqual([entry for entry in host.chmods if entry[0] == root], [(root, mode)])
        host.writes.clear()
        self.assertTrue(cistack_run._render_stage(ci_stack(), host, render_inputs).ok)
        self.assertEqual(len(host.writes), 5 + len(opensearch_artifacts))
        for root, mode in roots:
            self.assertEqual([entry for entry in host.mkdirs if entry[0] == root], [(root, mode)])
            self.assertEqual([entry for entry in host.chowns if entry[0] == root], [(root, 0, service_gid)])
            self.assertEqual([entry for entry in host.chmods if entry[0] == root], [(root, mode)])

    def test_render_leaves_existing_data_roots_untouched(self) -> None:
        host = FakeHost()
        roots = {CI_QDRANT_DATA_ROOT, CI_OPENSEARCH_DATA_ROOT, CI_WORK_ROOT, CI_CAS_ROOT, CI_CASELAW_CAS_ROOT}
        host.directories.update(roots)
        text = "Fictitious case-law object."
        object_path = cas.object_path(hashlib.sha256(text.encode()).hexdigest(), CI_CASELAW_CAS_ROOT)
        host.directories.update((str(object_path.parent), str(object_path.parent.parent)))
        host.files[str(object_path)] = text

        result = cistack_run._render_stage(ci_stack(), host, inputs())

        self.assertTrue(result.ok)
        self.assertEqual(host.files[str(object_path)], text)
        self.assertFalse(any(path in roots for path, _ in host.mkdirs))
        self.assertFalse(any(path in roots for path, _, _ in host.chowns))
        self.assertFalse(any(path in roots for path, _ in host.chmods))

    def test_render_owns_the_spool_directories_and_repairs_an_interrupted_converge(self) -> None:
        host = FakeHost()
        expected = {
            CI_SPOOL_ROOT: (0, 0, PARSE_SPOOL_ROOT_MODE),
            **dict.fromkeys(CI_SPOOL_DIRECTORIES, (PARSE_UID, PARSE_GID, PARSE_PRIVATE_DIR_MODE)),
        }
        chown = host.chown

        def stop_at_the_first_socket_directory(path: PathLike, uid: int, gid: int) -> None:
            if os.fspath(path) == CI_SPOOL_DIRECTORIES[0]:
                raise OSError("fictitious interruption")
            chown(path, uid, gid)

        with patch.object(host, "chown", stop_at_the_first_socket_directory):
            self.assertFalse(cistack_run._render_stage(ci_stack(), host, inputs()).ok)
        self.assertIn(CI_SPOOL_DIRECTORIES[0], host.directories)
        host.mkdirs.clear()
        host.chowns.clear()
        host.chmods.clear()

        self.assertTrue(cistack_run._render_stage(ci_stack(), host, inputs()).ok)
        self.assertTrue(expected.keys() <= host.directories)
        self.assertEqual(
            [entry for entry in host.mkdirs if entry[0] in expected],
            [(path, mode) for path, (_, _, mode) in expected.items()],
        )
        self.assertEqual(
            [entry for entry in host.chowns if entry[0] in expected],
            [(path, uid, gid) for path, (uid, gid, _) in expected.items()],
        )
        self.assertEqual(
            [entry for entry in host.chmods if entry[0] in expected],
            [(path, mode) for path, (_, _, mode) in expected.items()],
        )


class SmokeCommand(unittest.TestCase):
    def test_backup_lock_skips_without_commands_or_a_take(self) -> None:
        record = cistack_run.backuplock.Record(
            "fixture restore", 12345, datetime(2026, 1, 1, tzinfo=UTC),
        )
        for text in (record.to_json(), "unreadable fixture record"):
            with self.subTest(record=text):
                host = FakeHost()
                host.hold_backup_lock(text)
                before_files = host.files.copy()
                before_directories = host.directories.copy()
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(
                        ci_stack(), host, site_path=SITE_PATH,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated a held box"),
                    )

                holder = (
                    f"{record.command} since {record.started.isoformat()} (pid {record.pid})"
                    if text == record.to_json()
                    else "another gideon command, its record unreadable"
                )
                self.assertEqual(code, 0)
                self.assertEqual(output.getvalue().splitlines(), [
                    "preconditions: ok — engine lock taken",
                    f"skipped: ok — the backup lock is held by {holder}; the box is held, "
                    "the sibling untouched, nothing evaluated, nothing recorded",
                ])
                self.assertEqual(host.commands, [])
                self.assertEqual(host.writes, [])
                self.assertEqual(host.files, before_files)
                self.assertEqual(host.directories, before_directories)
                engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                self.assertEqual(host.locks, {cistack_run.backuplock.BACKUP_LOCK.path: text})

    def test_backup_read_errors_refuse_and_release_before_any_command(self) -> None:
        for source in ("stat", "table", "record"):
            with self.subTest(source=source):
                host = FakeHost()
                host.hold_backup_lock("fixture record")
                path = cistack_run.backuplock.BACKUP_LOCK.path
                error = OSError("fixture lock read failure")
                if source == "stat":
                    host.stats[path] = error
                else:
                    host.read_errors[
                        cistack_run.backuplock.LOCK_TABLE if source == "table" else path
                    ] = error
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(
                        ci_stack(), host, site_path=SITE_PATH,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated after a read failure"),
                    )
                self.assertEqual(code, 1)
                self.assertEqual(output.getvalue().splitlines(), [
                    "preconditions: refuse — the backup lock could not be read: fixture lock read failure "
                    "Fix: Repair access to the backup lock and the kernel lock table, then retry.",
                ])
                self.assertEqual(host.commands, [])
                self.assertEqual(host.writes, [])
                engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                self.assertNotIn(engine_path, host.locks)

    def test_absent_network_skips_smoke_but_up_keeps_its_refusal(self) -> None:
        for verb in ("smoke", "up"):
            for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME):
                with self.subTest(verb=verb, network=key):
                    host = FakeHost()
                    network = network_name(key)
                    host.network_results[network] = completed(
                        ["docker", "network", "inspect", network], returncode=1,
                        stderr=f"Error response from daemon: network {network} not found\n",
                    )
                    before_files = host.files.copy()
                    before_directories = host.directories.copy()
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        if verb == "smoke":
                            code = cistack_run.smoke(
                                ci_stack(), host, site_path=SITE_PATH,
                                run_eval=lambda *args, **kwargs: self.fail("evaluated a down stack"),
                            )
                        else:
                            code = cistack_run.up(ci_stack(), host, site_path=SITE_PATH)

                    if verb == "smoke":
                        self.assertEqual(code, 0)
                        self.assertEqual(output.getvalue().splitlines(), [
                            "preconditions: ok — engine lock taken",
                            f"skipped: ok — the production stack is down: the {key} Docker network is absent; "
                            "the sibling untouched, nothing evaluated, nothing recorded",
                        ])
                    else:
                        self.assertEqual(code, 1)
                        self.assertEqual(output.getvalue().splitlines(), [
                            f"preconditions: refuse — {key} Docker network is unavailable: "
                            f"Error response from daemon: network {network} not found "
                            "Fix: Run sudo python3 -m gideon apply, then retry.",
                        ])
                    self.assertEqual(host.commands, [
                        ("docker", "network", "inspect", network_name(name))
                        for name in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME)
                        if name == INTEGRATION_NETWORK_NAME or key == INTERNAL_NETWORK_NAME
                    ])
                    self.assertEqual(host.files, before_files)
                    self.assertEqual(host.directories, before_directories)
                    self.assertEqual(host.writes, [])
                    engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                    self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                    self.assertEqual(host.locks, {})

    def test_other_network_failures_refuse_smoke_with_the_apply_fix(self) -> None:
        for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME):
            network = network_name(key)
            failures = (
                (1, f"{key} Docker network is unavailable: network unavailable | "
                 + json.dumps([{"Containers": {}}])),
                (OSError("docker unavailable"), f"{key} Docker network could not be inspected: docker unavailable"),
                (
                    completed(
                        ["docker", "network", "inspect", network], returncode=1,
                        stderr="network fixture-unrelated not found\n",
                    ),
                    f"{key} Docker network is unavailable: network fixture-unrelated not found",
                ),
            )
            for outcome, detail in failures:
                with self.subTest(network=key, outcome=outcome):
                    host = FakeHost()
                    host.network_results[network] = outcome
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        code = cistack_run.smoke(
                            ci_stack(), host, site_path=SITE_PATH,
                            run_eval=lambda *args, **kwargs: self.fail("evaluated after a network failure"),
                        )
                    self.assertEqual(code, 1)
                    self.assertEqual(output.getvalue().splitlines(), [
                        f"preconditions: refuse — {detail} Fix: Run sudo python3 -m gideon apply, then retry.",
                    ])
                    self.assertEqual(host.writes, [])
                    engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                    self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                    self.assertEqual(host.locks, {})

    def test_first_skip_wins_when_multiple_conditions_hold(self) -> None:
        for engine, backup, job, reason in (
            (True, True, True, "engine busy"),
            (False, True, False, "the backup lock is held"),
            (False, True, True, "the backup lock is held"),
            (False, False, True, "a sample build is running"),
        ):
            with self.subTest(engine=engine, backup=backup, job=job):
                host = FakeHost()
                network = network_name(INTEGRATION_NETWORK_NAME)
                host.network_results[network] = completed(
                    ["docker", "network", "inspect", network], returncode=1,
                    stderr=f"network {network} not found\n",
                )
                host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
                if backup:
                    host.hold_backup_lock("unreadable fixture record")
                engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                if engine:
                    host.locks[engine_path] = cistack_run.backuplock.Record(
                        "fixture evaluation", os.getpid() + 1, datetime(2026, 1, 1, tzinfo=UTC),
                    ).to_json()
                if job:
                    host.job_id = 12345
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(
                        ci_stack(), host, site_path=SITE_PATH,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated despite a skip"),
                    )
                self.assertEqual(code, 0)
                self.assertEqual(len(output.getvalue().splitlines()), 2)
                self.assertIn(f"skipped: ok — {reason}", output.getvalue())
                self.assertEqual(host.job_read_locks, [] if engine or backup else [True])
                self.assertEqual(len(host.commands), 0 if engine or backup else 1)
                self.assertFalse(any(command[:3] == ("docker", "network", "inspect") for command in host.commands))
                self.assertEqual(host.writes, [])
                self.assertNotIn(("take", cistack_run.backuplock.BACKUP_LOCK.path), host.lock_events)

    def test_smoke_inspects_once_and_up_keeps_its_rows_with_a_backup_hold(self) -> None:
        outputs: list[list[str]] = []
        evaluated: list[bool] = []

        def run_eval(*args: object, **kwargs: object) -> int:
            evaluated.append(True)
            return 0

        success = StageResult("fixture-stage", True, "fixture ready", "")
        with (
            patch.object(cistack_run, "_secrets_stage", return_value=(success, cast(RenderInputs, object()))),
            patch.object(cistack_run, "_render_stage", return_value=success),
            patch.object(cistack_run, "_stores_stage", return_value=success),
            patch.object(cistack_run, "_start_stage", return_value=success),
            patch.object(cistack_run, "_manifest_stage", return_value=success),
            patch.object(cistack_run, "_verify_stage", return_value=success),
        ):
            for verb, backup_held in (("up", False), ("up", True), ("smoke", False)):
                with self.subTest(verb=verb, backup_held=backup_held):
                    host = FakeHost()
                    host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
                    if backup_held:
                        host.hold_backup_lock("unreadable fixture record")
                        host.read_errors[cistack_run.backuplock.LOCK_TABLE] = OSError("must not read")
                    if verb == "smoke":
                        network = network_name(INTEGRATION_NETWORK_NAME)
                        host.network_results[network] = completed(
                            ["docker", "network", "inspect", network],
                            stderr=f"network {network} not found\n",
                        )
                    evaluated.clear()
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        if verb == "smoke":
                            code = cistack_run.smoke(
                                ci_stack(), host, site_path=SITE_PATH, run_eval=run_eval,
                            )
                        else:
                            code = cistack_run.up(ci_stack(), host, site_path=SITE_PATH)
                    self.assertEqual(code, 0)
                    rows = output.getvalue().splitlines()
                    outputs.append(rows)
                    self.assertEqual(rows[0],
                        "preconditions: ok — root, render inputs, CI data root, integration network, "
                        "and internal network are available; engine lock taken",
                    )
                    self.assertEqual(evaluated, [True] if verb == "smoke" else [])
                    self.assertEqual(host.job_read_locks, [True])
                    self.assertEqual(
                        [command for command in host.commands if command[:3] == ("docker", "network", "inspect")],
                        [("docker", "network", "inspect", network_name(key))
                         for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME)],
                    )
                    engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                    self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                    self.assertNotIn(engine_path, host.locks)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[2][:-1], outputs[0])
        self.assertEqual(outputs[2][-1], "smoke: ok — eval run --slice smoke --stack ci --kind smoke exited 0")

    def test_busy_engine_skips_without_running_commands_or_touching_the_sibling(self) -> None:
        host = FakeHost()
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        host.locks[lock_path] = json.dumps(
            {
                "command": "eval run --slice general-smoke",
                "pid": os.getpid() + 1,
                "started": "2026-01-01T00:00:00+00:00",
            }
        )
        output = io.StringIO()
        with (
            patch.object(cistack_run, "_up_stages") as up_stages,
            contextlib.redirect_stdout(output),
        ):
            code = cli.main(
                ["smoke"], host=host, checkout=ROOT, site_path=SITE_PATH,
                run_eval=lambda *args, **kwargs: self.fail("run_eval called while busy"),
            )

        self.assertEqual(code, 0)
        self.assertIn("eval run --slice general-smoke", output.getvalue())
        self.assertIn("skipped: ok", output.getvalue())
        self.assertEqual(host.commands, [])
        self.assertEqual(host.writes, [])
        up_stages.assert_not_called()

    def test_live_sample_job_skips_even_when_an_interrupted_builder_released_its_lock(self) -> None:
        """A queued or running job outlives its client's interrupted wait."""
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                host = FakeHost()
                host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
                lock_path = cistack_run.backuplock.ENGINE_LOCK.path
                if interrupted:
                    host.take_lock(lock_path, json.dumps({
                        "command": "index build caselaw --sample example-audit",
                        "pid": os.getpid(),
                        "started": "2026-01-01T00:00:00+00:00",
                    }))
                host.job_id = 12345
                if interrupted:
                    host.release_lock(lock_path)
                host.events.clear()
                before_files = host.files.copy()
                before_directories = host.directories.copy()
                output = io.StringIO()

                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(
                        ci_stack(), host, site_path=SITE_PATH, sleep=lambda _: None,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated a live build"),
                    )

                self.assertEqual(code, 0)
                self.assertEqual(output.getvalue().splitlines(), [
                    "preconditions: ok — engine lock taken",
                    "skipped: ok — a sample build is running on the sibling (job 12345); "
                    "the sibling untouched, nothing evaluated, nothing recorded",
                ])
                self.assertEqual(host.job_read_locks, [True])
                self.assertEqual(
                    [event for event in host.events if event[1] != cistack_run.backuplock.LOCK_DIR],
                    [("take-lock", lock_path), ("read-job", ""), ("release-lock", lock_path)],
                )
                self.assertEqual(host.files, before_files)
                self.assertEqual(host.directories, before_directories)
                self.assertEqual(len(host.commands), 1)
                self.assertIn("exec", host.commands[0])
                self.assertNotIn(lock_path, host.locks)

    def test_up_refuses_a_live_sample_job_with_a_wait_or_rejoin_fix(self) -> None:
        """A convergence never recreates the containers of a running build."""
        host = FakeHost()
        host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
        host.job_id = 12345
        before_files = host.files.copy()
        before_directories = host.directories.copy()
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            code = cistack_run.up(ci_stack(), host, site_path=SITE_PATH, sleep=lambda _: None)

        self.assertEqual(code, 1)
        detail, fix = output.getvalue().strip().split(" Fix: ")
        self.assertEqual(detail, "preconditions: refuse — a sample build is running on the sibling (job 12345)")
        self.assertIn("Wait for the build's job or rejoin it", fix)
        self.assertIn("index build caselaw --sample", fix)
        self.assertEqual(host.job_read_locks, [True])
        self.assertEqual(
            [event for event in host.events if event[1] != cistack_run.backuplock.LOCK_DIR],
            [("take-lock", lock_path), ("read-job", ""), ("release-lock", lock_path)],
        )
        self.assertEqual(host.files, before_files)
        self.assertEqual(host.directories, before_directories)
        self.assertEqual(len(host.commands), 1)
        self.assertIn("exec", host.commands[0])
        self.assertNotIn(lock_path, host.locks)

    def test_failed_live_job_read_refuses_up_and_smoke_before_touching_the_sibling(self) -> None:
        """An unreadable queue cannot show that a convergence is safe."""
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for verb in ("up", "smoke"):
                    with self.subTest(verb=verb):
                        host = FakeHost()
                        host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
                        host.job_returncode = 2
                        before_files = host.files.copy()
                        before_directories = host.directories.copy()
                        output = io.StringIO()
                        action = cistack_run.up if verb == "up" else cistack_run.smoke

                        with contextlib.redirect_stdout(output):
                            code = action(ci_stack(), host, site_path=SITE_PATH, sleep=lambda _: None)

                        self.assertEqual(code, 1)
                        detail, _, fix = output.getvalue().strip().partition(" Fix: ")
                        self.assertEqual(detail, "preconditions: refuse — index job query failed (exit 2)")
                        self.assertTrue(fix.startswith("Run "), fix)
                        read, separator, tail = fix.removeprefix("Run ").partition(", ")
                        assert_logs_fix(self, read, ("postgres",), CI_STACK)
                        self.assertEqual(separator + tail, f", then run sudo python3 -m tools.cistack {verb} again.")
                        self.assertEqual(host.job_read_locks, [True])
                        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
                        self.assertEqual(
                            [event for event in host.events if event[1] != cistack_run.backuplock.LOCK_DIR],
                            [("take-lock", lock_path), ("read-job", ""), ("release-lock", lock_path)],
                        )
                        self.assertEqual(host.files, before_files)
                        self.assertEqual(host.directories, before_directories)
                        self.assertEqual(len(host.commands), 1)
                        self.assertNotIn(lock_path, host.locks)

    def test_smoke_converges_then_calls_eval_with_selected_checkout(self) -> None:
        host = FakeHost()
        events: list[str] = []
        evaluated: list[tuple[object, dict[str, object]]] = []

        def up_stages(*args: object, **kwargs: object) -> int:
            del args, kwargs
            events.append("up")
            return 0

        def run_eval(args: object, **kwargs: object) -> int:
            events.append("smoke")
            evaluated.append((args, kwargs))
            return 0

        selected = ROOT / "selected-checkout"
        with (
            patch.object(cistack_run, "_up_stages", side_effect=up_stages),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main(
                ["smoke", "--checkout", str(selected)],
                host=host,
                checkout=ROOT,
                site_path=SITE_PATH,
                run_eval=run_eval,
            )

        self.assertEqual(code, 0)
        self.assertEqual(events, ["up", "smoke"])
        self.assertEqual(len(evaluated), 1)
        args, kwargs = evaluated[0]
        self.assertEqual(vars(args), {
            "slice": "smoke", "stack": "ci", "kind": "smoke", "set": None,
            "ranked": None, "decision": False, "force": False,
        })
        self.assertIs(kwargs["host"], host)
        self.assertEqual(kwargs["checkout_root"], selected)
        self.assertNotEqual(kwargs["checkout_root"], ROOT)
        self.assertEqual(
            host.lock_events,
            [("take", cistack_run.backuplock.ENGINE_LOCK.path),
             ("release", cistack_run.backuplock.ENGINE_LOCK.path)],
        )
        self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_failed_convergence_releases_the_lock_without_evaluating(self) -> None:
        host = FakeHost()
        with (
            patch.object(cistack_run, "_up_stages", return_value=1),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cistack_run.smoke(
                ci_stack(), host, site_path=SITE_PATH,
                run_eval=lambda *args, **kwargs: self.fail("run_eval called after failed up"),
            )

        self.assertEqual(code, 1)
        self.assertEqual(host.lock_events[-1], ("release", cistack_run.backuplock.ENGINE_LOCK.path))
        self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_up_refuses_held_engine_lock_before_any_argv(self) -> None:
        host = FakeHost()
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        host.locks[lock_path] = json.dumps(
            {
                "command": "tools.cistack smoke",
                "pid": os.getpid() + 1,
                "started": "2026-01-01T00:00:00+00:00",
            }
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cistack_run.up(ci_stack(), host, site_path=SITE_PATH)

        self.assertEqual(code, 1)
        self.assertIn("tools.cistack smoke", output.getvalue())
        self.assertIn("ps -p", output.getvalue())
        self.assertEqual(host.commands, [])


class Stages(unittest.TestCase):
    def test_up_waits_for_every_rendered_service_to_be_healthy(self) -> None:
        always_relays = (RELAY_SERVICE_NAME, RECORD_RELAY_SERVICE_NAME, EMBED_RELAY_SERVICE_NAME)
        success = StageResult("fixture-stage", True, "fixture ready", "")
        for render_inputs, relays in (
            (inputs(), (*always_relays, RERANK_RELAY_SERVICE_NAME)),
            (trial_inputs(), always_relays),
        ):
            with self.subTest(profile=render_inputs.profile.name):
                sibling = ci_stack()
                host = FakeHost()
                output = io.StringIO()

                def sleep(_seconds: float) -> None:
                    self.fail("verify unexpectedly slept")

                with (
                    patch.object(cistack_run, "_secrets_stage", return_value=(success, render_inputs)),
                    patch.object(cistack_run, "_stores_stage", return_value=success),
                    patch.object(cistack_run, "_manifest_stage", return_value=success),
                    patch.object(cistack_run.apply, "wait_for_services", return_value=(
                        False, "fictitious relay is unhealthy", relays[-1],
                    )) as wait,
                    contextlib.redirect_stdout(output),
                ):
                    code = cistack_run.up(sibling, host, site_path=SITE_PATH, sleep=sleep)

                self.assertEqual(code, 1, output.getvalue())
                self.assertIn("verify: refuse — fictitious relay is unhealthy", output.getvalue())
                self.assertNotIn("sample-texts:", output.getvalue())
                self.assertFalse(any(sql and "FROM public.index_generations" in sql for _, sql in host.inputs))
                self.assertIn(f"logs {relays[-1]}", output.getvalue())
                declared = host_stack.declared_services(host, sibling.project_dir)
                assert isinstance(declared, tuple)
                count = len(cistack_run.CI_SERVICES)
                self.assertEqual(declared[:count], cistack_run.CI_SERVICES)
                self.assertEqual(declared[count:], relays)
                wait.assert_called_once_with(
                    host, sibling.project_dir, declared, sleep, exact=True, require_healthy=True,
                )

    def test_up_stage_order_stops_after_first_refusal(self) -> None:
        host = FakeHost()
        events: list[str] = []

        def preconditions(*args: object, **kwargs: object) -> StageResult:
            del args, kwargs
            events.append("preconditions")
            return StageResult("preconditions", True, "ready", "")

        def secrets_stage(*args: object, **kwargs: object) -> tuple[StageResult, RenderInputs | None]:
            del args, kwargs
            events.append("secrets")
            return StageResult("secrets", False, "refused", "fix"), None

        def render_stage(*args: object, **kwargs: object) -> StageResult:
            del args, kwargs
            events.append("render")
            return StageResult("render", True, "", "")

        with (
            patch.object(cistack_run, "_preconditions", preconditions),
            patch.object(cistack_run, "_secrets_stage", secrets_stage),
            patch.object(cistack_run, "_render_stage", render_stage),
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cistack_run.up(ci_stack(), host, site_path=SITE_PATH, sleep=lambda _: None)
        self.assertEqual(code, 1)
        self.assertEqual(events, ["preconditions", "secrets"])
        self.assertNotIn("render: ok", output.getvalue())

    def test_up_refuses_unavailable_production_secret_files_before_render_and_start(self) -> None:
        render_inputs = inputs()
        for name in (ENGINE_SECRET_NAME, EMBED_SECRET_NAME, RERANK_SECRET_NAME, SIBLING_READER_SECRET_NAME):
            path = PRODUCTION_SECRETS_DIR / name
            for problem in ("missing", "directory", "unreadable"):
                with self.subTest(name=name, problem=problem), command_form(False):
                    sibling = ci_stack()
                    host = FakeHost()
                    if problem == "missing":
                        del host.files[str(path)]
                        detail = "Production secret file is missing"
                    elif problem == "directory":
                        del host.files[str(path)]
                        host.directories.add(str(path))
                        detail = "Production secret is not a regular file"
                    else:
                        host.stats[str(path)] = PermissionError("fictitious private diagnostic")
                        detail = "Production secret file could not be inspected"
                    output = io.StringIO()
                    with (
                        patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
                        patch.object(cistack_run.secrets, "ensure_generated", return_value=EnsureResult()),
                        patch.object(cistack_run, "load_render_inputs", return_value=(render_inputs, "", "", "", "", ())),
                        patch.object(host, "stat", wraps=host.stat) as stat_file,
                        patch.object(host, "read_text", wraps=host.read_text) as read_text,
                        contextlib.redirect_stdout(output),
                    ):
                        code = cistack_run.up(sibling, host, site_path=SITE_PATH, sleep=lambda _: None)
                    self.assertEqual(code, 1, output.getvalue())
                    rows = output.getvalue().splitlines()
                    self.assertEqual(len(rows), 2, rows)
                    self.assertTrue(rows[0].startswith("preconditions: ok"), rows)
                    self.assertIn(f"secrets: refuse — {detail}: {path}", rows[1])
                    self.assertIn(f"{report.command('apply')} from {INSTALL_HOME}", rows[1])
                    self.assertIn("on production", rows[1])
                    self.assertIn("sudo python3 -m tools.cistack up again", rows[1])
                    if name == SIBLING_READER_SECRET_NAME:
                        self.assertIn(report.command("upgrade <tag>"), rows[1])
                        self.assertIn(SIBLING_READER_ROLE, rows[1])
                    self.assertNotIn("fictitious private diagnostic", rows[1])
                    stat_file.assert_any_call(path)
                    for call in read_text.call_args_list:
                        self.assertFalse(Path(call.args[0]).is_relative_to(PRODUCTION_SECRETS_DIR))
                    self.assertEqual(host.writes, [])
                    self.assertNotIn(f"{CI_ROOT}/compose.yaml", host.files)
                    self.assertFalse(any(argv[:2] == ("docker", "compose") and "up" in argv for argv in host.commands))
                    self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_idempotent_up_reuses_the_same_ordered_stages(self) -> None:
        host = FakeHost()
        inputs = cast(RenderInputs, object())
        events: list[str] = []

        def record(name: str, result: StageResult) -> Callable[..., StageResult]:
            def stage(*args: object, **kwargs: object) -> StageResult:
                del args, kwargs
                events.append(name)
                return result

            return stage

        def secrets_stage(*args: object, **kwargs: object) -> tuple[StageResult, RenderInputs]:
            del args, kwargs
            events.append("secrets")
            return StageResult("secrets", True, "", ""), inputs

        with (
            patch.object(cistack_run, "_preconditions", record("preconditions", StageResult("preconditions", True, "", ""))),
            patch.object(cistack_run, "_secrets_stage", secrets_stage),
            patch.object(cistack_run, "_render_stage", record("render", StageResult("render", True, "", ""))),
            patch.object(cistack_run, "_stores_stage", record("stores", StageResult("stores", True, "", ""))),
            patch.object(cistack_run, "_start_stage", record("start", StageResult("start", True, "", ""))),
            patch.object(cistack_run, "_manifest_stage", record("apply-manifest", StageResult("apply-manifest", True, "", ""))),
            patch.object(cistack_run, "_verify_stage", record("verify", StageResult("verify", True, "", ""))),
            patch.object(cistack_run, "_sample_texts_stage", record("sample-texts", StageResult("sample-texts", True, "", ""))),
        ):
            self.assertEqual(cistack_run.up(ci_stack(), host, site_path=SITE_PATH), 0)
            first = tuple(events)
            events.clear()
            self.assertEqual(cistack_run.up(ci_stack(), host, site_path=SITE_PATH), 0)
        self.assertEqual(tuple(events), first)
        self.assertEqual(
            first,
            ("preconditions", "secrets", "render", "stores", "start", "apply-manifest", "verify", "sample-texts"),
        )

    def test_compose_and_exec_argv_use_the_ci_project_directory(self) -> None:
        host = FakeHost()
        sibling = ci_stack()
        with (
            patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
            patch.object(cistack_run.apply, "wait_for_services", return_value=(True, "", "postgres")),
            patch.object(cistack_run.stores, "converge", return_value=cistack_run.stores.ConvergeReport()),
        ):
            host.files.update(empty_store_secrets())
            host.files.update(turn_reader_secrets())
            self.assertTrue(cistack_run._stores_stage(sibling, host, site_path=SITE_PATH, sleep=lambda _: None).ok)
            self.assertTrue(cistack_run._start_stage(ci_stack(), host).ok)
        for command in host.commands:
            if command[:2] == ("docker", "compose"):
                self.assertEqual(command[2], "--project-directory")
                self.assertEqual(command[3], CI_ROOT)
                self.assertEqual(command[5], f"{CI_ROOT}/compose.yaml")

        password = "fictitious-sibling-turn-password"
        host.files[str(sibling.secrets_dir / OPENSEARCH_TURN_SECRET_NAME)] = password + "\n"
        host.files[str(sibling.project_dir / "open-webui" / "manifest.yaml")] = "models: []\n"
        client = type("Frontend", (), {"ready": lambda self: True})()
        with (
            patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
            patch.object(cistack_run.apply, "wait_for_services", return_value=(True, "", "")),
        ):
            result = cistack_run._verify_stage(
                sibling, host, inputs(), client_factory=lambda **_: cast(owui.Client, client), sleep=lambda _: None
            )
        self.assertTrue(result.ok)
        self.assertIn("turn readers read 1 generation(s) in opensearch, 1 generation(s) in qdrant", result.detail)
        authinfo = [
            request for argv, request in host.inputs
            if opensearch_authinfo_result(argv, request, CI_ROOT) is not None
        ]
        self.assertEqual(len(authinfo), 1)
        self.assertIn(password, authinfo[0] or "")
        self.assertIn(
            tuple(
                host_stack.exec_argv(
                    CI_ROOT,
                    API_SERVICE_NAME,
                    "python3",
                    "-c",
                    cistack_run._HEALTH_SCRIPT,
                )
            ),
            host.commands,
        )
        self.assertNotIn("/etc/gideon/rendered", " ".join(" ".join(command) for command in host.commands))
        self.assertNotIn("/data/backup-staging", " ".join(" ".join(command) for command in host.commands))

    def test_stores_stage_starts_and_awaits_the_tier_before_ensuring_matters(self) -> None:
        sibling = ci_stack()
        space = inputs().profile.embedding_space
        assert space is not None
        name = matters.generation_name(space.id)
        for refused in (False, True):
            with self.subTest(refused=refused):
                host = FakeHost()
                if refused:
                    host.matters_stores.unconfirmed_fields.add("kb_id")
                events: list[str] = []

                def sleep(_: float) -> None:
                    self.fail("stores unexpectedly slept")

                def wait(
                    *args: object, host: FakeHost = host, events: list[str] = events, **kwargs: object,
                ) -> tuple[bool, str, str]:
                    events.append("ready")
                    self.assertEqual(host.commands, [
                        tuple(host_stack.compose_argv(CI_ROOT, "up", "-d", *cistack_run.STORE_SERVICES)),
                    ])
                    return True, "", "postgres"

                def converge(
                    *args: object, events: list[str] = events, **kwargs: object,
                ) -> cistack_run.stores.ConvergeReport:
                    events.append("record convergence")
                    return cistack_run.stores.ConvergeReport()

                with (
                    patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
                    patch.object(cistack_run.apply, "wait_for_services", side_effect=wait) as awaited,
                    patch.object(cistack_run.stores, "converge", side_effect=converge) as migrated,
                ):
                    host.files.update(empty_store_secrets())
                    result = cistack_run._stores_stage(sibling, host, site_path=SITE_PATH, sleep=sleep)
                awaited.assert_called_once_with(
                    host, sibling.project_dir, cistack_run.STORE_SERVICES, sleep,
                    exact=False, require_healthy=True, wait_seconds=cistack_run.apply.STORE_TIER_WAIT_SECONDS,
                )
                migrated.assert_called_once_with(host, sibling.project_dir, root=sibling.checkout)
                self.assertEqual(events, ["ready", "record convergence"])
                self.assertEqual(result.ok, not refused)
                if refused:
                    self.assertIn("qdrant payload index kb_id could not be confirmed", result.detail)
                    self.assertIn("sudo python3 -m tools.cistack up", result.fix)
                    self.assertNotIn(report.command("apply"), result.fix)
                    self.assertEqual(host.matters_rows[name].state, "building")
                    self.assertNotIn("record make live", host.matters_stores.events)
                else:
                    self.assertIn(f"matters {name}: created and live", result.detail)
                    self.assertEqual(host.matters_rows[name].state, "live")

    def test_turn_reader_refusal_names_the_sibling_rebuild_commands(self) -> None:
        host = FakeHost()
        host.turn_reader_authorized = False
        sibling = ci_stack()
        password = "fictitious-sibling-turn-password"
        host.files[str(sibling.secrets_dir / OPENSEARCH_TURN_SECRET_NAME)] = password + "\n"
        render_inputs = inputs()
        host.files[str(sibling.project_dir / "compose.yaml")] = yaml.safe_dump(ci_compose_document(render_inputs))

        def unexpected_frontend() -> owui.Client:
            self.fail("frontend readiness ran after the reader refusal")

        with patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir):
            result = cistack_run._verify_stage(
                sibling, host, render_inputs, client_factory=unexpected_frontend, sleep=lambda _: None,
            )

        self.assertEqual((result.name, result.ok), ("verify", False))
        self.assertEqual(result.detail, "the lexical store's turn reader cannot sign in")
        self.assertEqual(
            result.fix,
            "Run sudo python3 -m tools.cistack down --wipe, then sudo python3 -m tools.cistack up. "
            f"Run {cistack_run.command('index build caselaw --sample')}, then "
            f"{cistack_run.command('index promote <generation>')} with the generation the build names.",
        )
        self.assertNotIn(password, repr(result))

    def test_generation_reader_refusal_names_the_sibling_rebuild_commands(self) -> None:
        sibling = ci_stack()
        host = FakeHost()
        render_inputs = inputs()
        host.files[str(sibling.project_dir / "compose.yaml")] = yaml.safe_dump(ci_compose_document(render_inputs))
        with (
            patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
            patch.object(cistack_run.stores, "converge", return_value=cistack_run.stores.ConvergeReport()),
        ):
            host.files.update(empty_store_secrets())
            host.files.update(turn_reader_secrets())
            self.assertTrue(cistack_run._stores_stage(sibling, host, site_path=SITE_PATH, sleep=lambda _: None).ok)
            [name] = host.matters_rows
            host.matters_stores.reader_refused.add(name)

            def unexpected_frontend() -> owui.Client:
                self.fail("frontend readiness ran after the reader refusal")

            result = cistack_run._verify_stage(
                sibling, host, render_inputs, client_factory=unexpected_frontend, sleep=lambda _: None,
            )
        self.assertFalse(result.ok)
        self.assertIn(f"turn reader cannot read {name}", result.detail)
        self.assertEqual(
            result.fix,
            "Run sudo python3 -m tools.cistack down --wipe, then sudo python3 -m tools.cistack up. "
            f"Run {cistack_run.command('index build caselaw --sample')}, then "
            f"{cistack_run.command('index promote <generation>')} with the generation the build names.",
        )


class VerifyListing(unittest.TestCase):
    """The sibling proves General is listed before its smoke runs."""

    def setUp(self) -> None:
        self.sibling = ci_stack()
        self.host = FakeHost()
        self.inputs = inputs()
        self.manifest_path = str(self.sibling.project_dir / "open-webui" / "manifest.yaml")
        manifest = ci_manifest(self.inputs)
        self.host.files[self.manifest_path] = manifest
        self.host.files[str(self.sibling.project_dir / "compose.yaml")] = yaml.safe_dump(
            ci_compose_document(self.inputs),
        )
        self.host.files[str(self.sibling.secrets_dir / OPENSEARCH_TURN_SECRET_NAME)] = "fictitious-sibling-turn-password\n"
        self.key_path = str(self.sibling.secrets_dir / "gideon_eval_api_key")
        key = "sk-fictitious-sibling-eval"
        self.host.files[self.key_path] = key + "\n"
        self.frontend = Frontend()
        self.frontend.users["u-eval"] = {"id": "u-eval", "email": EVAL_IDENTITY.email, "role": "user"}
        self.frontend.keys["u-eval"] = key
        self.frontend.models = yaml.safe_load(manifest)["models"]
        self.legal_only = [model for model in self.frontend.models if model["id"] == LEGAL_PIPE_ID]
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def verify(self) -> StageResult:
        with patch.object(cistack_run.secrets, "SECRETS_DIR", self.sibling.secrets_dir):
            return cistack_run._verify_stage(
                self.sibling,
                self.host,
                self.inputs,
                client_factory=factory_for(self.frontend),
                sleep=self.sleep,
                clock=lambda: self.now,
            )

    def test_verify_reports_general_after_the_api_health_probe(self) -> None:
        full = self.frontend.live_models()
        self.frontend.models = self.legal_only
        absent = self.frontend.live_models()
        health = tuple(host_stack.exec_argv(
            self.sibling.project_dir, API_SERVICE_NAME, "python3", "-c", cistack_run._HEALTH_SCRIPT,
        ))
        corpus = tuple(host_stack.exec_argv(
            self.sibling.project_dir, WORKER_SERVICE_NAME, "python", "-m", "gideon.worker.corpuscheck",
        ))

        def listing() -> owui.Response:
            self.assertIn(health, self.host.commands)
            return full if self.sleeps else absent

        with patch.object(self.frontend, "live_models", side_effect=listing):
            result = self.verify()

        self.assertEqual(result, StageResult(
            "verify", True,
            "CI services are running and healthy; frontend and gideon-api are ready, "
            f"{GENERAL_MODEL_ID} appeared in the Open WebUI live model listing on reading 2; "
            "production corpus reader verified; turn readers read 0 generation(s) in opensearch, 0 generation(s) in qdrant",
            "",
        ))
        generation_read = next(i for i, (_, request) in enumerate(self.host.inputs) if request and "FROM public.index_generations" in request)
        self.assertLess(self.host.inputs.index((corpus, None)), generation_read)
        self.assertEqual(self.frontend.calls, [("GET", "/ready"), ("GET", "/api/models"), ("GET", "/api/models")])
        self.assertEqual(self.sleeps, [2.0])

    def test_corpus_exit_codes_restate_the_worker_module(self) -> None:
        self.assertEqual(
            (cistack_run._CORPUS_SIGN_IN_REFUSED, cistack_run._CORPUS_HOST_UNREACHABLE, cistack_run._CORPUS_TABLE_REFUSED),
            (corpuscheck.SIGN_IN_REFUSED, corpuscheck.HOST_UNREACHABLE, corpuscheck.TABLE_REFUSED),
        )

    def test_corpus_refusals_stop_verify_with_their_production_fixes(self) -> None:
        argv = tuple(host_stack.exec_argv(
            self.sibling.project_dir, WORKER_SERVICE_NAME, "python", "-m", "gideon.worker.corpuscheck",
        ))
        with command_form(False):
            for code, detail, fix_parts in (
                (corpuscheck.SIGN_IN_REFUSED, "production corpus sign-in refused", (
                    SIBLING_READER_ROLE, report.command("upgrade <tag>"),
                    f"{report.command('apply')} from {INSTALL_HOME}",
                    report.command(f"secrets rotate {SIBLING_READER_SECRET_NAME}"),
                    "hand procedure", "password and file back together",
                    "sudo python3 -m tools.cistack down and sudo python3 -m tools.cistack up",
                )),
                (corpuscheck.HOST_UNREACHABLE, "production corpus host unreachable", (
                    host_stack.logs_fix(self.sibling.project_dir, RECORD_RELAY_SERVICE_NAME),
                    "sudo python3 -m tools.cistack up again",
                )),
                (corpuscheck.TABLE_REFUSED, "production corpus table read refused", (
                    f"{report.command('upgrade <tag>')} on production", "release carrying the sibling reader's grants",
                    f"{report.command('apply')} from {INSTALL_HOME}", "sudo python3 -m tools.cistack up again",
                )),
                (corpuscheck.CHECK_FAILED, f"worker corpus check exited {corpuscheck.CHECK_FAILED}", (
                    host_stack.logs_fix(self.sibling.project_dir, WORKER_SERVICE_NAME),
                )),
                (127, "worker corpus check exited 127", (
                    host_stack.logs_fix(self.sibling.project_dir, WORKER_SERVICE_NAME),
                )),
            ):
                with self.subTest(code=code):
                    self.host.commands.clear()
                    self.host.inputs.clear()
                    self.host.corpus_check_result = completed(
                        argv, returncode=code, stdout="fictitious private output", stderr="fictitious private reply",
                    )
                    result = self.verify()
                    self.assertEqual((result.name, result.ok, result.detail), ("verify", False, detail))
                    for part in fix_parts:
                        self.assertIn(part, result.fix)
                    self.assertNotIn("fictitious private", repr(result))
                    self.assertEqual(self.host.inputs[-1], (argv, None))
                    self.assertEqual(self.frontend.calls, [])
                    self.assertEqual(self.sleeps, [])

    def test_corpus_check_exec_refusal_keeps_the_diagnostic_out_of_verify(self) -> None:
        self.host.corpus_check_result = OSError("fictitious private exec diagnostic")
        result = self.verify()
        self.assertEqual((result.name, result.ok, result.detail), ("verify", False, "worker corpus check could not run (OSError)"))
        self.assertIn(host_stack.logs_fix(self.sibling.project_dir, WORKER_SERVICE_NAME), result.fix)
        self.assertNotIn("fictitious private", repr(result))
        self.assertEqual(self.frontend.calls, [])

    def test_verify_names_the_listing_for_an_undeclared_service(self) -> None:
        detail = "unexpected service(s): fictitious-stray"
        with patch.object(cistack_run.apply, "wait_for_services", return_value=(False, detail, "fictitious-stray")):
            result = self.verify()

        listing = shlex.join(host_stack.compose_argv(self.sibling.project_dir, "ps", "--all"))
        self.assertEqual(result, StageResult(
            "verify", False, detail,
            f"Run sudo {listing} to find the fictitious-stray container this render does not declare.",
        ))
        self.assertEqual(self.frontend.calls, [])

    def test_verify_refuses_when_general_never_appears(self) -> None:
        self.frontend.models = self.legal_only

        result = self.verify()

        self.assertEqual((result.name, result.ok), ("verify", False))
        self.assertEqual(
            result.detail,
            f"Open WebUI live model listing /api/models did not show {GENERAL_MODEL_ID} after 30 readings.",
        )
        self.assertEqual(result.fix, host_stack.logs_fix(self.sibling.project_dir, "open-webui"))
        self.assertEqual(self.frontend.calls, [("GET", "/ready")] + [("GET", "/api/models")] * 30)
        self.assertEqual(sum(self.sleeps), 60.0)

    def test_unreadable_manifest_names_its_path_and_the_up_fix(self) -> None:
        self.host.read_errors[self.manifest_path] = PermissionError("fixture read refused")

        result = self.verify()

        self.assertEqual((result.name, result.ok), ("verify", False))
        self.assertEqual(result.detail, f"CI Open WebUI manifest is unreadable: {self.manifest_path}.")
        self.assertEqual(result.fix, "Run sudo python3 -m tools.cistack up, then retry.")
        self.assertEqual(self.frontend.calls, [("GET", "/ready")])
        self.assertEqual(self.sleeps, [])

    def test_malformed_manifest_models_take_the_up_fix(self) -> None:
        self.host.files[self.manifest_path] = "models: fictitious\n"

        result = self.verify()

        self.assertEqual((result.name, result.ok), ("verify", False))
        self.assertEqual(result.detail, "manifest: Open WebUI manifest models are invalid.")
        self.assertEqual(result.fix, "Run sudo python3 -m tools.cistack up, then retry.")
        self.assertEqual(self.frontend.calls, [("GET", "/ready")])

    def test_missing_eval_key_names_its_path_and_the_up_fix(self) -> None:
        del self.host.files[self.key_path]

        result = self.verify()

        self.assertEqual((result.name, result.ok), ("verify", False))
        self.assertEqual(result.detail, f"Secret file is missing: {self.key_path}.")
        self.assertEqual(result.fix, "Run sudo python3 -m tools.cistack up, then retry.")
        self.assertEqual(self.frontend.calls, [("GET", "/ready")])
        self.assertEqual(self.sleeps, [])


class SampleTexts(unittest.TestCase):
    def setUp(self) -> None:
        # Each case answers the generations read itself, its failures included,
        # which the shared matters record fake does not model.
        shared = patch(f"{__name__}.matters_record_result", return_value=None)
        shared.start()
        self.addCleanup(shared.stop)
        self.host = FakeHost()
        base = row_for()
        at = base.lexical_built_at
        assert at is not None
        self.live = replace(
            base, gen_id=sample_name(base.gen_id), state="live", dense_built_at=at,
            built_at=at, promoted_at=at,
        )
        self.host.generation_reply = (0, json.dumps(asdict(self.live)))
        self.texts = ("Fictitious shared opinion text.", "Fictitious second opinion text.")
        self.digests = tuple(hashlib.sha256(text.encode()).hexdigest() for text in self.texts)
        self.paths = tuple(cas.object_path(digest, CI_CASELAW_CAS_ROOT) for digest in self.digests)
        self.manifest = "\n".join(json.dumps({
            "source_id": f"fictitious-opinions:opinion:{number}", "doc_id": f"{number:064x}",
            "canonical_text_sha256": digest,
        }) for number, digest in enumerate((*self.digests, self.digests[0]), 1))
        self.host.manifest_replies[self.live.gen_id] = (0, self.manifest)

    def stage(self) -> StageResult:
        return cistack_run._sample_texts_stage(ci_stack(), self.host)

    def assert_manifest_read(self) -> None:
        self.assertEqual(self.host.commands, [tuple(worker.psql_argv(CI_ROOT))] * 2)
        generation_sql, manifest_sql = (sql for _, sql in self.host.inputs)
        assert generation_sql is not None and manifest_sql is not None
        self.assertIn("FROM public.index_generations", generation_sql)
        self.assertIn("FROM public.generation_documents", manifest_sql)
        self.assertIn(worker.bind("v_name", self.live.gen_id), manifest_sql)

    def test_no_live_sample_needs_no_manifest_or_stat(self) -> None:
        for rows in ((), (replace(self.live, state="built", promoted_at=None),
                          replace(self.live, gen_id=row_for().gen_id))):
            with self.subTest(rows=rows):
                self.host.generation_reply = (0, "\n".join(json.dumps(asdict(row)) for row in rows))
                self.host.commands.clear()
                with patch.object(self.host, "stat", side_effect=AssertionError("unexpected stat")):
                    result = self.stage()
                self.assertEqual(result, StageResult("sample-texts", True, "no live sample", ""))
                self.assertEqual(self.host.commands, [tuple(worker.psql_argv(CI_ROOT))])

    def test_whole_sample_stats_each_distinct_text_in_the_sibling_alone(self) -> None:
        for path, text in zip(self.paths, self.texts, strict=True):
            self.host.files[str(path)] = text
        before = self.host.files.copy()
        with (
            patch.object(self.host, "stat", wraps=self.host.stat) as check,
            patch.object(self.host, "read_text", side_effect=AssertionError("unexpected read")),
        ):
            result = self.stage()
        self.assertEqual(result, StageResult("sample-texts", True, f"{self.live.gen_id}: 2 texts present", ""))
        self.assertEqual([entry.args[0] for entry in check.call_args_list], sorted(self.paths))
        self.assert_manifest_read()
        self.assertEqual(self.host.files, before)
        self.assertEqual((self.host.writes, self.host.mkdirs), ([], []))

    def test_one_absent_text_refuses_with_the_refill_and_up(self) -> None:
        self.host.files[str(self.paths[0])] = self.texts[0]
        # A production object with the same name cannot satisfy the sibling's check.
        self.host.files[str(cas.object_path(self.digests[1], cas.ROOT))] = self.texts[1]
        before = self.host.files.copy()
        with (
            patch.object(self.host, "stat", wraps=self.host.stat) as check,
            patch.object(self.host, "read_text", side_effect=AssertionError("unexpected read")),
        ):
            result = self.stage()
        refill = report.command(f"index build caselaw --sample --lockfile {self.live.corpus_lockfile}")
        self.assertEqual(result, StageResult(
            "sample-texts", False, f"{self.live.gen_id}: 1 of 2 texts absent",
            f"Run {refill}, then run sudo python3 -m tools.cistack up.",
        ))
        self.assertEqual([entry.args[0] for entry in check.call_args_list], sorted(self.paths))
        self.assert_manifest_read()
        self.assertEqual(self.host.files, before)
        self.assertEqual((self.host.writes, self.host.mkdirs), ([], []))

    def test_all_live_sample_manifests_are_checked(self) -> None:
        for path, text in zip(self.paths, self.texts, strict=True):
            self.host.files[str(path)] = text
        label = "corpus-2099-02-03"
        assert self.live.corpus_lockfile is not None
        second = replace(self.live, gen_id=self.live.gen_id.replace(self.live.corpus_lockfile, label),
                         corpus_lockfile=label, lockfiles=(label,))
        self.host.generation_reply = (0, "\n".join(json.dumps(asdict(row)) for row in (self.live, second)))
        self.host.manifest_replies[second.gen_id] = (0, self.manifest)
        result = self.stage()
        self.assertEqual(result, StageResult(
            "sample-texts", True, f"{self.live.gen_id}: 2 texts present, {second.gen_id}: 2 texts present", "",
        ))
        self.assertEqual(self.host.commands, [tuple(worker.psql_argv(CI_ROOT))] * 3)
        for row, (_, sql) in zip((self.live, second), self.host.inputs[1:], strict=True):
            assert sql is not None
            self.assertIn(worker.bind("v_name", row.gen_id), sql)

    def test_unreadable_text_stat_refuses_without_echoing_the_path_or_diagnostic(self) -> None:
        self.host.files[str(self.paths[0])] = self.texts[0]
        self.host.stats[str(self.paths[1])] = PermissionError("FICTITIOUS PRIVATE DIAGNOSTIC")
        result = self.stage()
        self.assertEqual(result, StageResult(
            "sample-texts", False, f"{self.live.gen_id}: case-law text stat failed (PermissionError)",
            "Repair the sibling's case-law store. Run sudo python3 -m tools.cistack up, then retry.",
        ))
        self.assert_manifest_read()

    def test_unreadable_generation_record_refuses_before_the_manifest(self) -> None:
        valid = self.host.generation_reply[1]
        for code, stdout, detail in (
            (3, valid, "generation record read failed (exit 3)"),
            (127, valid, "generation record command is unavailable (exit 127)"),
            (0, "FICTITIOUS PRIVATE DIAGNOSTIC", "generation record row is invalid"),
        ):
            with self.subTest(code=code):
                self.host.generation_reply = (code, stdout)
                self.host.commands.clear()
                with patch.object(self.host, "stat", side_effect=AssertionError("unexpected stat")):
                    result = self.stage()
                self.assertEqual((result.name, result.ok, result.detail), ("sample-texts", False, detail))
                self.assertIn("sudo python3 -m tools.cistack up", result.fix)
                self.assertNotIn(report.command("index build caselaw --sample"), result.fix)
                if code == 127:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                else:
                    self.assertIn(host_stack.logs_fix(CI_ROOT, "postgres"), result.fix)
                self.assertEqual(self.host.commands, [tuple(worker.psql_argv(CI_ROOT))])

    def test_unreadable_manifest_refuses_before_any_stat(self) -> None:
        for code, stdout, detail in (
            (3, self.manifest, "generation manifest read failed (exit 3)"),
            (0, "FICTITIOUS PRIVATE DIAGNOSTIC", "generation manifest row is invalid"),
        ):
            with self.subTest(code=code):
                self.host.manifest_replies[self.live.gen_id] = (code, stdout)
                self.host.commands.clear()
                self.host.inputs.clear()
                with patch.object(self.host, "stat", side_effect=AssertionError("unexpected stat")):
                    result = self.stage()
                self.assertEqual(result, StageResult(
                    "sample-texts", False, detail,
                    f"Run {host_stack.logs_fix(CI_ROOT, 'postgres')}, then run sudo python3 -m tools.cistack up again.",
                ))
                self.assert_manifest_read()

    def test_up_and_smoke_return_the_texts_refusal_after_verify(self) -> None:
        self.host.files[str(self.paths[0])] = self.texts[0]
        success = StageResult("fixture-stage", True, "ready", "")
        verify = StageResult("verify", True, "ready", "")
        with (
            patch.object(cistack_run, "_secrets_stage", return_value=(success, cast(RenderInputs, object()))),
            patch.object(cistack_run, "_render_stage", return_value=success),
            patch.object(cistack_run, "_stores_stage", return_value=success),
            patch.object(cistack_run, "_start_stage", return_value=success),
            patch.object(cistack_run, "_manifest_stage", return_value=success),
            patch.object(cistack_run, "_verify_stage", return_value=verify),
            patch.object(cistack_run.evaluation_command, "run_eval") as evaluate,
        ):
            for run in (cistack_run.up, cistack_run.smoke):
                with self.subTest(command=run.__name__):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        code = run(ci_stack(), self.host, site_path=SITE_PATH)
                    self.assertEqual(code, 1, output.getvalue())
                    rows = output.getvalue().splitlines()
                    self.assertEqual(rows[-2], "verify: ok — ready")
                    self.assertIn(f"sample-texts: refuse — {self.live.gen_id}: 1 of 2 texts absent", rows[-1])
                    self.assertEqual(self.host.locks, {})
            evaluate.assert_not_called()


class DownAndSecrets(unittest.TestCase):
    def test_down_keeps_data_without_wipe_and_wipes_only_named_paths(self) -> None:
        host = FakeHost()
        store_paths = (
            CI_CAS_ROOT,
            CI_CASELAW_CAS_ROOT,
            CI_QDRANT_DATA_ROOT,
            CI_OPENSEARCH_DATA_ROOT,
            CI_OPENSEARCH_RENDERED_DIR,
            CI_SPOOL_ROOT,
        )
        self.assertTrue(set(store_paths) <= set(CI_WIPE_PATHS))
        host.directories.update(store_paths)
        text = "Fictitious case-law object."
        object_path = str(cas.object_path(hashlib.sha256(text.encode()).hexdigest(), CI_CASELAW_CAS_ROOT))
        host.files[object_path] = text
        host.directories.update(CI_SPOOL_DIRECTORIES)
        settings_path = f"{CI_OPENSEARCH_RENDERED_DIR}/opensearch.yml"
        host.files[settings_path] = "fixture settings\n"
        compose_path = f"{CI_ROOT}/compose.yaml"
        host.files[compose_path] = "name: gideon-ci\n"
        generated = f"{CI_SECRETS_DIR}/postgres_superuser_password"
        admin_key = f"{CI_SECRETS_DIR}/gideon_admin_api_key"
        eval_key = f"{CI_SECRETS_DIR}/gideon_eval_api_key"
        for path in (generated, admin_key, eval_key):
            host.files[path] = "value\n"
        instruction_path = f"{CI_ROOT}/{API_INSTRUCTION_PATH}"
        host.files[instruction_path] = "fixture instruction\n"
        court_path = f"{CI_ROOT}/{API_COURTS_PATH}"
        host.files[court_path] = "fixture court file\n"
        host.directories.add(f"{CI_ROOT}/{API_SERVICE_NAME}")

        self.assertEqual(cistack_run.down(ci_stack(), host), 0)
        self.assertIn(generated, host.files)
        self.assertIn(court_path, host.files)
        self.assertTrue(set(store_paths) <= host.directories)
        self.assertEqual(host.files[object_path], text)
        self.assertTrue(set(CI_SPOOL_DIRECTORIES) <= host.directories)
        self.assertTrue(any(command[:2] == ("docker", "compose") for command in host.commands))
        host.commands.clear()
        self.assertEqual(cistack_run.down(ci_stack(), host, wipe=True), 0)
        self.assertIn(generated, host.files)
        self.assertNotIn(admin_key, host.files)
        self.assertNotIn(eval_key, host.files)
        self.assertNotIn(instruction_path, host.files)
        self.assertNotIn(court_path, host.files)
        self.assertNotIn(f"{CI_ROOT}/{API_SERVICE_NAME}", host.directories)
        self.assertFalse(set(store_paths) & host.directories)
        self.assertNotIn(object_path, host.files)
        self.assertFalse(set(CI_SPOOL_DIRECTORIES) & host.directories)
        self.assertNotIn(settings_path, host.files)
        wipe_commands = [command for command in host.commands if command[0] == "rm"]
        self.assertEqual(wipe_commands, [("rm", "-rf", path) for path in CI_WIPE_PATHS])

    def test_down_holds_the_engine_lock_from_inspection_through_the_wipe(self) -> None:
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        for wipe in (False, True):
            with self.subTest(wipe=wipe):
                host = FakeHost()
                host.files[f"{CI_ROOT}/compose.yaml"] = "name: gideon-ci\n"
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.down(ci_stack(), host, wipe=wipe)

                self.assertEqual(code, 0)
                self.assertIn(
                    "preconditions: ok — CI project is present; engine lock taken",
                    output.getvalue(),
                )
                held = host.engine_lock_reads
                self.assertEqual(held[0], ("exists", True))
                self.assertIn(("docker", True), held)
                self.assertEqual(("rm", True) in held, wipe)
                self.assertTrue(all(locked for _, locked in held))
                self.assertEqual(host.lock_events, [("take", lock_path), ("release", lock_path)])
                self.assertNotIn(lock_path, host.locks)

    def test_down_refuses_a_held_engine_lock_before_any_argv(self) -> None:
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        for wipe in (False, True):
            with self.subTest(wipe=wipe):
                host = FakeHost()
                compose_path = f"{CI_ROOT}/compose.yaml"
                host.files[compose_path] = "name: gideon-ci\n"
                host.directories.update(CI_WIPE_PATHS)
                holder = json.dumps({
                    "command": "tools.cistack smoke",
                    "pid": os.getpid() + 1,
                    "started": "2026-01-01T00:00:00+00:00",
                })
                host.locks[lock_path] = holder
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.down(ci_stack(), host, wipe=wipe)

                self.assertEqual(code, 1)
                self.assertIn("preconditions: refuse", output.getvalue())
                self.assertIn("tools.cistack smoke", output.getvalue())
                self.assertIn(f"pid {os.getpid() + 1}", output.getvalue())
                self.assertIn(f"ps -p {os.getpid() + 1}", output.getvalue())
                self.assertEqual(host.commands, [])
                self.assertIn(compose_path, host.files)
                self.assertTrue(set(CI_WIPE_PATHS) <= host.directories)
                self.assertEqual(host.locks[lock_path], holder)

    def test_down_passes_a_nested_holder_and_leaves_its_lock(self) -> None:
        host = FakeHost()
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        holder = json.dumps({
            "command": "tools.cistack smoke",
            "pid": os.getpid(),
            "started": "2026-01-01T00:00:00+00:00",
        })
        host.locks[lock_path] = holder
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cistack_run.down(ci_stack(), host, wipe=True)

        self.assertEqual(code, 0)
        self.assertIn("engine lock held by this process", output.getvalue())
        self.assertEqual(host.locks[lock_path], holder)
        self.assertEqual(host.lock_events, [("take", lock_path)])

    def test_failed_stop_or_wipe_still_releases_the_engine_lock(self) -> None:
        lock_path = cistack_run.backuplock.ENGINE_LOCK.path
        for failing in ("docker", "rm"):
            with self.subTest(failing=failing):
                host = FakeHost()
                host.files[f"{CI_ROOT}/compose.yaml"] = "name: gideon-ci\n"
                host.failing_programs.add(failing)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.down(ci_stack(), host, wipe=True)

                self.assertEqual(code, 1)
                stage = "down" if failing == "docker" else "wipe"
                self.assertIn(f"{stage}: refuse", output.getvalue())
                self.assertEqual(host.lock_events, [("take", lock_path), ("release", lock_path)])
                self.assertNotIn(lock_path, host.locks)

    def test_non_root_down_refuses_before_the_engine_lock(self) -> None:
        host = FakeHost(euid=1000)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cistack_run.down(ci_stack(), host, wipe=True)

        self.assertEqual(code, 1)
        self.assertIn("root is required", output.getvalue())
        self.assertEqual(host.lock_events, [])
        self.assertEqual(host.commands, [])

    def test_sibling_mints_lexical_store_secrets_and_skips_unused_keys(self) -> None:
        self.assertEqual(
            set(CI_SKIPPED_SECRETS),
            {
                ENGINE_SECRET_NAME, EMBED_SECRET_NAME, RERANK_SECRET_NAME,
                "grafana_admin_password", SEARXNG_SECRET_NAME,
            },
        )

    def test_written_sibling_secret_set_mounts_production_model_keys_by_path(self) -> None:
        host = FakeHost()
        result = cistack_run._render_stage(ci_stack(), host, inputs())

        self.assertTrue(result.ok, result.detail)
        document = yaml.safe_load(host.files[f"{CI_ROOT}/compose.yaml"])
        mounted = {name for service in document["services"].values() for name in service.get("secrets", ())}
        self.assertEqual(set(document["secrets"]), mounted)
        for name in (ENGINE_SECRET_NAME, EMBED_SECRET_NAME, RERANK_SECRET_NAME):
            with self.subTest(secret=name):
                self.assertEqual(document["secrets"][name], {"file": f"/etc/gideon/secrets/{name}"})
        for name in (EXTRACTION_SECRET_NAME, UPLOAD_SECRET_NAME):
            self.assertEqual(document["secrets"][name], {"file": f"{CI_SECRETS_DIR}/{name}"})

    def test_selector_precedes_every_render_secret_read(self) -> None:
        events: list[str] = []

        def select(path: Path) -> None:
            events.append(f"select:{path}")

        def ensure(_host: FakeHost, *, skip: Collection[str] = ()) -> EnsureResult:
            events.append(f"ensure:{','.join(skip)}")
            return EnsureResult()

        for render_inputs in (inputs(), trial_inputs()):
            with self.subTest(profile=render_inputs.profile.name):
                host = FakeHost()
                names = [ENGINE_SECRET_NAME, EMBED_SECRET_NAME, SIBLING_READER_SECRET_NAME]
                if RERANK_RELAY_SERVICE_NAME in {row.service_name for row in ci_relays(render_inputs)}:
                    names.append(RERANK_SECRET_NAME)
                else:
                    del host.files[str(PRODUCTION_SECRETS_DIR / RERANK_SECRET_NAME)]
                events.clear()
                with (
                    patch.object(cistack_run.secrets, "select_directory", select),
                    patch.object(cistack_run.secrets, "ensure_generated", ensure),
                    patch.object(cistack_run, "load_render_inputs", return_value=(render_inputs, "", "", "", "", ())),
                    patch.object(host, "stat", wraps=host.stat) as stat_file,
                    patch.object(host, "read_text", wraps=host.read_text) as read_text,
                ):
                    result, loaded_inputs = cistack_run._secrets_stage(ci_stack(), host, site_path=SITE_PATH)
                self.assertTrue(result.ok, result.detail)
                self.assertIs(loaded_inputs, render_inputs)
                self.assertEqual(
                    events, [f"select:{CI_SECRETS_DIR}", f"ensure:{','.join(CI_SKIPPED_SECRETS)}"]
                )
                self.assertCountEqual(
                    [call.args[0] for call in stat_file.call_args_list],
                    [PRODUCTION_SECRETS_DIR / name for name in names],
                )
                read_text.assert_not_called()

    def test_bootstrap_uses_the_in_memory_frontend_factory(self) -> None:
        host = FakeHost()
        host.files[f"{CI_ROOT}/open-webui/manifest.yaml"] = "groups: []\nmodels: []\nfunctions: []\n"
        frontend = object()
        calls: list[object] = []

        def factory(**kwargs: object) -> owui.Client:
            calls.append(kwargs)
            return cast(owui.Client, frontend)

        def bootstrap(
            _io: object,
            received_factory: object,
            manifest: object,
            *,
            rendered_dir: Path,
        ) -> owui.BootstrapReport:
            calls.extend((received_factory, manifest, rendered_dir))
            return owui.BootstrapReport()

        with (
            patch.object(cistack_run.owui, "wait_ready", return_value=owui.ReadyResult(True)),
            patch.object(cistack_run.owui, "bootstrap", bootstrap),
        ):
            result = cistack_run._manifest_stage(
                ci_stack(), host, client_factory=factory, sleep=lambda _: None
            )
        self.assertTrue(result.ok)
        self.assertEqual(calls[0], {})
        self.assertIs(calls[1], factory)
        self.assertEqual(calls[3], Path(CI_ROOT))

    def test_up_wipe_up_mints_both_database_issued_keys_again(self) -> None:
        host = FakeHost()
        manifest_path = f"{CI_ROOT}/open-webui/manifest.yaml"
        compose_path = f"{CI_ROOT}/compose.yaml"
        fake_inputs = inputs()
        key_names = ("gideon_admin_api_key", "gideon_eval_api_key")
        minted_values: list[tuple[str, str]] = []
        first_values: tuple[str, str] = ("", "")
        second_values: tuple[str, str] = ("", "")

        def render_stage(
            _stack: cistack_run.CiStack, _host: FakeHost, _inputs: RenderInputs
        ) -> StageResult:
            host.files[compose_path] = "name: gideon-ci\n"
            host.files[manifest_path] = "groups: []\nmodels: []\nfunctions: []\n"
            return StageResult("render", True, "", "")

        def bootstrap(
            _io: FakeHost,
            _factory: object,
            _manifest: object,
            *,
            rendered_dir: Path,
        ) -> owui.BootstrapReport:
            self.assertEqual(rendered_dir, Path(CI_ROOT))
            values: list[str] = []
            for name in key_names:
                value = f"{name}-{len(minted_values)}"
                self.assertIsNone(cistack_run.secrets.write_secret(host, name, value))
                values.append(value)
            minted_values.append((values[0], values[1]))
            return owui.BootstrapReport(minted=key_names)

        success = StageResult("stage", True, "", "")
        original_directory = cistack_run.secrets.current_directory()
        try:
            with (
                patch.object(
                    cistack_run,
                    "load_render_inputs",
                    return_value=(fake_inputs, "", "", "", "", ()),
                ),
                patch.object(cistack_run, "_preconditions", return_value=success),
                patch.object(cistack_run, "_render_stage", render_stage),
                patch.object(cistack_run, "_stores_stage", return_value=success),
                patch.object(cistack_run, "_start_stage", return_value=success),
                patch.object(cistack_run, "_verify_stage", return_value=success),
                patch.object(
                    cistack_run.owui,
                    "wait_ready",
                    return_value=owui.ReadyResult(True),
                ),
                patch.object(cistack_run.owui, "bootstrap", bootstrap),
            ):
                def client_factory(**_: object) -> owui.Client:
                    return cast(owui.Client, object())

                self.assertEqual(
                    cistack_run.up(
                        ci_stack(),
                        host,
                        site_path=SITE_PATH,
                        client_factory=client_factory,
                    ),
                    0,
                )
                first_values = tuple(
                    host.files[f"{CI_SECRETS_DIR}/{name}"].strip()
                    for name in key_names
                )  # type: ignore[assignment]
                self.assertEqual(cistack_run.down(ci_stack(), host, wipe=True), 0)
                self.assertEqual(
                    [host.files.get(f"{CI_SECRETS_DIR}/{name}") for name in key_names],
                    [None, None],
                )
                self.assertEqual(
                    cistack_run.up(
                        ci_stack(),
                        host,
                        site_path=SITE_PATH,
                        client_factory=client_factory,
                    ),
                    0,
                )
                second_values = tuple(
                    host.files[f"{CI_SECRETS_DIR}/{name}"].strip()
                    for name in key_names
                )  # type: ignore[assignment]
        finally:
            cistack_run.secrets.select_directory(original_directory)
        self.assertEqual(len(minted_values), 2)
        self.assertNotEqual(first_values, second_values)


class Status(unittest.TestCase):
    def test_relay_row_names_each_relay_on_its_production_network(self) -> None:
        """Status reads the rendered relay names and reports their attachments."""
        always_relays = (
            (RELAY_SERVICE_NAME, INTEGRATION_NETWORK_NAME),
            (RECORD_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME),
            (EMBED_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME),
        )
        all_relays = (*always_relays, (RERANK_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME))
        for render_inputs, relays in ((inputs(), all_relays), (trial_inputs(), always_relays)):
            document = yaml.safe_dump(ci_compose_document(render_inputs), sort_keys=False)
            for identity in ("absent", "name", "labels"):
                with self.subTest(profile=render_inputs.profile.name, identity=identity):
                    host = FakeHost()
                    host.files[f"{CI_ROOT}/compose.yaml"] = document
                    if identity != "absent":
                        for service, network in all_relays:
                            container = {
                                "Name": container_name(service, project=cistack_run.CI_PROJECT),
                            } if identity == "name" else {
                                "Name": f"fixture-{service}",
                                "Labels": {
                                    "com.docker.compose.project": cistack_run.CI_PROJECT,
                                    "com.docker.compose.service": service,
                                },
                            }
                            host.network_containers.setdefault(network_name(network), {})[service] = container
                    output = io.StringIO()

                    with contextlib.redirect_stdout(output):
                        code = cistack_run.status(ci_stack(), host)

                    self.assertEqual(code, 0)
                    state = "absent from" if identity == "absent" else "attached to"
                    relay_row, = (line for line in output.getvalue().splitlines() if line.startswith("relay: ok — "))
                    details = "; ".join(f"{service} is {state} the {network} network" for service, network in relays)
                    if identity == "absent":
                        self.assertEqual(relay_row, f"relay: ok — {details}")
                    else:
                        self.assertTrue(relay_row.startswith(f"relay: ok — {details}; the relays keep"), relay_row)
                        self.assertIn("integration and internal networks in use", relay_row)
                        self.assertIn("tools.cistack down before a restore or upgrade --rollback", relay_row)
                    self.assertEqual(
                        [command for command in host.commands if command[:3] == ("docker", "network", "inspect")],
                        [("docker", "network", "inspect", network_name(network)) for _, network in relays],
                    )

    def test_a_down_sibling_declares_no_relay_and_inspects_no_network(self) -> None:
        host = FakeHost()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cistack_run.status(ci_stack(), host)
        self.assertEqual(code, 0)
        lines = output.getvalue().splitlines()
        self.assertIn("services: ok — CI stack is down", lines)
        self.assertEqual(lines[-1], "relay: ok — no relay is declared")
        self.assertEqual(host.commands, [])

    def test_unreadable_compose_refuses_before_compose_is_asked(self) -> None:
        sibling = ci_stack()
        path = str(sibling.project_dir / "compose.yaml")
        cases = (
            (None, "rendered Compose file is invalid."),
            (PermissionError("fictitious unreadable Compose"),
             "rendered Compose file is unavailable: fictitious unreadable Compose."),
        )
        for error, detail in cases:
            with self.subTest(detail=detail):
                host = FakeHost()
                host.files[path] = "services: [\n"
                if error is not None:
                    host.read_errors[path] = error
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cistack_run.status(sibling, host)
                self.assertEqual(code, 1)
                self.assertEqual(
                    output.getvalue().splitlines()[-1],
                    f"services: refuse — {detail} Fix: Run sudo python3 -m tools.cistack up, then retry.",
                )
                self.assertEqual(host.commands, [])


class Cli(unittest.TestCase):
    def test_default_client_is_plain_loopback_http(self) -> None:
        host = FakeHost()
        captured: dict[str, object] = {}

        def fake_up(
            ci: cistack_run.CiStack,
            _host: object,
            *,
            site_path: PathLike,
            client_factory: object,
        ) -> int:
            captured.update({"stack": ci, "site": site_path, "factory": client_factory})
            return 0

        with patch.object(cli.run, "up", fake_up):
            self.assertEqual(cli.main(["up"], host=host, checkout=ROOT, site_path=SITE_PATH), 0)
        stack_value = cast(cistack_run.CiStack, captured["stack"])
        self.assertEqual(stack_value.base_url, f"http://127.0.0.1:{CI_PORT}")
        self.assertEqual(captured["site"], SITE_PATH)

    def test_relative_checkout_is_made_absolute(self) -> None:
        captured: dict[str, object] = {}

        def fake_up(
            ci: cistack_run.CiStack,
            _host: object,
            *,
            site_path: PathLike,
            client_factory: object,
        ) -> int:
            captured["stack"] = ci
            return 0

        with patch.object(cli.run, "up", fake_up):
            self.assertEqual(
                cli.main(["up", "--checkout", "."], host=FakeHost(), site_path=SITE_PATH), 0
            )
        checkout = cast(cistack_run.CiStack, captured["stack"]).checkout
        self.assertTrue(checkout.is_absolute())
        self.assertEqual(checkout, Path.cwd().resolve())


class Imports(unittest.TestCase):
    def test_tool_imports_the_standard_library_yaml_gideon_and_tools_alone(self) -> None:
        allowed = set(sys.stdlib_module_names) | {"yaml", "gideon", "tools"}
        for path in sorted((Path(__file__).resolve().parents[1] / "tools" / "cistack").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    with self.subTest(path=path.name, module=name):
                        self.assertIn(name.split(".", 1)[0], allowed)
