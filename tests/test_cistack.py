"""Contracts for the CI sibling stack tool."""

import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
import runpy
import shlex
import signal
import stat
import subprocess
import sys
import textwrap
import unittest
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Any, cast
from unittest.mock import Mock, patch
from uuid import UUID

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
from test_servedpins import (
    EXAMPLE_PROFILE,
    EXAMPLE_RENDERED_FILES,
    LOCK_NAME,
    MODELS_LOCK_TEXT,
    lock_with_altered_generator,
)

from gideon.cli import build_parser
from gideon.evaluation import baselines, cross_judge, datafile, keeping, treeconfig
from gideon.evaluation import sample as evaluation_sample
from gideon.host import cas, nogpu, owui, report, siblingtree, worker
from gideon.host import stack as host_stack
from gideon.host.index import matters, promote
from gideon.host.index.record import GenerationRow
from gideon.host.index.sample import sample_name
from gideon.host.render import ARTIFACTS, RenderInputs
from gideon.host.render.api import (
    API_COURTS_PATH,
    API_INSTRUCTION_PATH,
    API_MOUNT_TARGET,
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
    CI_PROJECT,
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
    ci_service_names,
)
from gideon.host.render.command import RENDERED_DIRECTORY_MODE
from gideon.host.render.compose import container_name, network_name
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.engine import (
    EMBED_SECRET_NAME,
    ENGINE_SECRET_NAME,
    GENERATOR,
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
    parse_service_names,
    parse_spool_paths,
)
from gideon.host.render.pgbackrest import REPOSITORY_PASSPHRASE_NAME
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.relay import RELAY_CONTAINER_PATH, RELAY_SOURCE
from gideon.host.render.searxng import SEARXNG_SECRET_NAME
from gideon.host.render.worker import DIR_MODE, WORKER_SERVICE_NAME
from gideon.host.report import StageResult
from gideon.host.secrets import PRODUCTION_SECRETS_DIR, EnsureResult
from gideon.host.siblingtree import PUSH_TREE_NAME, TREES_HOME
from gideon.host.steps.command import INSTALL_HOME
from gideon.host.sysio import BoundedOutputHost, Command, PathLike, RealHost
from gideon.turn.research import INSTRUCTION, RESEARCH_CONFIG
from gideon.worker import corpuscheck
from tools.cistack import cli, program
from tools.cistack import run as cistack_run


def setUpModule() -> None:
    # A held engine lock is polled for its bounded wait; these tests spend it at once.
    patcher = patch.object(cistack_run, "_lock_sleep")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


ROOT = Path(__file__).resolve().parents[1]
SITE_PATH = Path("/etc/gideon/site.yaml")
PRODUCTION_RENDERED = Path("/etc/gideon/rendered")
INSTALLED_LOCK = os.fspath(INSTALL_HOME / LOCK_NAME)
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
        self.lstats: dict[str, os.stat_result | OSError] = {}
        self.read_errors: dict[str, OSError | UnicodeError] = {}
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
        # Production serves the installed release's own pins unless a test says otherwise.
        self.files.update(
            {os.fspath(PRODUCTION_RENDERED / Path(path).name): text for path, text in EXAMPLE_RENDERED_FILES.items()}
        )
        self.files[INSTALLED_LOCK] = MODELS_LOCK_TEXT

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
        if command[:2] == ("mv", "-T"):
            _, _, source, target = command
            self.events.append(("mv", source))

            def moved(path: str) -> str:
                if path == source or path.startswith(source + "/"):
                    return target + path[len(source):]
                return path

            self.files = {moved(path): value for path, value in self.files.items()}
            self.directories = {moved(path) for path in self.directories}
            # The path records follow the moved directories; events keep the calls' order and paths.
            self.mkdirs = [(moved(path), mode) for path, mode in self.mkdirs]
            self.chowns = [(moved(path), uid, gid) for path, uid, gid in self.chowns]
            self.chmods = [(moved(path), mode) for path, mode in self.chmods]
            return completed(command)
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
        for candidate in (*self.files, *self.directories, *self.lstats):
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

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.lstats:
            value = self.lstats[key]
            if isinstance(value, OSError):
                raise value
            return value
        return self.stat(path)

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


class RealRenderHost(RealHost):
    """Render files and directories locally with a fictitious service group and owners."""

    def __init__(self, project_dir: Path) -> None:
        super().__init__()
        self.project_dir = project_dir
        self.chowns: list[tuple[str, int, int]] = []

    def run(self, argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if tuple(argv) == ("getent", "group", "gideon"):
            return completed(argv, stdout="gideon:x:1001:\n")
        assert tuple(argv[:2]) == ("mv", "-T") and len(argv) == 4
        assert all(Path(path).parent == self.project_dir for path in argv[2:])
        return super().run(argv, **kwargs)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chowns.append((os.fspath(path), uid, gid))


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
        rendered_directories = sorted((
            f"{CI_ROOT}/open-webui", f"{CI_ROOT}/{API_SERVICE_NAME}",
            CI_OPENSEARCH_RENDERED_DIR, f"{CI_OPENSEARCH_RENDERED_DIR}/security",
        ))
        rendered_modes = [(path, RENDERED_DIRECTORY_MODE) for path in rendered_directories]
        self.assertEqual([entry for entry in host.chmods if entry[0] in rendered_directories], rendered_modes)
        service_gid = cistack_run.secrets.service_group_gid(host)
        assert service_gid is not None
        self.assertIn((CI_QDRANT_DATA_ROOT, 0, service_gid), host.chowns)
        self.assertIn((CI_OPENSEARCH_DATA_ROOT, OPENSEARCH_UID, OPENSEARCH_GID), host.chowns)
        roots = (
            (CI_QDRANT_DATA_ROOT, 0o750, 0, service_gid),
            (CI_OPENSEARCH_DATA_ROOT, 0o700, OPENSEARCH_UID, OPENSEARCH_GID),
            (CI_WORK_ROOT, DIR_MODE, 0, service_gid),
            (CI_CAS_ROOT, cas.DIRECTORY_MODE, 0, service_gid),
            (CI_CASELAW_CAS_ROOT, cas.DIRECTORY_MODE, 0, service_gid),
        )
        for root, mode, uid, gid in roots:
            temporary = root + cistack_run._MAKING_SUFFIX
            self.assertIn(root, host.directories)
            self.assertNotIn(temporary, host.directories)
            self.assertEqual([entry for entry in host.mkdirs if entry[0] == root], [(root, mode)])
            self.assertEqual([entry for entry in host.chowns if entry[0] == root], [(root, uid, gid)])
            self.assertEqual([entry for entry in host.chmods if entry[0] == root], [(root, mode)])
            self.assertEqual(
                [event for event in host.events if event[1] == temporary],
                [(verb, temporary) for verb in ("mkdir", "chown", "chmod", "mv")],
            )
            self.assertIn(("mv", "-T", temporary, root), host.commands)
        host.writes.clear()
        host.events.clear()
        self.assertTrue(cistack_run._render_stage(ci_stack(), host, render_inputs).ok)
        self.assertEqual(len(host.writes), 5 + len(opensearch_artifacts))
        self.assertEqual([entry for entry in host.chmods if entry[0] in rendered_directories], rendered_modes * 2)
        for root, mode, uid, gid in roots:
            temporary = root + cistack_run._MAKING_SUFFIX
            self.assertEqual([entry for entry in host.mkdirs if entry[0] == root], [(root, mode)])
            self.assertEqual([entry for entry in host.chowns if entry[0] == root], [(root, uid, gid)])
            self.assertEqual([entry for entry in host.chmods if entry[0] == root], [(root, mode)])
            self.assertFalse(any(path == temporary for _, path in host.events))
            self.assertEqual(host.commands.count(("mv", "-T", temporary, root)), 1)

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

    def test_real_render_sets_directory_modes_under_restrictive_umask(self) -> None:
        expected_modes = {
            f"{CI_ROOT}/open-webui": RENDERED_DIRECTORY_MODE,
            f"{CI_ROOT}/{API_SERVICE_NAME}": RENDERED_DIRECTORY_MODE,
            CI_OPENSEARCH_RENDERED_DIR: RENDERED_DIRECTORY_MODE,
            f"{CI_OPENSEARCH_RENDERED_DIR}/security": RENDERED_DIRECTORY_MODE,
            CI_QDRANT_DATA_ROOT: 0o750,
            CI_OPENSEARCH_DATA_ROOT: 0o700,
            CI_WORK_ROOT: DIR_MODE,
            CI_CAS_ROOT: cas.DIRECTORY_MODE,
            CI_CASELAW_CAS_ROOT: cas.DIRECTORY_MODE,
            CI_SPOOL_ROOT: PARSE_SPOOL_ROOT_MODE,
            **dict.fromkeys(CI_SPOOL_DIRECTORIES, PARSE_PRIVATE_DIR_MODE),
        }
        with TemporaryDirectory() as directory:
            project = Path(directory)
            sibling = replace(ci_stack(), project_dir=project, secrets_dir=project / "secrets")
            host = RealRenderHost(project)
            render_inputs = inputs()
            previous_umask = os.umask(0o077)
            try:
                result = cistack_run._render_stage(sibling, host, render_inputs)
                self.assertTrue(result.ok, result.detail)
                for path, mode in expected_modes.items():
                    rendered = project / Path(path).relative_to(CI_ROOT)
                    with self.subTest(path=path):
                        self.assertTrue(rendered.is_dir())
                        self.assertEqual(stat.S_IMODE(rendered.stat().st_mode), mode)
                narrowed = project / Path(CI_OPENSEARCH_RENDERED_DIR).name / "security"
                narrowed.chmod(0o700)
                result = cistack_run._render_stage(sibling, host, render_inputs)
                self.assertTrue(result.ok, result.detail)
                self.assertEqual(stat.S_IMODE(narrowed.stat().st_mode), RENDERED_DIRECTORY_MODE)
            finally:
                os.umask(previous_umask)

    def test_render_finishes_new_root_after_interrupted_creation(self) -> None:
        root = CI_QDRANT_DATA_ROOT
        temporary = root + cistack_run._MAKING_SUFFIX
        for failure in ("chmod", "chown", "mv"):
            with self.subTest(failure=failure):
                host = FakeHost()
                render_inputs = inputs()
                if failure == "mv":
                    host.failing_programs.add("mv")
                    result = cistack_run._render_stage(ci_stack(), host, render_inputs)
                    host.failing_programs.clear()
                    self.assertIn(f"mv -T {temporary} {root}", result.detail)
                    self.assertIn("fixture failure", result.detail)
                else:
                    operation = getattr(host, failure)

                    def interrupted(path: PathLike, *args: int, operation: Callable[..., None] = operation) -> None:
                        if os.fspath(path) == temporary:
                            raise OSError("fictitious interruption")
                        operation(path, *args)

                    with patch.object(host, failure, interrupted):
                        result = cistack_run._render_stage(ci_stack(), host, render_inputs)
                    self.assertIn("fictitious interruption", result.detail)

                self.assertFalse(result.ok)
                self.assertEqual(result.name, "render")
                self.assertIn("CI render files could not be written", result.detail)
                self.assertEqual(result.fix, cistack_run._RENDER_FIX)
                self.assertFalse(host.exists(root))
                self.assertIn(temporary, host.directories)
                self.assertEqual(host.listdir(temporary), [])
                host.mkdirs.clear()
                host.chowns.clear()
                host.chmods.clear()
                host.events.clear()

                result = cistack_run._render_stage(ci_stack(), host, render_inputs)

                self.assertTrue(result.ok, result.detail)
                self.assertIn(root, host.directories)
                self.assertFalse(host.exists(temporary))
                self.assertEqual(
                    [event for event in host.events if event[1] == temporary],
                    [(verb, temporary) for verb in ("mkdir", "chown", "chmod", "mv")],
                )
                service_gid = cistack_run.secrets.service_group_gid(host)
                assert service_gid is not None
                self.assertIn((root, 0, service_gid), host.chowns)
                self.assertIn((root, 0o750), host.chmods)
                self.assertIn(("mv", "-T", temporary, root), host.commands)

    def test_render_finishes_an_empty_temporary_for_an_absent_root(self) -> None:
        host = FakeHost()
        root = CI_WORK_ROOT
        temporary = root + cistack_run._MAKING_SUFFIX
        host.directories.add(temporary)

        result = cistack_run._render_stage(ci_stack(), host, inputs())

        self.assertTrue(result.ok, result.detail)
        self.assertIn(root, host.directories)
        self.assertFalse(host.exists(temporary))
        service_gid = cistack_run.secrets.service_group_gid(host)
        assert service_gid is not None
        self.assertIn((root, 0, service_gid), host.chowns)
        self.assertIn((root, DIR_MODE), host.chmods)
        self.assertIn(("mv", "-T", temporary, root), host.commands)

    def test_render_refuses_unsafe_temporaries_before_any_write(self) -> None:
        temporary = CI_CASELAW_CAS_ROOT + cistack_run._MAKING_SUFFIX
        for kind in ("link", "file", "nonempty directory"):
            with self.subTest(kind=kind):
                host = FakeHost()
                if kind == "link":
                    host.lstats[temporary] = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
                elif kind == "file":
                    host.files[temporary] = "fictitious contents"
                else:
                    host.directories.add(temporary)
                    host.files[f"{temporary}/entry"] = "fictitious contents"

                result = cistack_run._render_stage(ci_stack(), host, inputs())

                self.assertEqual(result, StageResult(
                    "render", False, f"CI data root temporary is not an empty directory: {temporary}",
                    f"Inspect and remove {temporary} as root, then run {cistack_run._UP_COMMAND} again.",
                ))
                self.assertEqual(host.events, [])
                self.assertEqual(host.commands, [])
                self.assertEqual((host.mkdirs, host.chowns, host.chmods, host.writes), ([], [], [], []))
                self.assertFalse(host.exists(CI_CASELAW_CAS_ROOT))

    def test_real_render_refuses_temporary_symlink_without_touching_its_target(self) -> None:
        with TemporaryDirectory() as directory:
            project = Path(directory) / "ci"
            project.mkdir()
            target = Path(directory) / "target"
            target.mkdir()
            target.chmod(0o711)
            temporary = project / (Path(CI_CASELAW_CAS_ROOT).name + cistack_run._MAKING_SUFFIX)
            temporary.symlink_to(target, target_is_directory=True)
            sibling = replace(ci_stack(), project_dir=project, secrets_dir=project / "secrets")
            host = RealRenderHost(project)

            result = cistack_run._render_stage(sibling, host, inputs())

            self.assertEqual(result, StageResult(
                "render", False, f"CI data root temporary is not an empty directory: {temporary}",
                f"Inspect and remove {temporary} as root, then run {cistack_run._UP_COMMAND} again.",
            ))
            self.assertTrue(temporary.is_symlink())
            self.assertEqual(list(project.iterdir()), [temporary])
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o711)
            self.assertEqual(host.chowns, [])

    def test_render_refuses_temporary_beside_existing_root_as_foreign(self) -> None:
        host = FakeHost()
        root = CI_CASELAW_CAS_ROOT
        temporary = root + cistack_run._MAKING_SUFFIX
        host.directories.update((root, temporary))

        result = cistack_run._render_stage(ci_stack(), host, inputs())

        self.assertEqual(result, StageResult(
            "render", False, f"foreign file(s) under CI data root: {temporary}", cistack_run._FOREIGN_FIX,
        ))
        self.assertEqual(host.events, [])
        self.assertEqual(host.commands, [])
        self.assertIn(root, host.directories)
        self.assertIn(temporary, host.directories)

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

    def test_push_smoke_skips_a_worktree_mount_before_the_job_query(self) -> None:
        """A cycle's sibling proof holds the sibling between its stages, the engine lock free (run 51096959096)."""
        push = replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64))
        mounted = TREES_HOME / "the-siblings-harnesses-run-as-the-sessions-account" / ("b" * 64)
        for quoted in (False, True):
            with self.subTest(quoted=quoted):
                host = FakeHost()
                source = f"{mounted}/gideon:{API_MOUNT_TARGET}:ro"
                host.files[f"{CI_ROOT}/compose.yaml"] = (
                    f'services:\n  gideon-api:\n    volumes:\n    - {json.dumps(source) if quoted else source}\n'
                )
                host.job_returncode = 2
                before_files = host.files.copy()
                output = io.StringIO()

                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(
                        push, host, site_path=SITE_PATH, sleep=lambda _: None,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated over a held sibling"),
                    )

                self.assertEqual(code, 0)
                self.assertEqual(output.getvalue().splitlines(), [
                    "preconditions: ok — engine lock taken",
                    "skipped: ok — the sibling mounts the tree copy of "
                    "the-siblings-harnesses-run-as-the-sessions-account, a cycle's sibling proof; "
                    "the sibling untouched, nothing evaluated, nothing recorded",
                ])
                self.assertEqual(host.job_read_locks, [])
                self.assertEqual(host.commands, [])
                self.assertEqual(host.files, before_files)
                self.assertEqual(host.writes, [])
                self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_push_smoke_on_an_idle_sibling_still_refuses_a_failed_job_query(self) -> None:
        """Only a worktree's tree copy reads as held; the push's own, a tag's, or a checkout's mount is idle."""
        push = replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64))
        worktree = replace(ci_stack(), checkout=TREES_HOME / "a-cycle" / ("c" * 64))
        held = f"{TREES_HOME}/another-cycle/{'b' * 64}/gideon:{API_MOUNT_TARGET}:ro"
        for label, stack, source in (
            ("push copy", push, f"{TREES_HOME}/{PUSH_TREE_NAME}/{'d' * 64}/gideon:{API_MOUNT_TARGET}:ro"),
            ("tag export", push, f"/var/lib/gideon-dev/tags/v1.2.3/{'e' * 40}/gideon:{API_MOUNT_TARGET}:ro"),
            ("release tree", push, f"/opt/gideon/gideon:{API_MOUNT_TARGET}:ro"),
            ("primary", push, f"/home/dev/src/GIDEON/gideon:{API_MOUNT_TARGET}:ro"),
            ("no document", push, None),
            ("a worktree's own smoke", worktree, held),
        ):
            with self.subTest(label):
                host = FakeHost()
                if source is not None:
                    host.files[f"{CI_ROOT}/compose.yaml"] = (
                        f"services:\n  gideon-api:\n    volumes:\n    - {source}\n"
                    )
                else:
                    # The job query runs only over a rendered document, so its failure needs one.
                    host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
                host.job_returncode = 2
                output = io.StringIO()

                with contextlib.redirect_stdout(output):
                    code = cistack_run.smoke(stack, host, site_path=SITE_PATH, sleep=lambda _: None)

                self.assertEqual(code, 1)
                detail, _, _ = output.getvalue().strip().partition(" Fix: ")
                self.assertEqual(detail, "preconditions: refuse — index job query failed (exit 2)")
                self.assertEqual(host.job_read_locks, [True])
                self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_push_smoke_refuses_an_unreadable_sibling_document(self) -> None:
        push = replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64))
        host = FakeHost()
        host.files[f"{CI_ROOT}/compose.yaml"] = "services: {}\n"
        host.read_errors[f"{CI_ROOT}/compose.yaml"] = PermissionError("fixture denial")
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            code = cistack_run.smoke(
                push, host, site_path=SITE_PATH, sleep=lambda _: None,
                run_eval=lambda *args, **kwargs: self.fail("evaluated over an unread sibling"),
            )

        self.assertEqual(code, 1)
        self.assertEqual(
            output.getvalue().strip(),
            "preconditions: refuse — the sibling's rendered document could not be read: fixture denial "
            "Fix: Restore read access to the sibling's rendered compose.yaml, then retry.",
        )
        self.assertEqual(host.job_read_locks, [])
        self.assertEqual(host.commands, [])
        self.assertNotIn(cistack_run.backuplock.ENGINE_LOCK.path, host.locks)

    def test_served_candidate_skips_last_with_the_sibling_untouched(self) -> None:
        """The sibling's relays reach production's generator, so a push never smokes a candidate served there."""
        host = FakeHost()
        host.files[INSTALLED_LOCK] = lock_with_altered_generator(MODELS_LOCK_TEXT, EXAMPLE_PROFILE)
        before_files = host.files.copy()
        before_directories = host.directories.copy()
        output = io.StringIO()

        with (
            patch.object(cistack_run, "_up_stages") as up_stages,
            contextlib.redirect_stdout(output),
        ):
            code = cistack_run.smoke(
                replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64)), host, site_path=SITE_PATH,
                run_eval=lambda *args, **kwargs: self.fail("evaluated a served candidate"),
            )

        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "preconditions: ok — engine lock taken",
            f"skipped: ok — the box serves a candidate model, {GENERATOR.service_name} "
            "pinned apart from the installed release; "
            "the sibling untouched, nothing evaluated, nothing recorded",
        ])
        up_stages.assert_not_called()
        self.assertEqual(host.commands, [
            ("docker", "network", "inspect", network_name(key))
            for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME)
        ])
        self.assertEqual(host.files, before_files)
        self.assertEqual(host.directories, before_directories)
        self.assertEqual(host.writes, [])
        engine_path = cistack_run.backuplock.ENGINE_LOCK.path
        self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
        self.assertEqual(host.locks, {})

    def test_every_earlier_skip_wins_over_a_served_candidate(self) -> None:
        engine_path = cistack_run.backuplock.ENGINE_LOCK.path
        network = network_name(INTEGRATION_NETWORK_NAME)
        push = replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64))
        mounted = f"{TREES_HOME}/a-cycle/{'b' * 64}/gideon:{API_MOUNT_TARGET}:ro"
        for condition, reason in (
            ("engine", "engine busy"),
            ("backup", "the backup lock is held"),
            ("mount", "the sibling mounts the tree copy of a-cycle"),
            ("job", "a sample build is running"),
            ("network", "the production stack is down"),
        ):
            with self.subTest(condition):
                host = FakeHost()
                host.files[INSTALLED_LOCK] = lock_with_altered_generator(MODELS_LOCK_TEXT, EXAMPLE_PROFILE)
                host.files[f"{CI_ROOT}/compose.yaml"] = (
                    f"services:\n  gideon-api:\n    volumes:\n    - {mounted}\n"
                    if condition == "mount" else "services: {}\n"
                )
                if condition == "engine":
                    host.locks[engine_path] = cistack_run.backuplock.Record(
                        "fixture evaluation", os.getpid() + 1, datetime(2026, 1, 1, tzinfo=UTC),
                    ).to_json()
                if condition == "backup":
                    host.hold_backup_lock("unreadable fixture record")
                if condition == "job":
                    host.job_id = 12345
                if condition == "network":
                    host.network_results[network] = completed(
                        ["docker", "network", "inspect", network], returncode=1,
                        stderr=f"network {network} not found\n",
                    )
                output = io.StringIO()
                with (
                    patch.object(cistack_run.servedpins, "differing_pins", wraps=cistack_run.servedpins.differing_pins)
                    as read_pins,
                    contextlib.redirect_stdout(output),
                ):
                    code = cistack_run.smoke(
                        push, host, site_path=SITE_PATH,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated despite a skip"),
                    )
                self.assertEqual(code, 0)
                rows = output.getvalue().splitlines()
                self.assertEqual(len(rows), 2)
                self.assertTrue(rows[1].startswith(f"skipped: ok — {reason}"), rows[1])
                read_pins.assert_not_called()

    def test_unreadable_served_pins_refuse_with_the_readers_fix(self) -> None:
        compose = os.fspath(PRODUCTION_RENDERED / "compose.yaml")
        for source in ("rendered compose", "installed lock"):
            with self.subTest(source):
                host = FakeHost()
                if source == "rendered compose":
                    host.read_errors[compose] = PermissionError("fixture denial")
                    expected = (
                        "preconditions: refuse — rendered Compose file is unavailable "
                        f"Fix: Run {report.command('apply')} to regenerate {compose}, then retry."
                    )
                else:
                    del host.files[INSTALLED_LOCK]
                    expected = (
                        f"preconditions: refuse — the installed models lock could not be loaded from {INSTALLED_LOCK} "
                        f"Fix: Restore models.lock from the installed release checkout in {INSTALL_HOME}, then retry."
                    )
                output = io.StringIO()
                with (
                    patch.object(cistack_run, "_up_stages") as up_stages,
                    contextlib.redirect_stdout(output),
                ):
                    code = cistack_run.smoke(
                        replace(ci_stack(), checkout=TREES_HOME / PUSH_TREE_NAME / ("a" * 64)),
                        host, site_path=SITE_PATH,
                        run_eval=lambda *args, **kwargs: self.fail("evaluated over unread pins"),
                    )
                self.assertEqual(code, 1)
                self.assertEqual(output.getvalue().splitlines(), [expected])
                up_stages.assert_not_called()
                self.assertEqual(host.writes, [])
                engine_path = cistack_run.backuplock.ENGINE_LOCK.path
                self.assertEqual(host.lock_events, [("take", engine_path), ("release", engine_path)])
                self.assertEqual(host.locks, {})

    def test_a_smoke_outside_the_push_copy_evaluates_over_a_served_candidate(self) -> None:
        """A release's smoke of a model upgrade runs while the box serves the proposed pin."""
        host = FakeHost()
        host.files[INSTALLED_LOCK] = lock_with_altered_generator(MODELS_LOCK_TEXT, EXAMPLE_PROFILE)
        host.read_errors[os.fspath(PRODUCTION_RENDERED / "compose.yaml")] = PermissionError("must not read")
        evaluated: list[bool] = []

        def run_eval(*args: object, **kwargs: object) -> int:
            evaluated.append(True)
            return 0

        for checkout in (ROOT, TREES_HOME / "a-cycle" / ("c" * 64), INSTALL_HOME):
            with self.subTest(checkout=checkout):
                evaluated.clear()
                with (
                    patch.object(cistack_run, "_up_stages", return_value=0) as up_stages,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    code = cistack_run.smoke(
                        replace(ci_stack(), checkout=checkout), host, site_path=SITE_PATH, run_eval=run_eval,
                    )
                self.assertEqual(code, 0)
                up_stages.assert_called_once()
                self.assertEqual(evaluated, [True])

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

    def test_smoke_reads_the_expected_hash_from_the_mounted_tree(self) -> None:
        """The served tree, not the harness's, answers the expected hash (runs 51826118997, 51826777376)."""

        host = FakeHost()
        readers: list[object] = []

        def run_eval(args: object, **kwargs: object) -> int:
            del args
            readers.append(kwargs.get("reader"))
            return 0

        with (
            patch.object(cistack_run, "_up_stages", return_value=0),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main(
                ["smoke", "--checkout", str(ROOT / "selected-checkout")],
                host=host, checkout=ROOT, site_path=SITE_PATH, run_eval=run_eval,
            )

        self.assertEqual(code, 0)
        (reader,) = readers
        self.assertIsInstance(reader, treeconfig.SiblingReader)
        assert isinstance(reader, treeconfig.SiblingReader)
        self.assertIs(reader.host, host)
        self.assertEqual(reader.rendered_dir, Path(CI_ROOT))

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


class HarnessHost(FakeHost):
    """Record the frame's document and container reads with its normal lock seam."""

    def __init__(self) -> None:
        super().__init__()
        self.containers: dict[str, tuple[str, list[dict[str, str]]]] = {}
        self.mount_reply: dict[str, subprocess.CompletedProcess[str] | OSError] = {}

    def stat(self, path: PathLike) -> os.stat_result:
        if str(path) == cistack_run.backuplock.BACKUP_LOCK.path:
            self.events.append(("backup-lock", ""))
        return super().stat(path)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if str(path) == f"{CI_ROOT}/compose.yaml":
            self.events.append(("document", ""))
        return super().read_text(path, encoding=encoding)

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def run(self, argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().run(argv, **kwargs)
        command = tuple(argv)
        if command[:3] == ("docker", "network", "inspect"):
            self.events.append(("network", command[3]))
        elif command[:2] == ("docker", "ps"):
            self.events.append(("containers", ""))
            result = completed(command, stdout="\n".join(self.containers))
        elif command[:3] == ("docker", "container", "inspect"):
            self.events.append(("mounts", ""))
            rows = []
            for container in command[5:]:
                service, mounts = self.containers[container]
                rows.append(json.dumps(service) + "\t" + json.dumps(mounts))
            result = completed(command, stdout="\n".join(rows))
        else:
            return result
        override = self.mount_reply.get(self.events[-1][0])
        if isinstance(override, OSError):
            raise override
        return override if override is not None else result

    def mount(self, checkout: Path, *, document: bool = True, running: bool = True) -> None:
        source = str(checkout / "gideon")
        if document:
            self.files[f"{CI_ROOT}/compose.yaml"] = yaml.safe_dump({"services": {
                API_SERVICE_NAME: {"volumes": [f"{source}:{API_MOUNT_TARGET}:ro"]},
                WORKER_SERVICE_NAME: {"volumes": [{"type": "bind", "source": source, "target": API_MOUNT_TARGET}]},
                "postgres": {"volumes": ["/example/data:/example/target:ro"]},
            }})
        if running:
            self.containers = {
                f"{index:064x}": (service, [
                    {"Type": "bind", "Source": source, "Destination": API_MOUNT_TARGET},
                ] if service != "postgres" else [
                    {"Type": "bind", "Source": "/example/data", "Destination": "/example/target"},
                ])
                for index, service in enumerate((API_SERVICE_NAME, WORKER_SERVICE_NAME, "postgres"), 1)
            }


class ProgramHost(HarnessHost):
    """Serve the sibling's mounts and a container's bounded program reply."""

    def __init__(self, checkout: Path) -> None:
        super().__init__()
        self.mount(checkout)
        self.bounded_calls: list[tuple[tuple[str, ...], bytes, int, float]] = []
        self.program_code = 0
        self.program_output = b"fictitious program output\n"
        self.program_started = True
        self.program_error: subprocess.SubprocessError | None = None
        self.cleanup_calls: list[tuple[tuple[str, ...], float | None]] = []
        self.cleanup_reply = completed([], stdout="0|0\n")
        self.cleanup_error: subprocess.SubprocessError | None = None
        self.before_program: Callable[[], None] | None = None
        self.after_inspection: Callable[[int], None] | None = None

    def mount(self, checkout: Path, *, document: bool = True, running: bool = True) -> None:
        source = str(checkout / "gideon")
        source_services = {API_SERVICE_NAME, WORKER_SERVICE_NAME, *parse_service_names()}
        if document:
            self.files[f"{CI_ROOT}/compose.yaml"] = yaml.safe_dump({"services": {
                name: {"volumes": [f"{source}:{API_MOUNT_TARGET}:ro"] if name in source_services else []}
                for name in ci_service_names()
            }})
        if running:
            self.containers = {
                f"{index:064x}": (name, [
                    {"Type": "bind", "Source": source, "Destination": API_MOUNT_TARGET},
                ] if name in source_services else [])
                for index, name in enumerate(ci_service_names(), 1)
            }

    def run(self, argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().run(argv, **kwargs)
        command = tuple(argv)
        if command[:4] == ("docker", "exec", "--user", "postgres"):
            self.cleanup_calls.append((command, kwargs.get("timeout")))
            self.events.append(("cleanup", ""))
            if self.cleanup_error is not None:
                raise self.cleanup_error
            if command[4] not in self.containers:
                return completed(argv, returncode=1)
            return self.cleanup_reply
        if command[:3] == ("docker", "container", "inspect") and self.after_inspection is not None:
            self.after_inspection(self.events.count(("mounts", "")))
        return result

    def run_bounded(
        self, argv: Command, *, input: bytes, limit: int, timeout: float,
    ) -> subprocess.CompletedProcess[bytes]:
        command = tuple(argv)
        self.commands.append(command)
        self.events.append(("program", ""))
        self.bounded_calls.append((command, input, limit, timeout))
        if self.before_program is not None:
            self.before_program()
        if self.program_error is not None:
            raise self.program_error
        if command[3:5] == ("--user", "postgres"):
            target = command[5]
            words = shlex.split(command[-1])
            start = words[words.index("-c", words.index("psql")) + 1].removeprefix("\\echo ")
        else:
            target = command[3]
            start = command[-1]
        if target not in self.containers:
            return subprocess.CompletedProcess(list(argv), 1, b"", b"")
        reply = start.encode("ascii") + b"\n" + self.program_output if self.program_started else self.program_output
        if len(reply) > limit:
            raise ValueError("child reply exceeds its byte bound")
        return subprocess.CompletedProcess(list(argv), self.program_code, reply, b"")

    def container(self, service: str) -> str:
        [container] = [container for container, (name, _) in self.containers.items() if name == service]
        return container


class ProgramCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = TREES_HOME / "example-cycle" / ("a" * 64)
        self.other = TREES_HOME / "another-cycle" / ("b" * 64)
        self.source = b"print('fictitious program output')\n"

    def call(
        self, host: ProgramHost, service: str = API_SERVICE_NAME, *, source: bytes | None = None,
        trailing: bool = True,
    ) -> tuple[int, str]:
        output = io.StringIO()
        with (
            io.TextIOWrapper(io.BytesIO(self.source if source is None else source)) as stdin,
            patch.object(sys, "stdin", stdin),
            contextlib.redirect_stdout(output),
        ):
            status = cli.main(
                ["program", "--checkout", str(self.checkout), service, *(["-"] if trailing else [])],
                host=host,
            )
        self.assertEqual(host.lock_events, [])
        self.assertEqual(host.writes, [])
        return status, output.getvalue()

    def assert_no_program(self, host: ProgramHost) -> None:
        self.assertEqual(host.bounded_calls, [])
        self.assertFalse(any(command[:2] == ("docker", "exec") for command in host.commands))

    def test_each_python_service_runs_by_checked_id_between_mount_reads(self) -> None:
        services = set(ci_service_names()) - {
            QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME,
            RELAY_SERVICE_NAME, RECORD_RELAY_SERVICE_NAME, EMBED_RELAY_SERVICE_NAME, RERANK_RELAY_SERVICE_NAME,
        }
        self.assertEqual(set(program.SERVICES), services)
        self.assertEqual(program.SERVICES["postgres"], "postgres")
        python_services = services - {"postgres"}
        self.assertEqual({name for name, kind in program.SERVICES.items() if kind == "python"}, python_services)
        listing = (
            "docker", "ps", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={CI_PROJECT}",
        )
        for service in sorted(python_services):
            with self.subTest(service=service):
                host = ProgramHost(self.checkout)
                container = host.container(service)
                status, output = self.call(host, service, trailing=service != API_SERVICE_NAME)
                self.assertEqual(status, 0, output)
                [(argv, source, limit, timeout)] = host.bounded_calls
                start = argv[-1]
                self.assertRegex(start, r"^[0-9a-f]+$")
                self.assertEqual(argv, ("docker", "exec", "-i", container, "python", "-I", "-c",
                                        program.PYTHON_SUPERVISOR, start))
                self.assertEqual(source, self.source)
                self.assertEqual(limit, program.MAX_OUTPUT_BYTES + len(start.encode("ascii") + b"\n"))
                self.assertEqual(timeout, program.TIMEOUT_SECONDS + program.DEADLINE_GRACE_SECONDS)
                self.assertEqual(host.commands.count(listing), 3)
                self.assertEqual([event for event, _ in host.events], [
                    "document", "containers", "mounts", "containers", "mounts", "program",
                    "document", "containers", "mounts",
                ])
                first, reply, row, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertEqual(reply, host.program_output.decode().rstrip("\n"))
                self.assertEqual(row, f"program: ok — {service}: status 0; {len(host.program_output)} bytes")
                self.assertEqual(last, first)
                self.assertEqual(host.cleanup_calls, [])

    def assert_postgres_calls(self, host: ProgramHost, source: bytes) -> None:
        container = host.container("postgres")
        [(argv, sent, limit, timeout)] = host.bounded_calls
        self.assertEqual(argv[:-1], ("docker", "exec", "-i", "--user", "postgres", container, "sh", "-c"))
        launch = argv[-1]
        words = shlex.split(launch)
        client_name = words[0].removeprefix("PGAPPNAME=")
        start = words[words.index("-c", words.index("psql")) + 1].removeprefix("\\echo ")
        self.assertRegex(client_name, r"^[0-9a-f]+$")
        self.assertRegex(start, r"^[0-9a-f]+$")
        self.assertNotEqual(client_name, start)
        self.assertEqual(launch, (
            f"PGAPPNAME='{client_name}' PGOPTIONS='-c statement_timeout={program.TIMEOUT_SECONDS}s' "
            f"exec timeout {program.TIMEOUT_SECONDS}s psql -X -w -v ON_ERROR_STOP=1 -U postgres -d gideon "
            f"-c '\\echo {start}' -f - 2>&1"
        ))
        self.assertEqual(sent, source)
        self.assertEqual(limit, program.MAX_OUTPUT_BYTES + len(start.encode("ascii") + b"\n"))
        self.assertEqual(timeout, program.TIMEOUT_SECONDS + program.DEADLINE_GRACE_SECONDS)
        [(cleanup, cleanup_timeout)] = host.cleanup_calls
        self.assertEqual(cleanup, (
            "docker", "exec", "--user", "postgres", container, "timeout", f"{program.DEADLINE_GRACE_SECONDS}s",
            "psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "gideon", "-tA", "-c",
            "WITH sessions AS MATERIALIZED (SELECT pid FROM pg_catalog.pg_stat_activity "
            f"WHERE application_name = '{client_name}' AND pid <> pg_catalog.pg_backend_pid()), "
            "terminations AS MATERIALIZED (SELECT "
            f"pg_catalog.pg_terminate_backend(pid, {program.DEADLINE_GRACE_SECONDS * 1000}) AS ended FROM sessions) "
            "SELECT count(*) FILTER (WHERE ended), count(*) FROM terminations;",
        ))
        self.assertEqual(cleanup_timeout, 2 * program.DEADLINE_GRACE_SECONDS)
        self.assertEqual([event for event, _ in host.events], [
            "document", "containers", "mounts", "containers", "mounts", "program", "cleanup",
            "document", "containers", "mounts",
        ])

    def test_postgres_vector_and_cleanup_after_every_program_status(self) -> None:
        source = b"SELECT 'fictitious output';\n"
        for code in (0, 3, 124):
            with self.subTest(code=code):
                host = ProgramHost(self.checkout)
                host.program_code = code
                host.cleanup_reply = completed([], stdout="2|2\n")
                status, output = self.call(host, "postgres", source=source)
                self.assertEqual(status, code, output)
                self.assert_postgres_calls(host, source)
                first, reply, row, cleanup, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertEqual(cleanup, "program-cleanup: ok — postgres: ended 2 of 2 sessions")
                self.assertEqual(reply, host.program_output.decode().rstrip("\n"))
                self.assertIn(f"program: {'ok' if code == 0 else 'refuse'} — postgres: status {code}; "
                              f"{len(host.program_output)} bytes", row)
                if code == 124:
                    self.assertIn(f"{program.TIMEOUT_SECONDS}-second bound", row)
                self.assertEqual(last, first)

    def test_postgres_cannot_connect_and_still_attempts_cleanup(self) -> None:
        host = ProgramHost(self.checkout)
        host.program_started = False
        host.program_code = 2
        host.program_output = b"fictitious connection refusal\n"
        source = b"SELECT 1;\n"
        status, output = self.call(host, "postgres", source=source)
        self.assertEqual(status, 1, output)
        self.assert_postgres_calls(host, source)
        first, row, cleanup, last = output.splitlines()
        self.assertTrue(first.startswith("mount: ok — "))
        self.assertEqual(cleanup, "program-cleanup: ok — postgres: ended 0 of 0 sessions")
        self.assertIn("program: refuse — postgres: did not start", row)
        self.assertNotIn("status", row)
        self.assertNotIn(host.program_output.decode().strip(), output)
        self.assertEqual(last, first)

    def test_postgres_cleanup_after_output_bound_and_host_deadline(self) -> None:
        source = b"SELECT 'fictitious output';\n"
        for failure in ("output", "deadline"):
            with self.subTest(failure=failure):
                host = ProgramHost(self.checkout)
                host.cleanup_reply = completed([], stdout="1|1\n")
                if failure == "output":
                    host.program_output *= program.MAX_OUTPUT_BYTES // len(host.program_output) + 1
                    detail = f"output exceeds the {program.MAX_OUTPUT_BYTES}-byte bound"
                else:
                    host.program_error = subprocess.TimeoutExpired(
                        [], program.TIMEOUT_SECONDS + program.DEADLINE_GRACE_SECONDS,
                    )
                    detail = "the host deadline passed"
                status, output = self.call(host, "postgres", source=source)
                self.assertEqual(status, 1, output)
                self.assert_postgres_calls(host, source)
                first, row, cleanup, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertEqual(cleanup, "program-cleanup: ok — postgres: ended 1 of 1 sessions")
                self.assertIn(f"program: refuse — postgres: {detail}; 0 bytes printed", row)
                if failure == "deadline":
                    self.assertIn(f"{program.TIMEOUT_SECONDS}-second bound", row)
                self.assertEqual(last, first)

    def test_no_postgres_target_starts_no_program_or_cleanup(self) -> None:
        host = ProgramHost(self.checkout)
        del host.containers[host.container("postgres")]
        status, output = self.call(host, "postgres", source=b"SELECT 1;\n")
        self.assertEqual(status, 1, output)
        self.assertIn("program: refuse — postgres: did not start", output)
        self.assertNotIn("program-cleanup:", output)
        self.assert_no_program(host)
        self.assertEqual(host.cleanup_calls, [])

    def test_postgres_cleanup_refusal_fails_a_success_and_keeps_a_failed_status(self) -> None:
        source = b"SELECT 1;\n"
        for code, reply, detail in (
            (0, completed([], returncode=1, stdout="2|2\n"), "ending program sessions exited 1"),
            (3, completed([], stdout="fictitious count"), "could not read the ended session count"),
            (124, completed([], stdout="1|2\n"), "ended 1 of 2 sessions"),
            (0, subprocess.TimeoutExpired([], program.DEADLINE_GRACE_SECONDS), "could not end program sessions"),
        ):
            with self.subTest(code=code, detail=detail):
                host = ProgramHost(self.checkout)
                host.program_code = code
                if isinstance(reply, subprocess.SubprocessError):
                    host.cleanup_error = reply
                else:
                    host.cleanup_reply = reply
                status, output = self.call(host, "postgres", source=source)
                self.assertEqual(status, code or 1, output)
                self.assert_postgres_calls(host, source)
                row = output.splitlines()[-2]
                self.assertIn(f"program-cleanup: refuse — postgres: {detail}", row)
                self.assertIn(" Fix: ", row)
                self.assertIn(f"status {code}; {len(host.program_output)} bytes", output)

    def test_postgres_last_mount_refusal_overrides_program_status_after_cleanup(self) -> None:
        for code in (0, 3, 124):
            with self.subTest(code=code):
                host = ProgramHost(self.checkout)
                host.program_code = code
                host.before_program = lambda host=host: host.mount(self.other)
                status, output = self.call(host, "postgres", source=b"SELECT 1;\n")
                self.assertEqual(status, 1, output)
                self.assertEqual(len(host.cleanup_calls), 1)
                self.assertIn("program-cleanup: ok", output)
                self.assertIn(f"status {code}; {len(host.program_output)} bytes", output)
                self.assertIn("mount: refuse — the sibling was converged during the program", output.splitlines()[-1])

    def test_invalid_word_and_input_refuse_before_any_docker_call(self) -> None:
        for service, source, detail in (
            ("fictitious-service", self.source, "unknown program service"),
            (RELAY_SERVICE_NAME, self.source, "unknown program service"),
            (QDRANT_SERVICE_NAME, self.source, "unknown program service"),
            (API_SERVICE_NAME, b"", "program is empty"),
            (API_SERVICE_NAME, b"x" * (datafile.MAX_BYTES + 1), f"{datafile.MAX_BYTES}-byte bound"),
        ):
            with self.subTest(service=service, size=len(source)):
                host = ProgramHost(self.checkout)
                status, output = self.call(host, service, source=source)
                self.assertEqual(status, 2, output)
                self.assertIn(detail, output)
                self.assertIn(" Fix: ", output)
                self.assertNotIn("mount:", output)
                self.assertEqual(host.commands, [])
                self.assert_no_program(host)

    def test_first_mount_of_another_tree_refuses_before_lookup(self) -> None:
        host = ProgramHost(self.other)
        status, output = self.call(host)
        self.assertEqual(status, 1, output)
        self.assertIn("mount: refuse — the sibling mounts another tree", output)
        self.assertIn("gideon-dev-ci-up", output)
        self.assertNotIn("program:", output)
        self.assertEqual([event for event, _ in host.events], ["document", "containers", "mounts"])
        self.assert_no_program(host)

    def test_target_mount_changes_after_first_read(self) -> None:
        host = ProgramHost(self.checkout)
        container = host.container(API_SERVICE_NAME)
        name, mounts = host.containers[container]
        wrong, restored = "c" * 64, "d" * 64

        def change_mount(read: int) -> None:
            if read == 1:
                del host.containers[container]
                host.containers[wrong] = (name, [{**mounts[0], "Source": str(self.other / "gideon")}])
            elif read == 2:
                del host.containers[wrong]
                host.containers[restored] = (name, mounts)

        host.after_inspection = change_mount
        status, output = self.call(host)
        self.assertEqual(status, 1, output)
        first, row, last = output.splitlines()
        self.assertTrue(first.startswith("mount: ok — "))
        self.assertIn("program: refuse", row)
        self.assertIn("did not start", row)
        self.assertIn("target does not mount the selected checkout", row)
        self.assertIn("gideon-dev-ci-up", row)
        self.assertEqual(last, first)
        self.assert_no_program(host)

    def test_replaced_or_vanished_target_fails_by_checked_id(self) -> None:
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                host = ProgramHost(self.checkout)
                service = WORKER_SERVICE_NAME
                container = host.container(service)
                replacement = "e" * 64

                def remove_target(
                    *, host=host, container=container, replacement=replacement, replaced=replaced,
                ) -> None:
                    removed = host.containers.pop(container)
                    if replaced:
                        host.containers[replacement] = removed

                host.before_program = remove_target
                status, output = self.call(host, service)
                self.assertEqual(status, 1, output)
                [(argv, _, _, _)] = host.bounded_calls
                self.assertEqual(argv[3], container)
                self.assertNotIn(replacement, argv)
                self.assertNotIn(container, host.containers)
                self.assertEqual(replacement in host.containers, replaced)
                self.assertIn(f"program: refuse — {service}: did not start", output)
                self.assertNotIn("status 1", output)
                self.assertTrue(output.splitlines()[-1].startswith("mount: ok — "))

    def test_last_mount_refusal_overrides_any_program_status(self) -> None:
        for code in (0, 7, 124):
            for change in ("document", "container", "both"):
                with self.subTest(code=code, change=change):
                    host = ProgramHost(self.checkout)
                    host.program_code = code
                    host.before_program = lambda host=host, change=change: host.mount(
                        self.other, document=change != "container", running=change != "document",
                    )
                    status, output = self.call(host, "open-webui")
                    self.assertEqual(status, 1, output)
                    self.assertEqual(len(host.bounded_calls), 1)
                    self.assertTrue(output.splitlines()[0].startswith("mount: ok — "))
                    self.assertIn(f"status {code}; {len(host.program_output)} bytes", output)
                    self.assertIn("mount: refuse — the sibling was converged during the program", output.splitlines()[-1])
                    self.assertIn("gideon-dev-ci-up", output.splitlines()[-1])

    def test_no_container_or_two_containers_refuse(self) -> None:
        for count in (0, 2):
            with self.subTest(count=count):
                host = ProgramHost(self.checkout)
                service = WORKER_SERVICE_NAME
                container = host.container(service)
                if count == 0:
                    del host.containers[container]
                else:
                    host.containers["e" * 64] = host.containers[container]
                status, output = self.call(host, service)
                self.assertEqual(status, 1, output)
                first, row, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertIn(f"program: refuse — {service}: did not start", row)
                self.assertIn(f"found {count}", row)
                self.assertIn("gideon-dev-ci-up", row)
                self.assertEqual(last, first)
                self.assert_no_program(host)

    def test_program_status_stands_including_a_silent_exit_one(self) -> None:
        for code in (1, 7, 124):
            with self.subTest(code=code):
                host = ProgramHost(self.checkout)
                host.program_code = code
                host.program_output = b""
                status, output = self.call(host)
                self.assertEqual(status, code, output)
                first, row, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertIn(f"program: refuse — {API_SERVICE_NAME}: status {code}; 0 bytes", row)
                self.assertNotIn("did not start", row)
                self.assertIn(" Fix: ", row)
                if code == 124:
                    self.assertIn(f"{program.TIMEOUT_SECONDS}-second bound", row)
                self.assertEqual(last, first)

    def test_repeated_start_value_is_program_output(self) -> None:
        host = ProgramHost(self.checkout)
        start = "f" * 32
        host.program_output = start.encode("ascii") + b"\nfictitious output\n"
        with patch.object(program.secrets, "token_hex", return_value=start):
            status, output = self.call(host, source=f"print({start!r})\nprint('fictitious output')\n".encode())
        self.assertEqual(status, 0, output)
        first, repeated, reply, row, last = output.splitlines()
        self.assertEqual(repeated, start)
        self.assertEqual(reply, "fictitious output")
        self.assertEqual(row, f"program: ok — {API_SERVICE_NAME}: status 0; {len(host.program_output)} bytes")
        self.assertEqual(last, first)

    def test_output_bound_and_host_deadline_refuse_without_printing_output(self) -> None:
        for failure in ("output", "deadline"):
            with self.subTest(failure=failure):
                host = ProgramHost(self.checkout)
                if failure == "output":
                    host.program_output *= program.MAX_OUTPUT_BYTES // len(host.program_output) + 1
                    detail = f"output exceeds the {program.MAX_OUTPUT_BYTES}-byte bound"
                else:
                    host.program_error = subprocess.TimeoutExpired(
                        [], program.TIMEOUT_SECONDS + program.DEADLINE_GRACE_SECONDS,
                    )
                    detail = "the host deadline passed"
                status, output = self.call(host)
                self.assertEqual(status, 1, output)
                first, row, last = output.splitlines()
                self.assertTrue(first.startswith("mount: ok — "))
                self.assertIn(f"program: refuse — {API_SERVICE_NAME}: {detail}; 0 bytes printed", row)
                self.assertIn(" Fix: ", row)
                if failure == "deadline":
                    self.assertIn(f"{program.TIMEOUT_SECONDS}-second bound", row)
                self.assertEqual(last, first)
                self.assertEqual(len(host.bounded_calls), 1)


class ProgramSupervisor(unittest.TestCase):
    def run_supervisor(
        self, body: str, *, code: int, reply: bytes = b"", descendants: tuple[str, ...] = (), shorten: bool = False,
    ) -> None:
        supervisor = program.PYTHON_SUPERVISOR
        if shorten:
            bound = f"deadline = time.monotonic() + {program.TIMEOUT_SECONDS}"
            self.assertIn(bound, supervisor)
            supervisor = supervisor.replace(bound, "deadline = time.monotonic() + 1.5", 1)
        start = "fictitious-start"
        with TemporaryDirectory() as directory:
            records = Path(directory)
            source = textwrap.dedent(f"""\
                import os, sys, time
                from pathlib import Path
                def record(name):
                    (Path({directory!r}) / name).write_text(str(os.getpid()))
                record("child")
                """) + textwrap.dedent(body)
            names = ("child", *descendants)
            try:
                result = subprocess.run(
                    [sys.executable, "-I", "-c", supervisor, start],
                    input=source.encode(), capture_output=True, timeout=8, check=False,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, start.encode() + b"\n" + reply)
                for name in names:
                    pid = int((records / name).read_text())
                    self.assertFalse(Path(f"/proc/{pid}").exists(), f"{name} {pid} was left behind")
            finally:
                for name in names:
                    record = records / name
                    if record.exists():
                        pid = int(record.read_text())
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)

    def test_program_ends_with_its_status_and_both_streams(self) -> None:
        self.run_supervisor("""
            print("fictitious stdout", flush=True)
            print("fictitious stderr", file=sys.stderr, flush=True)
            raise SystemExit(7)
            """, code=7, reply=b"fictitious stdout\nfictitious stderr\n")

    def test_hanging_program_is_ended_and_reaped_at_the_bound(self) -> None:
        self.run_supervisor("time.sleep(30)\n", code=124, shorten=True)

    def test_orphan_is_ended_and_reaped_even_in_its_own_session(self) -> None:
        for detached in (False, True):
            with self.subTest(detached=detached):
                self.run_supervisor(f"""
                    read, write = os.pipe()
                    if os.fork() == 0:
                        os.close(read)
                        if {detached!r}:
                            os.setsid()
                        record("orphan")
                        os.write(write, b"ready")
                        os.close(write)
                        time.sleep(30)
                        os._exit(0)
                    os.close(write)
                    assert os.read(read, 5) == b"ready"
                    os.close(read)
                    """, code=0, descendants=("orphan",))

    def test_closed_streams_do_not_let_a_hanging_program_escape(self) -> None:
        self.run_supervisor("""
            os.close(0)
            os.close(1)
            os.close(2)
            time.sleep(30)
            """, code=124, shorten=True)


class LockedRun(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = siblingtree.TREES_HOME / "example-cycle" / ("a" * 64)
        self.other = siblingtree.TREES_HOME / "another-cycle" / ("b" * 64)
        self.sibling = replace(ci_stack(), checkout=self.checkout)
        self.lock = cistack_run.backuplock.ENGINE_LOCK.path

    def call(
        self, host: HarnessHost, *, over: str | None = None, selected: cistack_run.CiStack | None = None,
        code: int = 0, converge_code: int = 0, mismatch: tuple[str, str] | None = None,
        recorded: bool = False, compete: bool = False,
    ) -> tuple[int, str, Mock, Mock]:
        sibling = selected or self.sibling

        def change_mount() -> None:
            assert mismatch is not None
            if mismatch[1] == "document":
                path = f"{CI_ROOT}/compose.yaml"
                document = yaml.safe_load(host.files[path])
                document["services"][WORKER_SERVICE_NAME]["volumes"][0]["source"] = str(self.other / "gideon")
                host.files[path] = yaml.safe_dump(document)
            elif mismatch[1] == "container":
                for service, mounts in host.containers.values():
                    if service == WORKER_SERVICE_NAME:
                        mounts[0]["Source"] = str(self.other / "gideon")
            else:
                host.containers = {
                    container: value for container, value in host.containers.items() if value[0] != API_SERVICE_NAME
                }

        def converge(*args: object, **kwargs: object) -> int:
            self.assertEqual(args, (sibling, host))
            self.assertIn(self.lock, host.locks)
            self.assertEqual(kwargs["lock_detail"], "engine lock taken")
            self.assertFalse(kwargs["inspect_networks"])
            self.assertEqual(kwargs["site_path"], SITE_PATH)
            host.events.append(("converge", ""))
            host.mount(sibling.checkout)
            if mismatch is not None and mismatch[0] == "first":
                change_mount()
            return converge_code

        def body(names: list[str]) -> int:
            host.events.append(("body", ""))
            record = cistack_run.backuplock.parse(host.locks[self.lock])
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.command, "tools.cistack turns")
            if compete:
                before = host.commands[:]
                with patch.object(cistack_run.backuplock.os, "getpid", return_value=record.pid + 1):
                    self.assertEqual(cistack_run.up(sibling, host, site_path=SITE_PATH), 1)
                self.assertEqual(host.commands, before)
                self.assertIn(self.lock, host.locks)
            if recorded:
                names.append("run fictitious-run")
            if mismatch is not None and mismatch[0] == "last":
                change_mount()
            return code

        output = io.StringIO()
        with (
            patch.object(cistack_run, "_up_stages", side_effect=converge) as up,
            contextlib.redirect_stdout(output),
        ):
            harness = Mock(side_effect=body)
            status = cistack_run._locked_run(sibling, host, "turns", harness, site_path=SITE_PATH, over=over)
        return status, output.getvalue(), up, harness

    def assert_refused(self, host: HarnessHost, *, over: str | None = None,
                       selected: cistack_run.CiStack | None = None, detail: str) -> None:
        before = host.files.copy()
        status, output, converge, body = self.call(host, over=over, selected=selected)
        self.assertEqual(status, 1, output)
        self.assertIn("preconditions: refuse", output)
        self.assertIn(detail, output)
        self.assertIn(" Fix: ", output)
        self.assertNotIn("skipped:", output)
        converge.assert_not_called()
        body.assert_not_called()
        self.assertEqual(host.files, before)
        self.assertEqual(host.writes, [])
        self.assertNotIn(self.lock, host.locks)

    def test_frame_order_and_second_up_under_the_lock(self) -> None:
        host = HarnessHost()
        host.mount(self.checkout)
        status, output, converge, body = self.call(host, compete=True)
        self.assertEqual(status, 0, output)
        converge.assert_called_once()
        body.assert_called_once()
        self.assertEqual([event for event, _ in host.events if event != "mkdir"], [
            "take-lock", "backup-lock", "network", "network", "document", "containers", "mounts", "read-job",
            "converge", "document", "containers", "mounts", "body", "document", "containers", "mounts", "release-lock",
        ])
        self.assertTrue(all(held for _, held in host.engine_lock_reads))
        # The competing up polls the held lock for the whole bounded wait before it refuses.
        competing = 1 + round(cistack_run.backuplock.ENGINE_WAIT_SECONDS / cistack_run.backuplock.ENGINE_POLL_SECONDS)
        self.assertEqual(host.lock_events, [("take", self.lock)] * (1 + competing) + [("release", self.lock)])
        self.assertNotIn(self.lock, host.locks)
        self.assertIn("the engine lock is held by tools.cistack turns", output)
        row = f"mount: ok — the sibling mounts {'/'.join(self.checkout.parts[-2:])}"
        self.assertEqual(output.splitlines()[0], row)
        self.assertEqual(output.splitlines()[-2], row)
        self.assertTrue(output.splitlines()[-1].startswith("skew: ok — "))
        self.assertEqual(host.commands.count((
            "docker", "ps", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={cistack_run.CI_PROJECT}",
        )), 3)

    def test_root_and_held_engine_refuse_before_any_command(self) -> None:
        host = HarnessHost()
        host.euid = 1
        self.assert_refused(host, detail="root is required")
        self.assertEqual(host.lock_events, [])
        self.assertEqual(host.commands, [])
        host.euid = 0
        holder = cistack_run.backuplock.Record("fictitious holder", os.getpid() + 1, datetime(2030, 1, 2, tzinfo=UTC))
        host.locks[self.lock] = holder.to_json()
        status, output, converge, body = self.call(host)
        self.assertEqual(status, 1)
        self.assertIn(holder.command, output)
        self.assertIn(f"ps -p {holder.pid}", output)
        converge.assert_not_called()
        body.assert_not_called()
        self.assertEqual(host.commands, [])
        self.assertEqual(host.writes, [])
        self.assertEqual(host.locks[self.lock], holder.to_json())

    def test_a_held_engine_lock_is_waited_out_within_the_bound(self) -> None:
        """A converge started seconds after a sibling's take waits it out (hotfix engine-lock-bounded-wait)."""
        host = HarnessHost()
        holder = cistack_run.backuplock.Record("tools.cistack smoke", os.getpid() + 1, datetime(2030, 1, 2, tzinfo=UTC))
        host.locks[self.lock] = holder.to_json()
        take = host.take_lock

        def freed_after_two(path: PathLike, record: str) -> str | None:
            if len(host.lock_events) == 2:
                host.locks.pop(os.fspath(path))
            return take(path, record)

        with (
            patch.object(host, "take_lock", side_effect=freed_after_two),
            patch.object(cistack_run, "_lock_sleep") as slept,
        ):
            claim, row = cistack_run._engine_lock(host, "tools.cistack up")
        self.assertTrue(row.ok, row)
        self.assertEqual(row.detail, "engine lock taken")
        poll = cistack_run.backuplock.ENGINE_POLL_SECONDS
        self.assertEqual([call.args for call in slept.call_args_list], [(poll,), (poll,)])
        record = cistack_run.backuplock.parse(host.locks[self.lock])
        assert record is not None
        self.assertEqual(record.command, "tools.cistack up")
        cistack_run._release_engine_lock(host, claim)
        self.assertNotIn(self.lock, host.locks)

    def test_a_long_holder_still_refuses_after_the_bound(self) -> None:
        """The nightly's hours outlast the wait, so the stage refuses as before, the holder untouched."""
        host = HarnessHost()
        holder = cistack_run.backuplock.Record("gideon eval run", os.getpid() + 1, datetime(2030, 1, 2, tzinfo=UTC))
        host.locks[self.lock] = holder.to_json()
        with patch.object(cistack_run, "_lock_sleep") as slept:
            claim, row = cistack_run._engine_lock(host, "tools.cistack up")
        self.assertFalse(row.ok)
        self.assertIn("gideon eval run", row.detail)
        self.assertIn(f"ps -p {holder.pid}", row.fix)
        self.assertEqual(
            sum(call.args[0] for call in slept.call_args_list), cistack_run.backuplock.ENGINE_WAIT_SECONDS,
        )
        cistack_run._release_engine_lock(host, claim)
        self.assertEqual(host.locks[self.lock], holder.to_json())

    def test_backup_network_and_job_refusals(self) -> None:
        for reason in ("backup", "unreadable-record", "unreadable-table", "invalid-encoding",
                       "network", "network-read", "job", "job-read"):
            with self.subTest(reason=reason):
                host = HarnessHost()
                holder = cistack_run.backuplock.Record("fictitious restore", 12345, datetime(2030, 1, 2, tzinfo=UTC))
                if reason in {"backup", "unreadable-record", "unreadable-table", "invalid-encoding"}:
                    host.hold_backup_lock(holder.to_json() if reason == "backup" else "fictitious unreadable holder")
                    if reason == "unreadable-table":
                        host.read_errors[cistack_run.backuplock.LOCK_TABLE] = OSError("fictitious read failure")
                    elif reason == "invalid-encoding":
                        host.read_errors[cistack_run.backuplock.BACKUP_LOCK.path] = UnicodeDecodeError(
                            "utf-8", b"\xff", 0, 1, "fictitious bad encoding",
                        )
                    detail = holder.command if reason == "backup" else (
                        "record unreadable" if reason == "unreadable-record" else "backup lock could not be read"
                    )
                elif reason in {"network", "network-read"}:
                    network = network_name(INTEGRATION_NETWORK_NAME)
                    host.network_results[network] = (
                        completed([], returncode=1, stderr=f"network {network} not found")
                        if reason == "network" else OSError("fictitious Docker failure")
                    )
                    detail = INTEGRATION_NETWORK_NAME
                else:
                    host.mount(self.checkout)
                    host.job_id = 98765
                    host.job_returncode = int(reason == "job-read")
                    detail = "job 98765" if reason == "job" else "index"
                self.assert_refused(host, detail=detail)
                if reason not in {"job", "job-read"}:
                    self.assertNotIn(("document", ""), host.events)
                    self.assertEqual(host.job_read_locks, [])

    def test_standing_mounts_and_takeover(self) -> None:
        raw = Path("/example/repository/.claude/worktrees")
        own_raw, other_raw = raw / "example-cycle", raw / "another-cycle"
        older = self.checkout.with_name("c" * 64)
        tag = siblingtree.TAGS_HOME / "v9876.0.0" / ("d" * 40)
        push = siblingtree.TREES_HOME / siblingtree.PUSH_TREE_NAME / ("e" * 64)
        cases = (
            (self.checkout, None, True), (self.checkout, INSTALL_HOME, True),
            (self.checkout, tag, True), (self.checkout, push, True),
            (self.checkout, older, True), (own_raw, own_raw, True),
            (own_raw, older, True), (self.checkout, own_raw, False), (self.checkout, self.other, False),
            (self.checkout, other_raw, False), (own_raw, other_raw, False),
            (tag, self.checkout, False), (tag, own_raw, False),
        )
        for selected, standing, admitted in cases:
            for over in (None, "example-cycle", "another-cycle", "third-cycle"):
                with self.subTest(selected=selected, standing=standing, over=over):
                    host = HarnessHost()
                    if standing is not None:
                        host.mount(standing)
                    sibling = replace(self.sibling, checkout=selected)
                    slug = (standing.parent.name if standing is not None and standing.is_relative_to(siblingtree.TREES_HOME)
                            else standing.name if standing is not None else None)
                    if admitted or over == slug:
                        status, output, converge, body = self.call(host, selected=sibling, over=over)
                        self.assertEqual(status, 0, output)
                        converge.assert_called_once()
                        body.assert_called_once()
                    else:
                        self.assert_refused(host, selected=sibling, over=over, detail=f"worktree {slug}")
                        self.assertEqual(host.job_read_locks, [])

    def test_unknown_disagreeing_and_unreadable_mounts_refuse(self) -> None:
        for reason in ("unknown", "bad-tree", "bad-slug", "bad-tag", "bad-commit", "document", "invalid-document",
                       "disagree", "containers-only", "listing", "inspection", "invalid-listing", "invalid-inspection",
                       "missing-mount"):
            for over in (None, "another-cycle", "third-cycle"):
                with self.subTest(reason=reason, over=over):
                    host = HarnessHost()
                    host.mount(self.other)
                    if reason == "unknown":
                        host.mount(Path("/example/unrecognized"))
                    elif reason == "bad-tree":
                        host.mount(siblingtree.TREES_HOME / "another-cycle" / "bad-digest")
                    elif reason == "bad-slug":
                        host.mount(siblingtree.TREES_HOME / "invalid slug" / ("f" * 64))
                    elif reason == "bad-tag":
                        host.mount(siblingtree.TAGS_HOME / "example" / ("f" * 40))
                    elif reason == "bad-commit":
                        host.mount(siblingtree.TAGS_HOME / "v9876.0.0" / "fictitious-commit")
                    elif reason == "document":
                        host.read_errors[f"{CI_ROOT}/compose.yaml"] = PermissionError("fictitious private diagnostic")
                    elif reason == "invalid-document":
                        host.files[f"{CI_ROOT}/compose.yaml"] = "services: ["
                    elif reason == "disagree":
                        host.mount(self.checkout, document=False)
                    elif reason == "containers-only":
                        host.files.pop(f"{CI_ROOT}/compose.yaml")
                        if over == "another-cycle":
                            status, output, _, _ = self.call(host, over=over)
                            self.assertEqual(status, 0, output)
                            continue
                    elif reason in {"listing", "inspection"}:
                        key = "containers" if reason == "listing" else "mounts"
                        host.mount_reply[key] = completed([], returncode=1, stdout="fictitious reply")
                    elif reason in {"invalid-listing", "invalid-inspection"}:
                        key = "containers" if reason == "invalid-listing" else "mounts"
                        host.mount_reply[key] = completed([], stdout="fictitious reply")
                    else:
                        host.containers[f"{1:064x}"] = (API_SERVICE_NAME, [])
                    detail = "worktree another-cycle" if reason == "containers-only" else "the sibling"
                    self.assert_refused(host, over=over, detail=detail)
                    self.assertEqual(host.job_read_locks, [])

    def test_standing_document_alone_needs_the_named_takeover(self) -> None:
        for over in (None, "another-cycle", "third-cycle"):
            with self.subTest(over=over):
                host = HarnessHost()
                host.mount(self.other, running=False)
                if over == "another-cycle":
                    status, output, _, _ = self.call(host, over=over)
                    self.assertEqual(status, 0, output)
                else:
                    self.assert_refused(host, over=over, detail="worktree another-cycle")
                    self.assertNotIn(("mounts", ""), host.events)

    def test_first_and_last_mount_refusals_and_body_code(self) -> None:
        for when in ("first", "last"):
            for source in ("document", "container", "missing-api"):
                for code in (0, 7):
                    with self.subTest(when=when, source=source, code=code):
                        host = HarnessHost()
                        status, output, converge, body = self.call(
                            host, code=code, mismatch=(when, source), recorded=True,
                        )
                        self.assertEqual(status, 1, output)
                        converge.assert_called_once()
                        detail = ("the sibling's document or running API source mount is absent"
                                  if source == "missing-api" else "the sibling mounts another tree")
                        self.assertIn(f"mount: refuse — {detail}", output)
                        if when == "first":
                            body.assert_not_called()
                            self.assertNotIn("fictitious-run", output)
                            self.assertNotIn("skew:", output)
                        else:
                            body.assert_called_once()
                            self.assertIn("recorded run fictitious-run", output)
                            self.assertTrue(output.splitlines()[-1].startswith("skew: ok — "))
                        self.assertEqual(host.lock_events[-1], ("release", self.lock))
                        self.assertNotIn(self.lock, host.locks)
        status, output, _, body = self.call(HarnessHost(), code=7)
        self.assertEqual(status, 7, output)
        body.assert_called_once()
        status, output, _, body = self.call(HarnessHost(), converge_code=1)
        self.assertEqual(status, 1, output)
        body.assert_not_called()

    def test_parser_refusals_precede_the_engine_lock_and_converge(self) -> None:
        for words, detail in (
            (["turns", "--repeat", "0"], "repeat must be positive"),
            (["eval-run", "fictitious-slice"], "unrecognized arguments: fictitious-slice"),
        ):
            with self.subTest(words=words):
                host = HarnessHost()
                host.mount(self.checkout)
                before = host.files.copy()
                output, errors = io.StringIO(), io.StringIO()
                with (
                    patch.object(cistack_run, "_up_stages") as converge,
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors),
                    self.assertRaises(SystemExit) as refused,
                ):
                    cli.main([*words, "--checkout", str(self.checkout)], host=host, site_path=SITE_PATH)
                self.assertEqual(refused.exception.code, 2)
                self.assertIn(detail, errors.getvalue())
                self.assertEqual(output.getvalue(), "")
                converge.assert_not_called()
                self.assertEqual((host.lock_events, host.commands, host.writes), ([], [], []))
                self.assertEqual(host.files, before)

    def test_raised_body_still_reads_mount_and_skew_before_releasing_the_lock(self) -> None:
        for error in (SystemExit(2), RuntimeError("fictitious body failure")):
            for mismatch in (False, True):
                with self.subTest(error=error, mismatch=mismatch):
                    host = HarnessHost()
                    host.mount(self.checkout)
                    output = io.StringIO()

                    def body(recorded: list[str], *, host=host, error=error, mismatch=mismatch) -> int:
                        self.assertIn(self.lock, host.locks)
                        recorded.append("run fictitious-run")
                        if mismatch:
                            host.mount(self.other, document=False)
                        raise error

                    with (
                        patch.object(cistack_run, "_up_stages", return_value=0),
                        contextlib.redirect_stdout(output),
                        self.assertRaises(type(error)) as raised,
                    ):
                        cistack_run._locked_run(self.sibling, host, "turns", body, site_path=SITE_PATH)
                    self.assertIs(raised.exception, error)
                    first, last, skew = output.getvalue().splitlines()
                    self.assertTrue(first.startswith("mount: ok — "))
                    if mismatch:
                        self.assertIn("mount: refuse — the sibling mounts another tree", last)
                        self.assertIn("recorded run fictitious-run", last)
                    else:
                        self.assertEqual(last, first)
                    self.assertTrue(skew.startswith("skew: ok — "))
                    self.assertTrue(all(held for _, held in host.engine_lock_reads))
                    self.assertEqual(host.lock_events, [("take", self.lock), ("release", self.lock)])
                    self.assertNotIn(self.lock, host.locks)

    def test_turns_body_gets_the_unparsed_words_stack_stdin_and_checkout(self) -> None:
        from tools.turns import cli as turns_cli

        for trailing in ([], ["-"]):
            with self.subTest(trailing=trailing):
                host = HarnessHost()
                host.mount(self.other)
                words = ["--service", "--model", "legal", "--case", "fictional", "--case", "another", "--answers"]

                def converge(sibling: cistack_run.CiStack, io: HarnessHost, **_: object) -> int:
                    io.mount(sibling.checkout)
                    return 0

                with (
                    patch.object(cistack_run, "_up_stages", side_effect=converge),
                    patch.object(turns_cli, "main", return_value=0) as harness,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    code = cli.main(
                        ["turns", "--checkout", str(self.checkout), "--over", "another-cycle", *words, *trailing],
                        host=host, site_path=SITE_PATH,
                    )
                self.assertEqual(code, 0)
                harness.assert_called_once_with([*words, "--stack", CI_STACK, "-"], host=host, checkout=self.checkout)
                self.assertNotIn(self.lock, host.locks)

    def test_eval_run_carries_the_bare_keep_to_the_body(self) -> None:
        host = HarnessHost()

        def converge(sibling: cistack_run.CiStack, io: HarnessHost, **_: object) -> int:
            io.mount(sibling.checkout)
            return 0

        with (
            patch.object(cistack_run, "_up_stages", side_effect=converge),
            patch.object(cistack_run.evaluation_command, "run_eval", return_value=0) as body,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main([
                "eval-run", "--checkout", str(self.checkout), "--slice", cross_judge.SLICE, "--keep",
            ], host=host, site_path=SITE_PATH)
        self.assertEqual(code, 0)
        body.assert_called_once()
        args = body.call_args.args[0]
        self.assertEqual((args.keep, args.stack, args.slice), (keeping.KEEP_HOME, CI_STACK, [cross_judge.SLICE]))

    def test_eval_run_carries_the_instruction_to_the_body_and_sibling_request(self) -> None:
        version = str(RESEARCH_CONFIG[INSTRUCTION])
        digest = "a" * 64
        requests: list[bytes] = []

        class ConfigHost(HarnessHost):
            def run_bounded(
                self, argv: Command, *, input: bytes, limit: int, timeout: float,
            ) -> subprocess.CompletedProcess[bytes]:
                requests.append(input)
                return subprocess.CompletedProcess(list(argv), 0, f"{digest} on\n".encode(), b"")

        host = ConfigHost()

        def converge(sibling: cistack_run.CiStack, io: HarnessHost, **_: object) -> int:
            io.mount(sibling.checkout)
            return 0

        def evaluate(args: argparse.Namespace, *, reader: treeconfig.SiblingReader, **_: object) -> int:
            self.assertEqual(args.instruction, version)
            self.assertEqual(baselines.expected_config_hash(
                None, reranker=True, instruction=args.instruction, reader=reader,
            ), digest)
            return 0

        with (
            patch.object(cistack_run, "_up_stages", side_effect=converge),
            patch.object(cistack_run.evaluation_command, "run_eval", side_effect=evaluate) as body,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = cli.main([
                "eval-run", "--checkout", str(self.checkout), "--slice", "judgments", "--instruction", version,
            ], host=host, site_path=SITE_PATH)
        self.assertEqual(code, 0)
        body.assert_called_once()
        request, = requests
        self.assertEqual(json.loads(request), {
            "overrides": None, "reranker": True, "thinking_budget": None, "sampling": None, "instruction": version,
        })

    def test_eval_run_constructs_the_reader_after_the_first_mount_and_names_runs_on_skewed_mounts(self) -> None:
        reader_type = treeconfig.SiblingReader
        ids = (UUID("12345678-1234-4234-8234-123456789abc"), UUID("87654321-4321-4321-8321-abcdef987654"))
        words = ["--slice", "judgments", "--kind", "manual", "--ranked", "-"]
        expected_args = build_parser().parse_args(["eval", "run", "--stack", CI_STACK, *words])
        for mismatch, exit_code in ((None, 0), (None, 7), ("first", 0), ("last", 0), ("last", 7)):
            with self.subTest(mismatch=mismatch, exit_code=exit_code):
                host = HarnessHost()
                host.mount(self.other)
                output = io.StringIO()

                def converge(sibling: cistack_run.CiStack, io: HarnessHost, *, mismatch=mismatch, **_: object) -> int:
                    self.assertIn(self.lock, io.locks)
                    io.mount(sibling.checkout)
                    if mismatch == "first":
                        io.mount(self.other, document=False)
                    return 0

                def reader_factory(io: HarnessHost, project_dir: Path, *, output=output) -> treeconfig.SiblingReader:
                    self.assertIn(self.lock, io.locks)
                    self.assertEqual(project_dir, Path(CI_ROOT))
                    self.assertEqual(len([line for line in output.getvalue().splitlines() if line.startswith("mount: ok")]), 1)
                    return reader_type(cast(BoundedOutputHost, io), project_dir)

                def evaluate(args: object, *, host: HarnessHost, checkout_root: Path,
                             run_id_factory: Callable[[], str], reader: treeconfig.SiblingReader,
                             mismatch=mismatch, exit_code=exit_code) -> int:
                    self.assertEqual(args, expected_args)
                    self.assertEqual(checkout_root, self.checkout)
                    self.assertIs(reader.host, host)
                    self.assertEqual(reader.rendered_dir, Path(CI_ROOT))
                    self.assertIn(self.lock, host.locks)
                    self.assertEqual(tuple(run_id_factory() for _ in ids), tuple(map(str, ids)))
                    if mismatch == "last":
                        host.mount(self.other, document=False)
                    return exit_code

                with (
                    patch.object(cistack_run, "_up_stages", side_effect=converge),
                    patch.object(treeconfig, "SiblingReader", side_effect=reader_factory) as reader,
                    patch.object(cistack_run, "uuid4", side_effect=ids) as mint,
                    patch.object(cistack_run.evaluation_command, "run_eval", side_effect=evaluate) as evaluator,
                    contextlib.redirect_stdout(output),
                ):
                    code = cli.main(
                        ["eval-run", "--checkout", str(self.checkout), "--over", "another-cycle", *words],
                        host=host, site_path=SITE_PATH,
                    )
                rows = output.getvalue().splitlines()
                if mismatch == "first":
                    self.assertEqual(code, 1)
                    reader.assert_not_called()
                    evaluator.assert_not_called()
                    mint.assert_not_called()
                    self.assertFalse(any(line.startswith("skew:") for line in rows))
                else:
                    self.assertEqual(code, 1 if mismatch == "last" else exit_code)
                    reader.assert_called_once_with(host, Path(CI_ROOT))
                    evaluator.assert_called_once()
                    self.assertEqual(mint.call_count, len(ids))
                    self.assertTrue(rows[-1].startswith("skew: ok — "))
                    if mismatch == "last":
                        self.assertIn("mount: refuse — the sibling mounts another tree", rows[-2])
                        for run_id in ids:
                            self.assertIn(str(run_id), rows[-2])
                    else:
                        self.assertTrue(rows[-2].startswith("mount: ok — "))
                self.assertNotIn(self.lock, host.locks)

    def test_sample_build_defers_text_checks_through_build_and_promote(self) -> None:
        for initial, missing, promoting, mismatch, reports_name, build_code in (
            ("wiped", False, True, False, True, 0),
            ("refill", False, False, False, True, 0),
            ("live", False, True, True, True, 0),
            ("live", True, True, False, True, 0),
            ("wiped", True, False, False, True, 0),
            ("wiped", False, True, False, False, 0),
            ("wiped", False, True, False, False, 7),
        ):
            with self.subTest(initial=initial, missing=missing, promoting=promoting, mismatch=mismatch,
                              reports_name=reports_name, build_code=build_code):
                self.assert_sample_build(initial, missing, promoting, mismatch, reports_name, build_code)

    def assert_sample_build(
        self, initial: str, missing: bool, promoting: bool, mismatch: bool, reports_name: bool, build_code: int,
    ) -> None:
        base = row_for()
        label = base.corpus_lockfile
        assert label is not None and base.lexical_built_at is not None
        at = base.lexical_built_at
        candidate = replace(base, gen_id=sample_name(base.gen_id), state="built", dense_built_at=at, built_at=at)
        old_label = "corpus-2099-01-01"
        live = replace(candidate, gen_id=candidate.gen_id.replace(label, old_label), corpus_lockfile=old_label,
                       lockfiles=(old_label,), state="live", promoted_at=at)
        gate_id = "12345678-1234-4234-8234-123456789abc"
        gate_args = build_parser().parse_args([
            "eval", "run", "--slice", "build-gates", "--stack", CI_STACK, "--generation", candidate.gen_id,
        ])
        expected_build = build_parser().parse_args(["index", "build", "caselaw", "--sample", "--lockfile", label])
        success = StageResult("fixture-stage", True, "ready", "")
        selected_site = Path("/fictitious/site.yaml")

        host = HarnessHost()
        selected = replace(candidate, state="live", promoted_at=at) if initial == "refill" else candidate
        existing = (live,) if initial == "live" else ()
        before = (selected,) if initial == "refill" else existing
        host.generation_reply = (0, "\n".join(json.dumps(asdict(row)) for row in before))
        paths: dict[str, Path] = {}
        for index, row in enumerate((*existing, selected), 1):
            digest = hashlib.sha256(f"Fictitious sample text {index}".encode()).hexdigest()
            paths[row.gen_id] = cas.object_path(digest, CI_CASELAW_CAS_ROOT)
            host.manifest_replies[row.gen_id] = (0, json.dumps({
                "source_id": f"fictitious:opinion:{index}", "doc_id": f"{index:064x}",
                "canonical_text_sha256": digest,
            }))
        if initial != "wiped":
            host.mount(self.checkout)
        if initial == "live":
            host.files[str(paths[live.gen_id])] = "fictitious existing text"
        output = io.StringIO()

        def render_stage(sibling: cistack_run.CiStack, io: HarnessHost, *_: object) -> StageResult:
            io.mount(sibling.checkout)
            return success

        def build_sample(args: object, *, checkout: Path, host: HarnessHost, site_path: PathLike,
                         report_generation: Callable[[str], None]) -> int:
            self.assertEqual(args, expected_build)
            self.assertEqual(checkout, self.checkout)
            self.assertEqual(site_path, selected_site)
            self.assertIn(self.lock, host.locks)
            self.assertIn("verify: ok", output.getvalue())
            self.assertIn("mount: ok", output.getvalue())
            self.assertNotIn("sample-texts:", output.getvalue())
            self.assertFalse(any(sql and "FROM public.generation_documents" in sql for _, sql in host.inputs))
            if reports_name:
                report_generation(selected.gen_id)
                host.generation_reply = (0, "\n".join(json.dumps(asdict(row)) for row in (*existing, selected)))
                if not missing:
                    host.files[str(paths[selected.gen_id])] = "fictitious built text"
            return build_code

        def evaluate(args: object, *, host: HarnessHost, checkout_root: Path,
                     run_id_factory: Callable[[], str], reader: treeconfig.SiblingReader) -> int:
            self.assertEqual(args, gate_args)
            self.assertEqual(checkout_root, self.checkout)
            self.assertIs(reader.host, host)
            self.assertEqual(reader.rendered_dir, Path(CI_ROOT))
            self.assertIn(self.lock, host.locks)
            self.assertEqual(run_id_factory(), gate_id)
            self.assertEqual(run_id_factory(), gate_id)
            if mismatch:
                host.mount(self.other, document=False)
            return 0

        def promote_sample(args: object, *, host: HarnessHost, checkout: Path, site_path: PathLike,
                           run_gates: Callable[..., int]) -> int:
            self.assertEqual(args, build_parser().parse_args(["index", "promote", selected.gen_id]))
            self.assertEqual((checkout, site_path), (self.checkout, selected_site))
            self.assertIn(self.lock, host.locks)
            self.assertIn(f"{selected.gen_id}: 1 texts present", output.getvalue())
            return run_gates(gate_args, host=host, checkout_root=checkout, run_id_factory=lambda: gate_id)

        with (
            patch(f"{__name__}.matters_record_result", return_value=None),
            patch.object(cistack_run, "_preconditions", return_value=success),
            patch.object(cistack_run, "_secrets_stage", return_value=(success, cast(RenderInputs, object()))),
            patch.object(cistack_run, "_render_stage", side_effect=render_stage),
            patch.object(cistack_run, "_stores_stage", return_value=success),
            patch.object(cistack_run, "_start_stage", return_value=success),
            patch.object(cistack_run, "_manifest_stage", return_value=success),
            patch.object(cistack_run, "_verify_stage", return_value=StageResult("verify", True, "ready", "")),
            patch.object(evaluation_sample, "run_sample_build", side_effect=build_sample) as build,
            patch.object(promote, "run_index_promote", side_effect=promote_sample) as promote_call,
            patch.object(cistack_run.evaluation_command, "run_eval", side_effect=evaluate) as gates,
            contextlib.redirect_stdout(output),
        ):
            code = cli.main([
                "sample-build", "--checkout", str(self.checkout), "--lockfile", label,
                *(["--promote"] if promoting else []),
            ], host=host, site_path=selected_site)

        rows = output.getvalue().splitlines()
        build.assert_called_once()
        self.assertIs(build.call_args.kwargs["host"], host)
        self.assertEqual(code, build_code or int(missing or mismatch or (promoting and not reports_name)), rows)
        manifests = [sql for _, sql in host.inputs if sql and "FROM public.generation_documents" in sql]
        expected = (*existing, selected) if reports_name else ()
        self.assertEqual(len(manifests), len(expected))
        for row, sql in zip(expected, manifests, strict=True):
            self.assertIn(worker.bind("v_name", row.gen_id), sql)
        if missing:
            self.assertTrue(any(
                row.startswith(f"sample-texts: refuse — {selected.gen_id}: 1 of 1 texts absent Fix: ") for row in rows
            ), rows)
        if reports_name and not missing:
            self.assertIn("sample-texts: ok — " + ", ".join(f"{row.gen_id}: 1 texts present" for row in expected), rows)
        if promoting and reports_name and not missing:
            promote_call.assert_called_once()
            gates.assert_called_once()
        else:
            promote_call.assert_not_called()
            gates.assert_not_called()
        if promoting and not reports_name and not build_code:
            self.assertTrue(any("nothing was promoted" in row for row in rows))
        if build_code:
            self.assertFalse(any(row.startswith("sample-texts:") for row in rows))
        if mismatch:
            self.assertIn(f"recorded generation {selected.gen_id}, run {gate_id}", rows[-2])
            self.assertTrue(rows[-2].startswith("mount: refuse"))
        self.assertNotIn(self.lock, host.locks)

    def test_sample_build_rejoins_only_over_the_exact_selected_mount(self) -> None:
        name = sample_name(row_for().gen_id)

        def rejoin(_args: object, *, checkout: Path, host: HarnessHost, site_path: PathLike,
                   report_generation: Callable[[str], None]) -> int:
            self.assertEqual(checkout, self.checkout)
            self.assertEqual(site_path, SITE_PATH)
            self.assertIn(self.lock, host.locks)
            report_generation(name)
            return 0

        for mounted, over, job_returncode in (
            (self.checkout, None, 0), (self.checkout, None, 3),
            (self.checkout.with_name("c" * 64), None, 0), (self.other, "another-cycle", 0),
            (INSTALL_HOME, None, 0),
        ):
            with self.subTest(mounted=mounted, over=over, job_returncode=job_returncode):
                host = HarnessHost()
                host.mount(mounted)
                host.job_id, host.job_returncode = 98765, job_returncode
                output = io.StringIO()
                with (
                    patch.object(cistack_run, "_up_stages") as converge,
                    patch.object(evaluation_sample, "run_sample_build", side_effect=rejoin) as build,
                    patch.object(cistack_run, "_sample_texts_stage", return_value=StageResult(
                        "sample-texts", True, "fictitious sample texts present", "",
                    )) as texts,
                    contextlib.redirect_stdout(output),
                ):
                    code = cistack_run.sample_build(self.sibling, host, (), site_path=SITE_PATH, over=over)
                converge.assert_not_called()
                if mounted == self.checkout and not job_returncode:
                    self.assertEqual(code, 0, output.getvalue())
                    build.assert_called_once()
                    texts.assert_called_once_with(self.sibling, host, candidate=name)
                    self.assertIn("rejoining index job 98765", output.getvalue())
                    self.assertEqual(output.getvalue().count("mount: ok"), 2)
                    self.assertEqual(build.call_args.args[0], build_parser().parse_args(["index", "build", "caselaw", "--sample"]))
                else:
                    self.assertEqual(code, 1, output.getvalue())
                    build.assert_not_called()
                    texts.assert_not_called()
                    self.assertIn("refuse", output.getvalue())
                self.assertEqual(host.writes, [])
                self.assertNotIn(self.lock, host.locks)

    def test_skew_compares_only_loaded_product_files_and_caps_the_paths(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            harness = root / "harness"
            checkout = root / "checkout"
            (harness / "gideon").mkdir(parents=True)
            (checkout / "gideon").mkdir(parents=True)
            modules: dict[str, ModuleType] = {}
            differing = []
            for index in range(23):
                relative = Path("gideon") / f"fictitious_{index:02d}.py"
                source = harness / relative
                source.write_bytes(b"fictitious harness bytes")
                if index < 22:
                    (checkout / relative).write_bytes(b"fictitious checkout bytes")
                name = f"gideon.fictitious_{index:02d}"
                modules[name] = ModuleType(name)
                modules[name].__file__ = str(source)
                differing.append(relative.as_posix())
            unchanged = Path("gideon/unchanged.py")
            (harness / unchanged).write_bytes(b"fictitious identical text")
            (checkout / unchanged).write_bytes(b"fictitious identical text")
            modules["gideon.unchanged"] = ModuleType("gideon.unchanged")
            modules["gideon.unchanged"].__file__ = str(harness / unchanged)
            (harness / "gideon/unloaded.py").write_text("fictitious unloaded text")
            modules["gideon.outside"] = ModuleType("gideon.outside")
            modules["gideon.outside"].__file__ = str(root / "outside.py")
            (harness / "gideon/alias_loaded.py").write_text("fictitious loaded text")
            modules["fictional_import_name"] = ModuleType("fictional_import_name")
            modules["fictional_import_name"].__file__ = str(harness / "gideon/alias_loaded.py")
            differing.append("gideon/alias_loaded.py")
            differing.sort()
            with (
                patch.object(cistack_run, "__file__", str(harness / "tools/cistack/run.py")),
                patch.dict(sys.modules, modules),
            ):
                row = cistack_run._skew_row(checkout, RealHost())
                self.assertEqual(row, StageResult(
                    "skew", True, f"{len(differing)} loaded gideon module files differ — "
                    + ", ".join(differing[:20]) + f" ({len(differing) - 20} more)", "",
                ))
                self.assertIsNone(cistack_run._skew_row(harness, RealHost()))
                for name in differing:
                    (checkout / name).write_bytes((harness / name).read_bytes())
                self.assertEqual(cistack_run._skew_row(checkout, RealHost()),
                                 StageResult("skew", True, "0 loaded gideon module files differ", ""))

    def test_frame_omits_skew_over_the_harness_own_tree(self) -> None:
        status, output, _, body = self.call(HarnessHost(), selected=replace(self.sibling, checkout=ROOT))
        self.assertEqual(status, 0, output)
        body.assert_called_once()
        self.assertTrue(output.splitlines()[-1].startswith("mount: ok — "))
        self.assertNotIn("skew:", output)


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

    def test_stores_repair_through_the_wipe_names_the_sample_rebuild(self) -> None:
        # `down --wipe` drops the sample's record and stores (runs 51840999365 to 51847005921).
        sibling = ci_stack()
        host = FakeHost()
        host.files[str(sibling.project_dir / "compose.yaml")] = yaml.safe_dump(ci_compose_document(inputs()))
        with (
            patch.object(cistack_run.secrets, "SECRETS_DIR", sibling.secrets_dir),
            patch.object(cistack_run.stores, "converge", return_value=cistack_run.stores.ConvergeReport()),
        ):
            host.files.update(empty_store_secrets())
            host.files.update(turn_reader_secrets())
            self.assertTrue(cistack_run._stores_stage(sibling, host, site_path=SITE_PATH, sleep=lambda _: None).ok)
            [name] = host.matters_rows
            host.matters_stores.indices.clear()
            host.matters_stores.collections.clear()
            result = cistack_run._stores_stage(sibling, host, site_path=SITE_PATH, sleep=lambda _: None)
        self.assertEqual((result.name, result.ok), ("stores", False))
        self.assertIn(f"{name}: live generation absent in", result.detail)
        self.assertEqual(
            result.fix,
            "Run sudo python3 -m tools.cistack down --wipe, then sudo python3 -m tools.cistack up. "
            f"Run {cistack_run.command('index build caselaw --sample')}, then "
            f"{cistack_run.command('index promote <generation>')} with the generation the build names.",
        )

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

    def test_missing_candidate_refuses_even_without_a_live_sample(self) -> None:
        self.host.generation_reply = (0, "")
        result = cistack_run._sample_texts_stage(ci_stack(), self.host, candidate=self.live.gen_id)
        self.assertEqual((result.name, result.ok, result.detail), (
            "sample-texts", False, f"{self.live.gen_id}: generation is missing",
        ))
        self.assertIn(report.command("index build caselaw --sample"), result.fix)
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
                "grafana_admin_password", SEARXNG_SECRET_NAME, REPOSITORY_PASSPHRASE_NAME,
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
        order = Mock()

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
            patch.object(cistack_run.owui, "wait_ready", return_value=owui.ReadyResult(True)) as ready,
            patch.object(cistack_run.stores, "converge_owui_reader", wraps=cistack_run.stores.converge_owui_reader) as reader,
            patch.object(cistack_run.owui, "load_manifest", wraps=owui.load_manifest) as loaded,
            patch.object(cistack_run.owui, "bootstrap", side_effect=bootstrap) as pushed,
        ):
            order.attach_mock(ready, "ready")
            order.attach_mock(reader, "reader")
            order.attach_mock(loaded, "load")
            order.attach_mock(pushed, "push")
            result = cistack_run._manifest_stage(
                ci_stack(), host, client_factory=factory, sleep=lambda _: None
            )
        self.assertEqual(result, StageResult(
            "apply-manifest", True, "frontend state matches the CI manifest; frontend reader grants are current", "",
        ))
        reader.assert_called_once_with(host, Path(CI_ROOT))
        self.assertEqual([call[0] for call in order.mock_calls], ["ready", "reader", "load", "push"])
        self.assertEqual(calls[0], {})
        self.assertIs(calls[1], factory)
        self.assertEqual(calls[3], Path(CI_ROOT))

    def test_manifest_reader_refusal_stops_before_load_or_bootstrap(self) -> None:
        sibling = ci_stack()
        for installed in (False, True):
            with command_form(installed):
                for fix, expected in (
                    (host_stack.logs_fix(sibling.project_dir, "open-webui"), host_stack.logs_fix(sibling.project_dir, "open-webui")),
                    (f"Run {report.command('apply')}, then retry.", f"Run {cistack_run._UP_COMMAND}, then retry."),
                ):
                    with self.subTest(installed=installed, fix=fix):
                        host = FakeHost()
                        problem = report.Problem("Fixture catalog differs at public.fixture_table.id", fix)
                        with (
                            patch.object(cistack_run.owui, "wait_ready", return_value=owui.ReadyResult(True)),
                            patch.object(cistack_run.stores, "converge_owui_reader", return_value=problem) as reader,
                            patch.object(cistack_run.owui, "load_manifest", wraps=owui.load_manifest) as loaded,
                            patch.object(cistack_run.owui, "bootstrap", wraps=owui.bootstrap) as pushed,
                        ):
                            result = cistack_run._manifest_stage(
                                sibling, host, client_factory=factory_for(Frontend()), sleep=lambda _: None,
                            )
                        self.assertEqual(result, StageResult("apply-manifest", False, problem.problem, expected))
                        reader.assert_called_once_with(host, sibling.project_dir)
                        loaded.assert_not_called()
                        pushed.assert_not_called()

    def test_manifest_readiness_refusal_does_not_converge_reader(self) -> None:
        sibling = ci_stack()
        problem = owui.ReadyResult(False, "Fixture frontend is not ready", host_stack.logs_fix(sibling.project_dir, "open-webui"))
        with (
            patch.object(cistack_run.owui, "wait_ready", return_value=problem),
            patch.object(cistack_run.stores, "converge_owui_reader", wraps=cistack_run.stores.converge_owui_reader) as reader,
            patch.object(cistack_run.owui, "load_manifest", wraps=owui.load_manifest) as loaded,
        ):
            result = cistack_run._manifest_stage(
                sibling, FakeHost(), client_factory=factory_for(Frontend()), sleep=lambda _: None,
            )
        self.assertEqual(result, StageResult("apply-manifest", False, "Fixture frontend is not ready", problem.fix))
        reader.assert_not_called()
        loaded.assert_not_called()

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
    def test_entry_boundary_is_content_free_only_under_a_wrapper(self) -> None:
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                stderr = io.StringIO()
                error = ValueError("fictitious private diagnostic")
                with (
                    patch.dict(os.environ),
                    patch.object(cli, "main", side_effect=error),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(stderr),
                ):
                    if wrapped:
                        os.environ[report.GIDEON_SESSION_WRAPPER] = "1"
                        with self.assertRaises(SystemExit) as exited:
                            runpy.run_module("tools.cistack", run_name="__main__")
                        self.assertEqual(exited.exception.code, 1)
                        self.assertEqual(stderr.getvalue().splitlines(), [
                            "tools.cistack: internal error: ValueError. Fix: Report the failure with this run's rows, then retry.",
                        ])
                    else:
                        os.environ.pop(report.GIDEON_SESSION_WRAPPER, None)
                        with self.assertRaises(ValueError) as raised:
                            runpy.run_module("tools.cistack", run_name="__main__")
                        self.assertIs(raised.exception, error)
                        self.assertEqual(stderr.getvalue(), "")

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
