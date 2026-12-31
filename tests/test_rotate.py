"""Secret rotation behavior over an independent fake host and Compose stack."""

import argparse
import contextlib
import io
import json
import os
import stat as stat_module
import subprocess
import unittest
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from derivedstores_fake import (
    LayoutStores,
    matters_record_result,
    opensearch_authinfo_result,
)
from forms_harness import COMMAND_PREFIXES, assert_logs_fix, command_form
from test_announcements import window_query_argv
from test_apply import (
    PSQL_CORPUS_QUERY,
    PSQL_KEEPING,
    SYSTEMCTL_ACTIVE_DRILL_RETRY,
    SYSTEMCTL_ACTIVE_WEEKLY,
    SYSTEMCTL_ENABLE_DRILL_RETRY,
    SYSTEMCTL_ENABLE_WEEKLY,
    SYSTEMCTL_LINK_DRILL_RETRY,
    SYSTEMCTL_LINK_WEEKLY,
    address_check_argv,
    address_origin_response,
    healthy_address_commands,
    lock_stat,
    lock_table,
    timer_show,
)
from test_owui import live_model_actions
from test_pgbackrest import info_json
from test_render import artifact_source_files, declared_source_files, inputs
from test_render_qdrant import assert_read_token
from test_secrets import (
    PAIR_CERT_TEXT,
    PAIR_KEY_TEXT,
    PAIR_PUBLIC_TEXT,
    answer_pair_command,
    seed_pair,
)
from test_servedpins import LOCK_NAME, MODELS_LOCK_TEXT
from test_style import FakeTerminal, drawn_output, terminal_output
from test_tls import ADDRESS

from gideon.host import (
    backuplock,
    derivedstores,
    grafana,
    nogpu,
    owui,
    pgbackrest,
    report,
    rotate,
    secrets,
    servedpins,
    stores,
    tls,
    weights,
)
from gideon.host.apply import run_apply
from gideon.host.egress import EgressAllowlist
from gideon.host.images import load_image_lock
from gideon.host.index.record import GenerationRow
from gideon.host.models import CandidatePin, HardwareProfile, UnservedPin
from gideon.host.owui import Response
from gideon.host.render import ARTIFACTS, RenderInputs
from gideon.host.render.api import (
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    UPLOAD_ROLE,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.command import run_render
from gideon.host.render.compose import service_blocks
from gideon.host.render.engine import EMBED_SERVICE_NAME, ENGINE_SERVICE_NAME, RERANK
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.opensearch import (
    OPENSEARCH_METRICS_SECRET_NAME,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.render.owui import BANNERS_ROUTE, OWUI_COLLECTION_NAMES
from gideon.host.render.pgbackrest import REPOSITORY_PASSPHRASE_NAME
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.services import all_service_names, store_services
from gideon.host.render.services.prometheus import PrometheusService
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.host.secrets import SECRET_REGISTRY, SECRETS_DIR
from gideon.host.site import SiteConfig, load_site, load_site_text
from gideon.host.stack import compose_argv, exec_argv, logs_fix
from gideon.host.sysio import Command, Host, PathLike
from gideon.host.tls import CA_PATH, CERT_PATH

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
_EXAMPLE_INPUTS = inputs(EXAMPLE)
TEMPLATE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
)
SITE = "/etc/gideon/site.yaml"
RENDERED = "/etc/gideon/rendered"
PSQL_WINDOW_QUERY = window_query_argv(RENDERED)
_COMMITTED_LOCK = load_image_lock(ROOT / "images.lock").lock
assert _COMMITTED_LOCK is not None
_DIGESTS = {pin.name: pin.digest for pin in _COMMITTED_LOCK.images}
PUBLIC_REF = f"ghcr.io/tnmd-fdo/caddy@{_DIGESTS['caddy']}"
LOOPBACK_REF = f"127.0.0.1:5000/caddy@{_DIGESTS['caddy']}"
SMI = ("nvidia-smi", "-L")
SERVICE_GROUP = ("getent", "group", "gideon")
VERSION = ("docker", "compose", "version")
PULL = tuple(compose_argv(RENDERED, "pull"))
STORE_UP = tuple(compose_argv(RENDERED, "up", "-d", *store_services()))
UP = tuple(compose_argv(RENDERED, "up", "-d", "--remove-orphans"))
PS = tuple(compose_argv(RENDERED, "ps", "--all", "--format", "json"))
PSQL_POSTGRES_QUERY = tuple(
    exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "postgres", "-tA", "-f", "-")
)
PSQL_POSTGRES_STATEMENT = tuple(
    exec_argv(
        RENDERED,
        "postgres",
        "psql",
        "-U",
        "postgres",
        "-d",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-f",
        "-",
    )
)
PSQL_SUPERUSER_GIDEON_STATEMENT = tuple(
    exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "-f", "-")
)
PSQL_SUPERUSER_OWUI_STATEMENT = tuple(
    exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "openwebui", "-v", "ON_ERROR_STOP=1", "-f", "-")
)
PSQL_SUPERUSER_OWUI_QUERY = tuple(
    exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "openwebui", "-tA", "-v", "ON_ERROR_STOP=1", "-f", "-")
)
PSQL_GIDEON_QUERY = tuple(
    exec_argv(RENDERED, "postgres", "psql", "-U", "gideon", "-d", "gideon", "-tA", "-f", "-")
)
PSQL_GIDEON_STATEMENT = tuple(
    exec_argv(
        RENDERED,
        "postgres",
        "psql",
        "-U",
        "gideon",
        "-d",
        "gideon",
        "-v",
        "ON_ERROR_STOP=1",
        "-f",
        "-",
    )
)
PSQL_MIGRATION = tuple(
    exec_argv(
        RENDERED,
        "postgres",
        "psql",
        "-U",
        "gideon",
        "-d",
        "gideon",
        "-v",
        "ON_ERROR_STOP=1",
        "--single-transaction",
        "-f",
        "-",
    )
)
PG_UID = tuple(exec_argv(RENDERED, "postgres", "id", "-u", "postgres"))
PG_GID = tuple(exec_argv(RENDERED, "postgres", "id", "-g", "postgres"))
PG_STANZA_CREATE = tuple(pgbackrest.exec_argv(RENDERED, "stanza-create"))
PG_CHECK = tuple(pgbackrest.exec_argv(RENDERED, "check"))
PG_ARCHIVE_HISTORY = tuple(pgbackrest.archive_history_argv(RENDERED))
PG_INFO = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
SYSTEMCTL_RELOAD = ("systemctl", "daemon-reload")
SYSTEMCTL_LINK_SERVICE = (
    "systemctl",
    "link",
    f"{RENDERED}/systemd/gideon-users-reconcile.service",
)
SYSTEMCTL_ENABLE = (
    "systemctl",
    "enable",
    "--now",
    f"{RENDERED}/systemd/gideon-users-reconcile.timer",
)
SYSTEMCTL_ACTIVE = ("systemctl", "is-active", "gideon-users-reconcile.timer")
SYSTEMCTL_LINK_BACKUP = (
    "systemctl",
    "link",
    f"{RENDERED}/systemd/gideon-backup.service",
)
SYSTEMCTL_ENABLE_BACKUP = (
    "systemctl",
    "enable",
    "--now",
    f"{RENDERED}/systemd/gideon-backup.timer",
)
SYSTEMCTL_ACTIVE_BACKUP = ("systemctl", "is-active", "gideon-backup.timer")
SYSTEMCTL_LINK_DRILL = (
    "systemctl",
    "link",
    f"{RENDERED}/systemd/gideon-backup-drill.service",
)
SYSTEMCTL_ENABLE_DRILL = (
    "systemctl",
    "enable",
    "--now",
    f"{RENDERED}/systemd/gideon-backup-drill.timer",
)
SYSTEMCTL_ACTIVE_DRILL = ("systemctl", "is-active", "gideon-backup-drill.timer")
SYSTEMCTL_LINK_VERIFY = (
    "systemctl",
    "link",
    f"{RENDERED}/systemd/gideon-backup-verify.service",
)
SYSTEMCTL_ENABLE_VERIFY = (
    "systemctl",
    "enable",
    "--now",
    f"{RENDERED}/systemd/gideon-backup-verify.timer",
)
SYSTEMCTL_ACTIVE_VERIFY = ("systemctl", "is-active", "gideon-backup-verify.timer")
SYSTEMCTL_LINK_NIGHTLY = (
    "systemctl",
    "link",
    f"{RENDERED}/systemd/gideon-eval-nightly.service",
)
SYSTEMCTL_ENABLE_NIGHTLY = (
    "systemctl",
    "enable",
    "--now",
    f"{RENDERED}/systemd/gideon-eval-nightly.timer",
)
SYSTEMCTL_ACTIVE_NIGHTLY = ("systemctl", "is-active", "gideon-eval-nightly.timer")
SYSTEMCTL_LINK_PROPOSALS = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-proposals-tally.service",
)
SYSTEMCTL_ENABLE_PROPOSALS = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-proposals-tally.timer",
)
SYSTEMCTL_ACTIVE_PROPOSALS = ("systemctl", "is-active", "gideon-proposals-tally.timer")
SYSTEMCTL_LINK_UPSTREAM_WATCH = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-upstream-watch.service",
)
SYSTEMCTL_ENABLE_UPSTREAM_WATCH = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-upstream-watch.timer",
)
SYSTEMCTL_ACTIVE_UPSTREAM_WATCH = ("systemctl", "is-active", "gideon-upstream-watch.timer")
SYSTEMCTL_LINK_RETENTION_SWEEP = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-retention-sweep.service",
)
SYSTEMCTL_ENABLE_RETENTION_SWEEP = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-retention-sweep.timer",
)
SYSTEMCTL_ACTIVE_RETENTION_SWEEP = ("systemctl", "is-active", "gideon-retention-sweep.timer")
SYSTEMCTL_LINK_ANNOUNCEMENTS_SYNC = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-announcements-sync.service",
)
SYSTEMCTL_ENABLE_ANNOUNCEMENTS_SYNC = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-announcements-sync.timer",
)
SYSTEMCTL_ACTIVE_ANNOUNCEMENTS_SYNC = ("systemctl", "is-active", "gideon-announcements-sync.timer")
SYSTEMCTL_LINK_ATTENTION_COUNT = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-attention-count.service",
)
SYSTEMCTL_ENABLE_ATTENTION_COUNT = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-attention-count.timer",
)
SYSTEMCTL_ACTIVE_ATTENTION_COUNT = ("systemctl", "is-active", "gideon-attention-count.timer")
SYSTEMCTL_LINK_MATTERS_SWITCH = (
    "systemctl", "link", f"{RENDERED}/systemd/gideon-matters-switch.service",
)
SYSTEMCTL_ENABLE_MATTERS_SWITCH = (
    "systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-matters-switch.timer",
)
SYSTEMCTL_ACTIVE_MATTERS_SWITCH = ("systemctl", "is-active", "gideon-matters-switch.timer")
CERT = CERT_PATH
HANDSHAKE = (
    "openssl",
    "s_client",
    "-connect",
    "127.0.0.1:443",
    "-servername",
    "gideon.example.org",
    "-verify_hostname",
    "gideon.example.org",
    "-CAfile",
    CA_PATH,
    "-verify_return_error",
)
SERVED_FP = ("openssl", "x509", "-noout", "-fingerprint", "-sha256")
PLACED_FP = ("openssl", "x509", "-in", CERT, "-noout", "-fingerprint", "-sha256")
LEAF = "-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----\n"
FINGERPRINT = "sha256 Fingerprint=81:2C:7A:46:FB:2D:27:AA\n"

Outcome = (
    subprocess.CompletedProcess[str] | list[subprocess.CompletedProcess[str]]
    | OSError | subprocess.SubprocessError
)


def done(
    argv: tuple[str, ...],
    rc: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), rc, stdout, stderr)


def healthy_ingress() -> dict[tuple[str, ...], Outcome]:
    return {
        HANDSHAKE: done(HANDSHAKE, stdout=f"CONNECTED\n{LEAF}---\nVerify return code: 0 (ok)\n"),
        SERVED_FP: done(SERVED_FP, stdout=FINGERPRINT),
        PLACED_FP: done(PLACED_FP, stdout=FINGERPRINT),
    }


def manifest_inspect(ref: str, *, insecure: bool) -> tuple[str, ...]:
    return ("docker", "manifest", "inspect", *(('--insecure',) if insecure else ()), ref)


def image_inspect(ref: str) -> tuple[str, ...]:
    return ("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref)


def ps_rows(*rows: Mapping[str, str]) -> str:
    return "\n".join(json.dumps(row) for row in rows) + "\n"


def running_rows(
    *,
    render_inputs: RenderInputs = _EXAMPLE_INPUTS,
) -> str:
    """Every service the host renders running, healthy where its block has a healthcheck."""

    rows = []
    for service, block in service_blocks(render_inputs).items():
        assert isinstance(block, Mapping)
        health = "healthy" if "healthcheck" in block else ""
        rows.append({"Service": service, "State": "running", "Health": health})
    return ps_rows(*rows)


class FakeFrontend:
    def __init__(self) -> None:
        self.users: list[dict[str, object]] = []
        self.groups: list[dict[str, object]] = []
        self.next_group = 1
        self.next_user = 1
        self.functions: list[dict[str, object]] = []
        self.models: list[dict[str, object]] = []
        self.banners: list[dict[str, object]] = []

    def _group(self, value: Mapping[str, object]) -> dict[str, object]:
        return {
            "id": value["id"],
            "name": value["name"],
            "description": value.get("description", ""),
            "permissions": value.get("permissions", {}),
        }

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        payload = dict(body) if isinstance(body, Mapping) else {}
        route = path.split("?", 1)[0]
        if route == "/ready":
            return Response(200, {"status": True})
        if route == "/api/v1/auths/signin":
            return Response(200, {"token": "t"})
        if route == "/api/v1/auths/api_key":
            return Response(200, {"api_key": "sk-x"})
        if route == "/api/v1/users/all":
            return Response(200, {"users": self.users, "total": len(self.users)})
        if route == "/api/v1/groups/" and method == "GET":
            return Response(200, [self._group(group) for group in self.groups])
        if route == "/api/v1/groups/create":
            group = {
                "id": f"g{self.next_group}",
                "name": payload.get("name", ""),
                "description": payload.get("description", ""),
                "permissions": payload.get("permissions", {}),
                "user_ids": [],
            }
            self.next_group += 1
            self.groups.append(group)
            return Response(200, self._group(group))
        if route.startswith("/api/v1/groups/id/"):
            parts = route.split("/")
            group_id = parts[5]
            group = next(group for group in self.groups if group["id"] == group_id)
            if parts[6] == "delete":
                self.groups.remove(group)
                return Response(200, True)
            if parts[6] == "update":
                group["name"] = payload.get("name", group["name"])
                group["permissions"] = payload.get("permissions", group["permissions"])
                return Response(200, self._group(group))
            if parts[6] == "users" and len(parts) == 7:
                return Response(200, [{"id": user_id} for user_id in group["user_ids"]])
            if parts[6] == "users" and parts[7] in {"add", "remove"}:
                user_ids = payload.get("user_ids", [])
                assert isinstance(user_ids, list)
                current = group["user_ids"]
                assert isinstance(current, list)
                if parts[7] == "add":
                    current.extend(user_id for user_id in user_ids if user_id not in current)
                else:
                    current[:] = [user_id for user_id in current if user_id not in user_ids]
                return Response(200, self._group(group))
        if route == "/api/v1/auths/add":
            user = {
                "id": f"u{self.next_user}",
                "email": payload.get("email", ""),
                "name": payload.get("name", ""),
                "role": payload.get("role", "user"),
                "username": payload.get("name"),
            }
            self.next_user += 1
            self.users.append(user)
            return Response(200, user)
        if route.startswith("/api/v1/users/") and route.endswith("/update"):
            user_id = route.split("/")[4]
            user = next(user for user in self.users if user["id"] == user_id)
            user["role"] = payload.get("role", user["role"])
            return Response(200, user)
        if route == "/api/v1/functions/" and method == "GET":
            return Response(200, self.functions)
        if route.startswith("/api/v1/functions/id/") and method == "GET":
            parts = route.split("/")
            identifier = parts[5]
            function = next((item for item in self.functions if item.get("id") == identifier), None)
            if len(parts) == 7 and parts[6] == "valves":
                return Response(200, (function or {}).get("valves") or {})
            return Response(200, function)
        if route == "/api/v1/models/base" and method == "GET":
            return Response(200, [model for model in self.models if model.get("base_model_id") is None])
        if route == "/api/v1/models/list" and method == "GET":
            presets = [model for model in self.models if model.get("base_model_id") is not None]
            page = int(path.partition("page=")[2] or 1)
            return Response(200, {"items": presets if page == 1 else [], "total": len(presets)})
        if route == "/api/v1/functions/sync":
            value = payload.get("functions", [])
            assert isinstance(value, list)
            self.functions = [dict(item) for item in value if isinstance(item, Mapping)]
            return Response(200, [])
        if route == "/api/v1/models/sync":
            value = payload.get("models", [])
            assert isinstance(value, list)
            self.models = [dict(item) for item in value if isinstance(item, Mapping)]
            return Response(200, [])
        if (method, route) == ("POST", "/api/v1/models/model/access/update"):
            record = next(row for row in self.models if row["id"] == payload["id"])
            record["access_grants"] = payload["access_grants"]
            return Response(200, record)
        if route == BANNERS_ROUTE and method == "GET":
            return Response(200, self.banners)
        if route == BANNERS_ROUTE and method == "POST":
            value = payload["banners"]
            assert isinstance(value, list)
            self.banners = list(value)
            return Response(200, self.banners)
        if route == "/api/models":
            return Response(
                200,
                {
                    "data": [
                        {
                            "id": model["id"],
                            "info": {key: value for key, value in model.items() if key != "params"},
                            "actions": live_model_actions(model, self.functions),
                        }
                        for model in self.models
                    ]
                },
            )
        raise AssertionError(f"unexpected frontend request: {method} {path}")


class FakeClient(owui.Client):
    def __init__(self, frontend: FakeFrontend, **credentials: str | None) -> None:
        super().__init__(
            "http://127.0.0.1",
            token=credentials.get("token"),
            api_key=credentials.get("api_key"),
        )
        self.frontend = frontend

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        return self.frontend.request(method, path, body)


class FakeGrafanaClient(grafana.Client):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1")
        self.sign_in_status = 200
        self.requests: list[tuple[str, str]] = []

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> grafana.Response:
        del body, headers
        self.requests.append((method, path))
        if method == "GET" and path == "/api/user":
            return grafana.Response(self.sign_in_status, {"private": "fictitious-response-body"})
        if method == "GET" and path == "/api/health":
            return grafana.Response(200, {"database": "ok"})
        raise AssertionError(f"unexpected Grafana request: {method} {path}")


class ApplyHost:
    """A complete recording host for the apply and rotate stage sequences."""

    def __init__(
        self,
        commands: Mapping[tuple[str, ...], Outcome],
        files: Mapping[str, str],
        *,
        euid: int = 0,
        lock_holder: str | None = None,
        lock_error: OSError | None = None,
    ) -> None:
        self.commands: dict[tuple[str, ...], Outcome] = dict(commands)
        self.files = dict(files)
        self.euid = euid
        self.calls: list[tuple[tuple[str, ...], Mapping[str, str] | None]] = []
        self.inputs: list[tuple[tuple[str, ...], str | None]] = []
        self.timeouts: list[tuple[tuple[str, ...], float | None]] = []
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.write_modes: dict[str, int] = {}
        self.chown_calls: list[tuple[str, int, int]] = []
        self.chown_failure = False
        self.public_keys: dict[str, str] = {}
        self.lock_holder = lock_holder
        self.lock_error = lock_error
        self.locks: dict[str, str] = {}
        self.lock_records: list[str] = []
        self.lock_log: list[tuple[str, str]] = []
        self.frontend = FakeFrontend()
        self.grafana = FakeGrafanaClient()
        self.grafana_credentials: list[tuple[str, str] | None] = []
        self.matters_rows: dict[str, GenerationRow] = {}
        self.matters_stores = LayoutStores()
        self.keeping_rows: list[str] = []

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
        del check, cwd, passthrough
        command = tuple(argv)
        self.calls.append((command, env))
        self.inputs.append((command, input))
        self.timeouts.append((command, timeout))
        if command == PSQL_KEEPING and command not in self.commands:
            state = "on" if "SELECT 'on'," in (input or "") else "off"
            change = "unchanged"
            if self.keeping_rows[-1:] != [state]:
                self.keeping_rows.append(state)
                change = "written"
            stamp = "1234\n" if state == "on" else ""
            return subprocess.CompletedProcess(list(command), 0, f"{change}\n{stamp}", "")
        if command and command[0] in {"openssl", "mv"}:
            answered = answer_pair_command(command, self.files, self.public_keys)
            if answered is not None:
                return answered
        generation_reply = matters_record_result(
            command, input, RENDERED, rows=self.matters_rows, events=self.matters_stores.events,
        )
        if generation_reply is not None:
            return generation_reply
        if command == PSQL_SUPERUSER_OWUI_QUERY and "pg_terminate_backend" in (input or ""):
            return done(command, stdout="0\n0\n")
        if command == PSQL_SUPERUSER_OWUI_STATEMENT and input == stores._owner_revoke_sql():
            return done(command)
        outcome = self.commands.get(command)
        if isinstance(outcome, (OSError, subprocess.SubprocessError)):
            raise outcome
        if isinstance(outcome, list):
            return outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if outcome is None:
            outcome = opensearch_authinfo_result(command, input, RENDERED)
        if outcome is None:
            outcome = self.matters_stores.result(command, input, RENDERED, files=self.files)
        if outcome is None:
            return subprocess.CompletedProcess(list(command), 127, "", "")
        return outcome

    def _is_dir(self, key: str) -> bool:
        return any(name.startswith(key.rstrip("/") + "/") for name in self.files)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
        if key == backuplock.LOCK_TABLE:
            return lock_table(self.locks)
        if key in self.locks:
            return self.locks[key]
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
        del encoding
        key = os.fspath(path)
        self.files[key] = text
        self.writes.append(key)
        self.write_modes[key] = mode

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or self._is_dir(key)

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path).rstrip("/") + "/"
        if not self._is_dir(key):
            raise FileNotFoundError(key)
        return sorted({name[len(key) :].split("/", 1)[0] for name in self.files if name.startswith(key)})

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        key = os.fspath(path)
        if key not in self.files and not missing_ok:
            raise FileNotFoundError(key)
        self.files.pop(key, None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.locks:
            return lock_stat(self.locks, key)
        if key in self.files:
            mode = stat_module.S_IFREG | 0o644
        elif self._is_dir(key):
            mode = stat_module.S_IFDIR | 0o755
        else:
            raise FileNotFoundError(key)
        return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        if self.chown_failure:
            raise PermissionError(os.fspath(path))
        self.chown_calls.append((os.fspath(path), uid, gid))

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

    def geteuid(self) -> int:
        return self.euid


def base_files(site: Path = EXAMPLE) -> dict[str, str]:
    files = {
        str(ROOT / "host.lock"): (ROOT / "host.lock").read_text(),
        str(ROOT / "images.lock"): (ROOT / "images.lock").read_text(),
        str(ROOT / LOCK_NAME): MODELS_LOCK_TEXT,
        str(servedpins.INSTALL_HOME / LOCK_NAME): MODELS_LOCK_TEXT,
        str(ROOT / "config/egress.yaml"): (ROOT / "config/egress.yaml").read_text(),
        str(ROOT / "courts.yaml"): (ROOT / "courts.yaml").read_text(),
        str(ROOT / "corpus/lockfiles/README.md"): (ROOT / "corpus/lockfiles/README.md").read_text(),
        **{
            str(ROOT / "compose" / path): (ROOT / "compose" / path).read_text()
            for path in TEMPLATE_PATHS
        },
        **artifact_source_files(),
        str(ROOT / "migrations" / "0001_audit_log.sql"): (
            ROOT / "migrations" / "0001_audit_log.sql"
        ).read_text(),
        SITE: site.read_text(),
        **declared_source_files(),
        CERT: "cert",
        "/etc/gideon/ca.pem": "ca",
    }
    for secret in SECRET_REGISTRY:
        if secret.kind == "password":
            files[str(SECRETS_DIR / secret.name)] = f"fixture-{secret.name}\n"
    seed_pair(files)
    files["/etc/gideon/secrets/ldap_bind_password"] = "fixture-ldap-bind\n"
    site_result = load_site(site)
    assert site_result.config is not None
    if site_result.config.alerts.smtp.user:
        files["/etc/gideon/secrets/smtp_password"] = "fixture-smtp\n"
    return files


def healthy_commands(
    ref: str = PUBLIC_REF,
    *,
    insecure: bool = False,
    render_inputs: RenderInputs = _EXAMPLE_INPUTS,
) -> dict[tuple[str, ...], Outcome]:
    commands: dict[tuple[str, ...], Outcome] = {
        SMI: done(SMI, stdout="GPU 0: X (UUID: GPU-aaaa)\nGPU 1: X (UUID: GPU-bbbb)\n"),
        SERVICE_GROUP: done(SERVICE_GROUP, stdout="gideon:x:4242:\n"),
        VERSION: done(VERSION, stdout="Docker Compose version v5.5.0\n"),
        PULL: done(PULL),
        STORE_UP: done(STORE_UP),
        UP: done(UP),
        PSQL_POSTGRES_QUERY: done(PSQL_POSTGRES_QUERY, stdout=""),
        PSQL_POSTGRES_STATEMENT: done(PSQL_POSTGRES_STATEMENT),
        PSQL_GIDEON_QUERY: done(PSQL_GIDEON_QUERY, stdout=""),
        PSQL_SUPERUSER_GIDEON_STATEMENT: done(PSQL_SUPERUSER_GIDEON_STATEMENT),
        PSQL_SUPERUSER_OWUI_STATEMENT: done(PSQL_SUPERUSER_OWUI_STATEMENT),
        PSQL_SUPERUSER_OWUI_QUERY: done(PSQL_SUPERUSER_OWUI_QUERY),
        PSQL_GIDEON_STATEMENT: done(PSQL_GIDEON_STATEMENT),
        PSQL_MIGRATION: done(PSQL_MIGRATION),
        PSQL_WINDOW_QUERY: done(PSQL_WINDOW_QUERY),
        PSQL_CORPUS_QUERY: done(PSQL_CORPUS_QUERY),
        SYSTEMCTL_RELOAD: done(SYSTEMCTL_RELOAD),
        SYSTEMCTL_LINK_SERVICE: done(SYSTEMCTL_LINK_SERVICE),
        SYSTEMCTL_ENABLE: done(SYSTEMCTL_ENABLE),
        SYSTEMCTL_ACTIVE: done(SYSTEMCTL_ACTIVE, stdout="active\n"),
        PG_UID: done(PG_UID, stdout="1234\n"),
        PG_GID: done(PG_GID, stdout="2345\n"),
        PG_STANZA_CREATE: done(PG_STANZA_CREATE),
        PG_CHECK: done(PG_CHECK),
        PG_ARCHIVE_HISTORY: done(PG_ARCHIVE_HISTORY),
        PG_INFO: done(PG_INFO, stdout=info_json()),
        SYSTEMCTL_LINK_BACKUP: done(SYSTEMCTL_LINK_BACKUP),
        SYSTEMCTL_ENABLE_BACKUP: done(SYSTEMCTL_ENABLE_BACKUP),
        SYSTEMCTL_ACTIVE_BACKUP: done(SYSTEMCTL_ACTIVE_BACKUP, stdout="active\n"),
        SYSTEMCTL_LINK_DRILL: done(SYSTEMCTL_LINK_DRILL),
        SYSTEMCTL_ENABLE_DRILL: done(SYSTEMCTL_ENABLE_DRILL),
        SYSTEMCTL_ACTIVE_DRILL: done(SYSTEMCTL_ACTIVE_DRILL, stdout="active\n"),
        SYSTEMCTL_LINK_DRILL_RETRY: done(SYSTEMCTL_LINK_DRILL_RETRY),
        SYSTEMCTL_ENABLE_DRILL_RETRY: done(SYSTEMCTL_ENABLE_DRILL_RETRY),
        SYSTEMCTL_ACTIVE_DRILL_RETRY: done(SYSTEMCTL_ACTIVE_DRILL_RETRY, stdout="active\n"),
        SYSTEMCTL_LINK_VERIFY: done(SYSTEMCTL_LINK_VERIFY),
        SYSTEMCTL_ENABLE_VERIFY: done(SYSTEMCTL_ENABLE_VERIFY),
        SYSTEMCTL_ACTIVE_VERIFY: done(SYSTEMCTL_ACTIVE_VERIFY, stdout="active\n"),
        SYSTEMCTL_LINK_NIGHTLY: done(SYSTEMCTL_LINK_NIGHTLY),
        SYSTEMCTL_ENABLE_NIGHTLY: done(SYSTEMCTL_ENABLE_NIGHTLY),
        SYSTEMCTL_ACTIVE_NIGHTLY: done(SYSTEMCTL_ACTIVE_NIGHTLY, stdout="active\n"),
        SYSTEMCTL_LINK_WEEKLY: done(SYSTEMCTL_LINK_WEEKLY),
        SYSTEMCTL_ENABLE_WEEKLY: done(SYSTEMCTL_ENABLE_WEEKLY),
        SYSTEMCTL_ACTIVE_WEEKLY: done(SYSTEMCTL_ACTIVE_WEEKLY, stdout="active\n"),
        SYSTEMCTL_LINK_PROPOSALS: done(SYSTEMCTL_LINK_PROPOSALS),
        SYSTEMCTL_ENABLE_PROPOSALS: done(SYSTEMCTL_ENABLE_PROPOSALS),
        SYSTEMCTL_ACTIVE_PROPOSALS: done(SYSTEMCTL_ACTIVE_PROPOSALS, stdout="active\n"),
        SYSTEMCTL_LINK_UPSTREAM_WATCH: done(SYSTEMCTL_LINK_UPSTREAM_WATCH),
        SYSTEMCTL_ENABLE_UPSTREAM_WATCH: done(SYSTEMCTL_ENABLE_UPSTREAM_WATCH),
        SYSTEMCTL_ACTIVE_UPSTREAM_WATCH: done(SYSTEMCTL_ACTIVE_UPSTREAM_WATCH, stdout="active\n"),
        SYSTEMCTL_LINK_RETENTION_SWEEP: done(SYSTEMCTL_LINK_RETENTION_SWEEP),
        SYSTEMCTL_ENABLE_RETENTION_SWEEP: done(SYSTEMCTL_ENABLE_RETENTION_SWEEP),
        SYSTEMCTL_ACTIVE_RETENTION_SWEEP: done(SYSTEMCTL_ACTIVE_RETENTION_SWEEP, stdout="active\n"),
        SYSTEMCTL_LINK_ANNOUNCEMENTS_SYNC: done(SYSTEMCTL_LINK_ANNOUNCEMENTS_SYNC),
        SYSTEMCTL_ENABLE_ANNOUNCEMENTS_SYNC: done(SYSTEMCTL_ENABLE_ANNOUNCEMENTS_SYNC),
        SYSTEMCTL_ACTIVE_ANNOUNCEMENTS_SYNC: done(SYSTEMCTL_ACTIVE_ANNOUNCEMENTS_SYNC, stdout="active\n"),
        SYSTEMCTL_LINK_ATTENTION_COUNT: done(SYSTEMCTL_LINK_ATTENTION_COUNT),
        SYSTEMCTL_ENABLE_ATTENTION_COUNT: done(SYSTEMCTL_ENABLE_ATTENTION_COUNT),
        SYSTEMCTL_ACTIVE_ATTENTION_COUNT: done(SYSTEMCTL_ACTIVE_ATTENTION_COUNT, stdout="active\n"),
        SYSTEMCTL_LINK_MATTERS_SWITCH: done(SYSTEMCTL_LINK_MATTERS_SWITCH),
        SYSTEMCTL_ENABLE_MATTERS_SWITCH: done(SYSTEMCTL_ENABLE_MATTERS_SWITCH),
        SYSTEMCTL_ACTIVE_MATTERS_SWITCH: done(SYSTEMCTL_ACTIVE_MATTERS_SWITCH, stdout="active\n"),
        PS: done(PS, stdout=running_rows(render_inputs=render_inputs)),
        **healthy_ingress(),
    }
    if render_inputs.site.https_address:
        commands.update(healthy_address_commands(render_inputs.site.https_address))
    for active in (SYSTEMCTL_ACTIVE_DRILL_RETRY, SYSTEMCTL_ACTIVE_WEEKLY):
        show = timer_show(active[-1])
        commands[show] = done(show, stdout="ActiveState=active\nUnitFileState=enabled\nInactiveEnterTimestamp=\n")
    for service in all_service_names():
        command = tuple(
            compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", service)
        )
        commands.setdefault(command, done(command))
    references = tuple(
        ref.replace("/caddy@", f"/{name}@").replace(_DIGESTS["caddy"], digest)
        for name, digest in _DIGESTS.items()
    )
    for image_reference in references:
        manifest = manifest_inspect(image_reference, insecure=insecure)
        commands[manifest] = done(manifest, stdout="{}")
        inspect = image_inspect(image_reference)
        commands[inspect] = done(inspect, stdout=json.dumps([image_reference]) + "\n")
        repository, digest = image_reference.rsplit("@", 1)
        listing = (
            "docker", "image", "ls", "--digests", "--format", "{{json .}}",
            "--filter", f"reference={repository}",
        )
        commands[listing] = done(listing, stdout=json.dumps({
            "Repository": repository,
            "Tag": "<none>",
            "Digest": digest,
            "ID": digest.removeprefix("sha256:")[:12],
            "Size": "1GB",
        }) + "\n")
    return commands


def fake_pull(
    _io: Host,
    _site: SiteConfig,
    profile: HardwareProfile,
    _allowlist: EgressAllowlist,
    *,
    candidates: tuple[CandidatePin, ...],
    unserved: tuple[UnservedPin, ...],
    candidate: CandidatePin | None = None,
) -> weights.PullOutcome:
    del candidates, candidate
    outcomes = tuple(
        weights.ModelOutcome(
            model.role,
            "present",
            tuple(weights.FileOutcome(file.path, "verified", file.size) for file in model.files),
        )
        for model in profile.models
    )
    return weights.PullOutcome(outcomes, (), True)


def client_factory(host: ApplyHost) -> Callable[..., owui.Client]:
    def make(**credentials: str | None) -> FakeClient:
        return FakeClient(host.frontend, **credentials)

    return make


def grafana_client_factory(host: ApplyHost) -> Callable[..., grafana.Client]:
    def make(*, credential: tuple[str, str] | None = None) -> FakeGrafanaClient:
        host.grafana_credentials.append(credential)
        return host.grafana

    return make


def run_apply_once(host: ApplyHost) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_apply(
            argparse.Namespace(),
            host=host,
            root=ROOT,
            pull_models=fake_pull,
            sleep=lambda _seconds: None,
            clock=lambda: 0.0,
            client_factory=client_factory(host),
            grafana_client_factory=grafana_client_factory(host),
        )
    return code, out.getvalue(), err.getvalue()


def run_rotate(
    host: ApplyHost, name: str, *, now: datetime | None = None, sleep: Callable[[float], None] = lambda _: None,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rotate.run_secrets_rotate(
            argparse.Namespace(name=name),
            host=host,
            root=ROOT,
            pull_models=fake_pull,
            sleep=sleep,
            clock=lambda: 0.0,
            client_factory=client_factory(host),
            grafana_client_factory=grafana_client_factory(host),
            now=now,
        )
    return code, out.getvalue(), err.getvalue()


def argv_calls(host: ApplyHost) -> list[tuple[str, ...]]:
    return [call[0] for call in host.calls]


def stages(output: str) -> list[str]:
    return [line.split(":", 1)[0] for line in output.splitlines()]


def force_recreate(service: str) -> tuple[str, ...]:
    return tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", service))


def assert_no_secret_text(test: unittest.TestCase, output: str, extra: tuple[str, ...] = ()) -> None:
    values = tuple(
        f"fixture-{secret.name}"
        for secret in SECRET_REGISTRY
        if secret.kind == "password"
    ) + ("fixture-ldap-bind", "fixture-smtp", PAIR_KEY_TEXT.strip(), PAIR_CERT_TEXT.strip()) + extra
    for value in values:
        test.assertNotIn(value, output)


class RealStack(unittest.TestCase):
    def new_host(self, site: Path = EXAMPLE) -> ApplyHost:
        site_result = load_site(site)
        assert site_result.config is not None
        loopback = site_result.config.registry.startswith("127.0.0.1:")
        host = ApplyHost(
            healthy_commands(
                LOOPBACK_REF if loopback else PUBLIC_REF,
                insecure=loopback,
                render_inputs=inputs(site),
            ),
            base_files(site),
        )
        if loopback:
            second_handshake = tuple(
                "gideon.exd.example.internal" if part == "gideon.example.org" else part
                for part in HANDSHAKE
            )
            host.commands[second_handshake] = host.commands[HANDSHAKE]
        return host

    def applied_host(self, site: Path = EXAMPLE) -> ApplyHost:
        host = self.new_host(site)
        config = load_site_text(host.files[SITE]).config
        assert config is not None
        with address_origin_response() if config.https_address else contextlib.nullcontext():
            code, _out, err = run_apply_once(host)
        self.assertEqual((code, err), (0, ""))
        return host


class StyledRotation(RealStack):
    def test_converging_rotation_draws_untimed_apply_rows(self) -> None:
        key = RERANK.secret_name
        code, plain, errors = run_rotate(self.applied_host(), key)
        self.assertEqual((code, errors), (0, ""), plain)
        host = self.applied_host()
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with terminal_output(stdout, stderr):
            result = rotate.run_secrets_rotate(
                argparse.Namespace(name=key), host=host, root=ROOT, pull_models=fake_pull,
                sleep=lambda _seconds: None, clock=lambda: 0.0,
                client_factory=client_factory(host), grafana_client_factory=grafana_client_factory(host),
            )

        self.assertEqual((result, stderr.getvalue()), (0, ""), stdout.getvalue())
        self.assertIn("rotate: ok", plain)
        self.assertIn("secrets: ok", plain)
        self.assertIn("verify: ok", plain)
        self.assertEqual(stdout.getvalue(), drawn_output(plain, 100))


class EngineRotation(RealStack):
    def test_reranker_key_rewrites_and_recreates_exactly_its_two_mounters(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/{RERANK.secret_name}"
        old_value = host.files[path].strip()
        baseline_calls = len(host.calls)
        before_manifest = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])

        code, out, err = run_rotate(host, RERANK.secret_name)

        self.assertEqual((code, err), (0, ""), out)
        new_value = host.files[path].strip()
        self.assertTrue(new_value)
        self.assertNotEqual(new_value, old_value)
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertIn((path, 0, 4242), host.chown_calls)
        calls = argv_calls(host)[baseline_calls:]
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate(RERANK.service_name), force_recreate(API_SERVICE_NAME)],
        )
        after_manifest = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        self.assertEqual(after_manifest["services"], before_manifest["services"])
        assert_no_secret_text(self, out + err, (old_value, new_value))

    def test_embedding_key_rewrites_and_recreates_its_three_mounters_in_order(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/embed_api_key"
        old_value = host.files[path].strip()
        baseline_calls = len(host.calls)
        before_manifest = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])

        code, out, err = run_rotate(host, "embed_api_key")

        self.assertEqual((code, err), (0, ""), out)
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertIn((path, 0, 4242), host.chown_calls)
        calls = argv_calls(host)[baseline_calls:]
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate(name) for name in (EMBED_SERVICE_NAME, API_SERVICE_NAME, WORKER_SERVICE_NAME)],
        )
        self.assertEqual(
            yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])["services"][EMBED_SERVICE_NAME],
            before_manifest["services"][EMBED_SERVICE_NAME],
        )
        assert_no_secret_text(self, out + err, (new_value,))

    def test_rotation_waits_in_stores_until_the_check_ends_or_the_bound_expires(self) -> None:
        for finishes in (True, False):
            with self.subTest(finishes=finishes):
                self.assert_rotation_wait(finishes)

    def assert_rotation_wait(self, finishes: bool) -> None:
        path = backuplock.MATTERS_LOCK.path
        host = self.applied_host()
        host.matters_stores.events.clear()
        host.lock_log.clear()
        holder = backuplock.Record("fixture check", os.getpid() + 1, datetime(2099, 1, 1, tzinfo=UTC)).to_json()
        host.locks[path] = holder
        pauses: list[float] = []

        def finish(seconds: float) -> None:
            self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
            self.assertFalse(host.matters_stores.events)
            self.assertEqual(host.locks.pop(path), holder)
            pauses.append(seconds)

        code, out, err = run_rotate(host, "engine_api_key", sleep=finish if finishes else pauses.append)
        self.assertEqual((code, err), (0 if finishes else 1, ""), out)
        if finishes:
            self.assertEqual(len(pauses), 1)
            self.assertIn("record read", host.matters_stores.events)
            self.assertIn(("release", path), host.lock_log)
            self.assertEqual(host.locks, {})
        else:
            self.assertIn("stores: refuse", out)
            self.assertIn("Wait for fixture check to finish", out)
            self.assertEqual(sum(pauses), MATTERS_LOCK_WAIT_SECONDS)
            self.assertEqual(host.locks, {path: holder})
            self.assertFalse(host.matters_stores.events)

    def test_engine_rotates_mount_and_carried_consumers_then_converges(self) -> None:
        host = self.applied_host()
        host.lock_log.clear()
        host.lock_records.clear()
        path = f"{SECRETS_DIR}/engine_api_key"
        old_value = host.files[path].strip()
        before_manifest = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        baseline_calls = len(host.calls)
        baseline_writes = len(host.writes)

        instant = datetime(2026, 9, 3, 1, 0, tzinfo=UTC)
        code, out, err = run_rotate(host, "engine_api_key", now=instant)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("preconditions: ok — Docker Compose is available, a verified apply is recorded, and no change is pending; engine lock taken", out)
        self.assertEqual(
            backuplock.parse(host.lock_records[0]),
            backuplock.Record("gideon secrets rotate engine_api_key", os.getpid(), instant),
        )
        self.assertEqual(
            stages(out),
            [
                "preconditions",
                "plan",
                "rotate",
                "recreate",
                "secrets",
                "render",
                "network",
                "registry",
                "pull",
                "models",
                "recreate",
                "stores",
                "start",
                "apply-manifest",
                "verify",
                "timers",
                "record",
            ],
        )
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertIn((path, 0, 4242), host.chown_calls)
        calls = argv_calls(host)[baseline_calls:]
        self.assertEqual([
            call for call in calls
            if call[:2] == ("openssl", "s_client") or "-fingerprint" in call or "-checkip" in call
        ], [HANDSHAKE, SERVED_FP, PLACED_FP])
        self.assertLess(calls.index(PULL), calls.index(PS))
        for link, enable, active in (
            (SYSTEMCTL_LINK_DRILL_RETRY, SYSTEMCTL_ENABLE_DRILL_RETRY, SYSTEMCTL_ACTIVE_DRILL_RETRY),
            (SYSTEMCTL_LINK_WEEKLY, SYSTEMCTL_ENABLE_WEEKLY, SYSTEMCTL_ACTIVE_WEEKLY),
        ):
            show = timer_show(active[-1])
            self.assertLess(calls.index(link), calls.index(show))
            self.assertLess(calls.index(show), calls.index(enable))
            self.assertLess(calls.index(enable), calls.index(active))
        self.assertIn(SYSTEMCTL_LINK_UPSTREAM_WATCH, calls)
        self.assertIn(SYSTEMCTL_ENABLE_UPSTREAM_WATCH, calls)
        self.assertIn(SYSTEMCTL_ACTIVE_UPSTREAM_WATCH, calls)
        self.assertLess(calls.index(SYSTEMCTL_LINK_UPSTREAM_WATCH), calls.index(SYSTEMCTL_LINK_RETENTION_SWEEP))
        self.assertLess(calls.index(SYSTEMCTL_LINK_RETENTION_SWEEP), calls.index(SYSTEMCTL_ENABLE_RETENTION_SWEEP))
        self.assertLess(calls.index(SYSTEMCTL_ENABLE_RETENTION_SWEEP), calls.index(SYSTEMCTL_ACTIVE_RETENTION_SWEEP))
        # Rotation shares apply's converge but prunes no image.
        self.assertFalse(any(call[:3] in {("docker", "image", "ls"), ("docker", "image", "rm")} for call in calls))
        self.assertEqual(calls.count(force_recreate(ENGINE_SERVICE_NAME)), 1)
        self.assertEqual(calls.count(force_recreate(API_SERVICE_NAME)), 1)
        self.assertEqual(calls.count(force_recreate("open-webui")), 0)
        self.assertLess(
            calls.index(force_recreate(ENGINE_SERVICE_NAME)),
            calls.index(force_recreate(API_SERVICE_NAME)),
        )
        self.assertEqual(
            yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])["services"][ENGINE_SERVICE_NAME],
            before_manifest["services"][ENGINE_SERVICE_NAME],
        )
        self.assertEqual(host.writes[-1], f"{RENDERED}/applied.yaml")
        written = host.writes[baseline_writes:]
        allowed = {path}
        for written_path in written:
            if new_value in host.files[written_path]:
                self.assertIn(written_path, allowed)
        self.assertNotIn(f"{RENDERED}/open-webui/env", written)
        for command, environment in host.calls[baseline_calls:]:
            self.assertNotIn(new_value, command)
            if environment is not None:
                self.assertNotIn(new_value, environment.values())
        for command, input_text in host.inputs[baseline_calls:]:
            self.assertNotIn(new_value, command)
            self.assertNotIn(new_value, input_text or "")
        self.assertEqual(
            host.lock_log,
            [
                ("take", backuplock.ENGINE_LOCK.path),
                ("take", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MATTERS_LOCK.path),
                ("take", backuplock.MODEL_RECORDS_LOCK.path),
                ("take", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MODEL_RECORDS_LOCK.path),
                ("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
                ("release", backuplock.ENGINE_LOCK.path),
            ],
        )
        assert_no_secret_text(self, out + err, (new_value,))

    def test_rotation_refuses_a_foreign_claim_before_plan_or_write(self) -> None:
        host = self.applied_host()
        host.lock_log.clear()
        holder = backuplock.Record(
            "eval run fixture", os.getpid() + 1, datetime(2026, 9, 3, tzinfo=UTC)
        )
        host.lock_holder = holder.to_json()
        before_files = dict(host.files)
        before_writes = list(host.writes)
        host.calls.clear()

        code, out, err = run_rotate(host, "engine_api_key")

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(stages(out), ["preconditions"])
        self.assertIn(holder.command, out)
        self.assertIn(f"pid {holder.pid}", out)
        self.assertIn("ps -p", out)
        self.assertEqual(host.files, before_files)
        self.assertEqual(host.writes, before_writes)
        self.assertEqual(
            [call for call in argv_calls(host) if call[0] == "docker"], [VERSION]
        )
        self.assertEqual(host.lock_log, [("take", backuplock.ENGINE_LOCK.path)])

    def test_rotation_nested_claim_passes_without_releasing(self) -> None:
        host = self.applied_host()
        host.lock_log.clear()
        holder = backuplock.Record(
            "outer command", os.getpid(), datetime(2026, 9, 3, tzinfo=UTC)
        )
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()

        code, out, err = run_rotate(host, "engine_api_key")

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("engine lock held by this process", out)
        self.assertEqual(host.lock_log, [
            ("take", backuplock.ENGINE_LOCK.path),
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("take", backuplock.MODEL_RECORDS_LOCK.path),
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MODEL_RECORDS_LOCK.path),
            ("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
            ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path),
        ])
        self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)


class ApiRotation(RealStack):
    def test_extraction_key_recreates_api_then_frontend_because_it_carries_the_key(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/{EXTRACTION_SECRET_NAME}"
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path].strip()
        old_env = host.files[env_path]
        baseline = len(host.calls)

        code, out, err = run_rotate(host, EXTRACTION_SECRET_NAME)

        self.assertEqual((code, err), (0, ""), out)
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        old_line = f"EXTERNAL_DOCUMENT_LOADER_API_KEY={old_value}\n"
        self.assertIn(old_line, old_env)
        self.assertEqual(host.files[env_path], old_env.replace(old_line, f"EXTERNAL_DOCUMENT_LOADER_API_KEY={new_value}\n"))
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call],
            [force_recreate(API_SERVICE_NAME), force_recreate("open-webui")],
        )
        assert_no_secret_text(self, out + err, (old_value, new_value))

    def test_no_gpu_extraction_key_recreates_the_frontend_as_sole_consumer(self) -> None:
        host = self.new_host()
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        host.commands[PS] = done(PS, stdout=running_rows(render_inputs=inputs(EXAMPLE, no_gpu=True)))
        code, out, err = run_apply_once(host)
        self.assertEqual((code, err), (0, ""), out)

        path = str(secrets.secret_path(EXTRACTION_SECRET_NAME))
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path].strip()
        old_env = host.files[env_path]
        baseline = len(host.calls)
        code, out, err = run_rotate(host, EXTRACTION_SECRET_NAME)
        self.assertEqual((code, err), (0, ""), out)
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        old_line = f"EXTERNAL_DOCUMENT_LOADER_API_KEY={old_value}\n"
        self.assertIn(old_line, old_env)
        self.assertEqual(host.files[env_path], old_env.replace(old_line, f"EXTERNAL_DOCUMENT_LOADER_API_KEY={new_value}\n"))
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call],
            [force_recreate("open-webui")],
        )
        assert_no_secret_text(self, out + err, (old_value, new_value))

    def test_empty_extraction_key_refuses_then_removal_apply_and_rotation_refresh_both_consumers(self) -> None:
        host = self.applied_host()
        path = str(secrets.secret_path(EXTRACTION_SECRET_NAME))
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path].strip()
        host.files[path] = ""
        before = dict(host.files)
        host.writes.clear()

        def assert_refusal(code: int, out: str, err: str) -> None:
            self.assertEqual(code, 1)
            message = out + err
            self.assertIn(path, message)
            self.assertIn("empty or whitespace", message)
            remove = message.index("Remove the empty file")
            apply = message.index(report.command("apply"), remove)
            rotate = message.index(report.command(f"secrets rotate {EXTRACTION_SECRET_NAME}"), apply)
            self.assertLess(remove, apply)
            self.assertLess(apply, rotate)
            self.assertEqual(host.files, before)
            self.assertEqual(host.writes, [])
            assert_no_secret_text(self, message, (old_value,))

        out, err = io.StringIO(), io.StringIO()
        baseline = len(host.calls)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_render(argparse.Namespace(diff=False), host=host, root=ROOT)
        assert_refusal(code, out.getvalue(), err.getvalue())
        assert_refusal(*run_apply_once(host))
        assert_refusal(*run_rotate(host, EXTRACTION_SECRET_NAME))
        self.assertFalse(any("--force-recreate" in call for call in argv_calls(host)[baseline:]))

        del host.files[path]
        baseline = len(host.calls)
        code, out_text, err_text = run_apply_once(host)
        self.assertEqual((code, err_text), (0, ""), out_text)
        generated = host.files[path].strip()
        self.assertTrue(generated)
        self.assertNotEqual(generated, old_value)
        self.assertIn(f"EXTERNAL_DOCUMENT_LOADER_API_KEY={generated}\n", host.files[env_path])
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call],
            [force_recreate("open-webui")],
        )
        assert_no_secret_text(self, out_text + err_text, (generated,))

        baseline = len(host.calls)
        code, out_text, err_text = run_rotate(host, EXTRACTION_SECRET_NAME)
        self.assertEqual((code, err_text), (0, ""), out_text)
        rotated = host.files[path].strip()
        self.assertTrue(rotated)
        self.assertNotIn(rotated, (generated, old_value))
        self.assertIn(f"EXTERNAL_DOCUMENT_LOADER_API_KEY={rotated}\n", host.files[env_path])
        self.assertNotIn(generated, host.files[env_path])
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call],
            [force_recreate(API_SERVICE_NAME), force_recreate("open-webui")],
        )
        assert_no_secret_text(self, out_text + err_text, (generated, rotated))

    def test_gideon_api_key_rotates_mount_and_frontend_carrier_then_converges(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/gideon_api_key"
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path].strip()
        baseline_calls = len(host.calls)
        baseline_writes = len(host.writes)

        code, out, err = run_rotate(host, "gideon_api_key")

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(
            stages(out),
            [
                "preconditions",
                "plan",
                "rotate",
                "recreate",
                "secrets",
                "render",
                "network",
                "registry",
                "pull",
                "models",
                "recreate",
                "stores",
                "start",
                "apply-manifest",
                "verify",
                "timers",
                "record",
            ],
        )
        self.assertIn("recreate: ok — recreated gideon-api: mount gideon_api_key", out)
        self.assertIn("start: ok — recreated open-webui: changed rendered files", out)
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertIn((path, 0, 4242), host.chown_calls)
        calls = argv_calls(host)[baseline_calls:]
        self.assertEqual(calls.count(force_recreate(ENGINE_SERVICE_NAME)), 0)
        self.assertEqual(calls.count(force_recreate(API_SERVICE_NAME)), 1)
        self.assertEqual(calls.count(force_recreate("open-webui")), 1)
        self.assertLess(
            calls.index(force_recreate(API_SERVICE_NAME)),
            calls.index(force_recreate("open-webui")),
        )
        self.assertIn(new_value, host.files[env_path])
        written = host.writes[baseline_writes:]
        allowed = {path, env_path}
        for written_path in written:
            if new_value in host.files[written_path]:
                self.assertIn(written_path, allowed)
        for command, environment in host.calls[baseline_calls:]:
            self.assertNotIn(new_value, command)
            if environment is not None:
                self.assertNotIn(new_value, environment.values())
        for command, input_text in host.inputs[baseline_calls:]:
            self.assertNotIn(new_value, command)
            self.assertNotIn(new_value, input_text or "")
        assert_no_secret_text(self, out + err, (new_value,))


class GrafanaRotation(RealStack):
    """The seeded password resets, records, and verifies without a lock or converge."""

    def setUp(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        self.name = "grafana_admin_password"
        self.path = str(secrets.secret_path(self.name))
        self.reset = tuple(exec_argv(
            RENDERED, "grafana", "grafana", "cli", "admin",
            "reset-admin-password", "--password-from-stdin",
        ))

    def ready_host(self, site: Path = EXAMPLE) -> ApplyHost:
        host = self.applied_host(site)
        host.commands[self.reset] = done(
            self.reset, stdout="New Password:\nAdmin password changed successfully ✔\n"
        )
        host.calls.clear()
        host.inputs.clear()
        host.timeouts.clear()
        host.reads.clear()
        host.writes.clear()
        host.write_modes.clear()
        host.chown_calls.clear()
        host.lock_log.clear()
        host.lock_records.clear()
        host.grafana_credentials.clear()
        host.grafana.requests.clear()
        return host

    def assert_isolated(self, host: ApplyHost, before: str, output: str, value: str) -> None:
        self.assertEqual(host.files[f"{RENDERED}/applied.yaml"], before)
        self.assertEqual(host.lock_log, [])
        self.assertEqual(host.lock_records, [])
        self.assertEqual(
            [call for call in argv_calls(host) if call[:2] == ("docker", "compose") and call != VERSION],
            [self.reset],
        )
        self.assertFalse(any("--force-recreate" in call for call in argv_calls(host)))
        for command, environment in host.calls:
            self.assertNotIn(value, " ".join(command))
            if environment is not None:
                self.assertNotIn(value, repr(environment))
        assert_no_secret_text(self, output, (value,))

    def test_resets_records_and_verifies_without_recreating_or_taking_the_lock(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = self.ready_host()
                host.files[str(derivedstores.OPENSEARCH_RESEED_DISCARD / "fictitious-preserved-data")] = "fictitious contents"
                before_files = dict(host.files)
                before = host.files[f"{RENDERED}/applied.yaml"]
                host.lock_holder = backuplock.Record(
                    "eval run fixture", os.getpid() + 1, datetime(2026, 9, 3, tzinfo=UTC)
                ).to_json()
                with (
                    patch.object(rotate, "_recreate") as recreate,
                    patch.object(rotate.apply, "converge") as converge,
                    patch.object(derivedstores, "unfinished_reseed", wraps=derivedstores.unfinished_reseed) as checked,
                    patch.object(rotate.grafana, "administrator", wraps=grafana.administrator) as administrator,
                ):
                    code, out, err = run_rotate(host, self.name)
                self.assertEqual((code, err), (0, ""), out)
                checked.assert_not_called()
                self.assertEqual(stages(out)[:-1], ["preconditions", "plan", "reset", "rotate", "verify"])
                self.assertIn("no engine lock taken — nothing is recreated", out)
                self.assertIn(f"{self.name}: seeded", out)
                self.assertIn("grafana reads the file at first start only and is not recreated", out)
                self.assertIn("CLI in the grafana service with the value on stdin", out)
                self.assertIn(f"stored password for {GRAFANA_ADMIN_USER} reset", out)
                self.assertIn(f"signed in as {GRAFANA_ADMIN_USER} through the ingress", out)
                self.assertEqual(out.splitlines()[-1], f"Copy the new value from {self.path} into the office password manager.")
                value = host.files[self.path].rstrip("\n")
                self.assertNotEqual(host.files[self.path], before_files[self.path])
                self.assertEqual(host.writes, [self.path])
                self.assertEqual(host.write_modes, {self.path: 0o440})
                self.assertEqual(host.chown_calls, [(self.path, 0, 4242)])
                self.assertEqual([record for record in host.inputs if record[0] == self.reset], [(self.reset, value + "\n")])
                self.assertEqual([record for record in host.timeouts if record[0] == self.reset], [(self.reset, rotate._RESET_TIMEOUT)])
                self.assertEqual(host.grafana_credentials, [(GRAFANA_ADMIN_USER, value)])
                self.assertEqual(host.grafana.requests, [("GET", "/api/user")])
                self.assertIn(self.path, host.reads)
                administrator.assert_called_once()
                site = load_site(EXAMPLE).config
                assert site is not None
                self.assertEqual(administrator.call_args.args[1], site.hostname)
                recreate.assert_not_called()
                converge.assert_not_called()
                for path, text in host.files.items():
                    if value in text:
                        self.assertEqual(path, self.path)
                    if path != self.path:
                        self.assertEqual(text, before_files[path])
                self.assert_isolated(host, before, out + err, value)

    def test_seeded_reset_is_not_gated_by_the_address_certificate(self) -> None:
        host = self.ready_host(SECOND)
        config = load_site_text(host.files[SITE]).config
        assert config is not None and config.https_address
        check = address_check_argv(config.https_address)
        host.commands[check] = done(check, stdout=f"IP {config.https_address} does NOT match certificate\n")
        before = host.files[f"{RENDERED}/applied.yaml"]
        old_value = host.files[self.path]
        with patch.object(tls, "certificate_address_problem", wraps=tls.certificate_address_problem) as checked:
            code, out, err = run_rotate(host, self.name)
        self.assertEqual((code, err), (0, ""), out)
        checked.assert_not_called()
        self.assertNotIn(check, argv_calls(host))
        self.assertNotEqual(host.files[self.path], old_value)
        self.assertEqual(host.writes, [self.path])
        self.assert_isolated(host, before, out + err, host.files[self.path].rstrip("\n"))

    def test_cli_failure_missing_success_and_timeout_stop_before_the_write(self) -> None:
        value = "fictitious-minted-grafana-password"
        outcomes: tuple[Outcome, ...] = (
            done(self.reset, rc=1, stdout=f"New Password:\n{value}\n", stderr=f"fictitious reset failure {value}"),
            done(self.reset, stdout=f"New Password:\nfictitious reset failure {value}\n"),
            done(self.reset, rc=1, stdout="Admin password changed successfully ✔\n", stderr="fictitious nonzero exit"),
            done(self.reset, stdout="New Password:\n", stderr="Admin password changed successfully ✔\n"),
            subprocess.TimeoutExpired(self.reset, rotate._RESET_TIMEOUT, output=value, stderr=value),
            done(self.reset, rc=127, stderr="fictitious unavailable CLI"),
            OSError(f"fictitious execution failure {value}"),
        )
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for outcome in outcomes:
                    with self.subTest(outcome=type(outcome).__name__):
                        host = self.ready_host()
                        before_files = dict(host.files)
                        before = host.files[f"{RENDERED}/applied.yaml"]
                        host.commands[self.reset] = outcome
                        with patch.object(secrets, "mint_password", return_value=value) as mint:
                            code, out, err = run_rotate(host, self.name)
                        self.assertEqual((code, err), (1, ""), out)
                        mint.assert_called_once_with()
                        self.assertEqual(stages(out), ["preconditions", "plan", "reset"])
                        row = next(line for line in out.splitlines() if line.startswith("reset: refuse"))
                        fix = row.partition(" Fix: ")[2]
                        prefix = "Nothing was written; read the logs with "
                        self.assertTrue(fix.startswith(prefix), row)
                        read, separator, retry = fix.removeprefix(prefix).partition(", then run ")
                        assert_logs_fix(self, read, ("grafana",), PRODUCTION_STACK)
                        self.assertEqual(separator + retry, f", then run {report.command(f'secrets rotate {self.name}')} again.")
                        if isinstance(outcome, subprocess.TimeoutExpired):
                            self.assertIn(f"exceeded {rotate._RESET_TIMEOUT} s", out)
                        elif isinstance(outcome, subprocess.CompletedProcess):
                            detail = report.command_detail(outcome).replace(value, "<redacted>")
                            self.assertIn(detail, out)
                        self.assertEqual(host.files, before_files)
                        self.assertEqual(host.writes, [])
                        self.assertEqual(host.grafana_credentials, [])
                        self.assertEqual(host.grafana.requests, [])
                        self.assertNotIn("Copy the new value", out)
                        self.assert_isolated(host, before, out + err, value)

    def test_service_group_write_refusal_stops_before_verifying_and_can_be_rerun(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = self.ready_host()
                before_files = dict(host.files)
                before = host.files[f"{RENDERED}/applied.yaml"]
                host.commands[SERVICE_GROUP] = [
                    done(SERVICE_GROUP, stdout="gideon:x:4242:\n"),
                    done(SERVICE_GROUP, rc=2),
                ]
                value = "fictitious-reset-but-unwritten-password"
                with patch.object(secrets, "mint_password", return_value=value):
                    code, out, err = run_rotate(host, self.name)
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(stages(out), ["preconditions", "plan", "reset", "rotate"])
                self.assertIn(secrets.SERVICE_GROUP_PROBLEM, out)
                self.assertIn(f"Correct {self.path} to root:gideon 0440", out)
                self.assertIn(f"{report.command(f'secrets rotate {self.name}')} again", out)
                self.assertIn("Grafana already holds a value the file does not", out)
                self.assertEqual(host.files, before_files)
                self.assertEqual(host.writes, [])
                self.assertEqual(host.grafana_credentials, [])
                self.assertNotIn("Copy the new value", out)
                self.assert_isolated(host, before, out + err, value)
                host.commands[SERVICE_GROUP] = done(SERVICE_GROUP, stdout="gideon:x:4242:\n")
                code, out, err = run_rotate(host, self.name)
                self.assertEqual((code, err), (0, ""), out)
                self.assertNotEqual(host.files[self.path], before_files[self.path])
                assert_no_secret_text(self, out + err, (host.files[self.path].strip(),))

    def test_refused_sign_in_keeps_the_written_file_and_prints_the_rerun_fix(self) -> None:
        for installed in (False, True):
            report.set_installed_form(installed)
            for status in (401, 403, 500):
                with self.subTest(installed=installed, status=status):
                    host = self.ready_host()
                    before = host.files[f"{RENDERED}/applied.yaml"]
                    old_value = host.files[self.path]
                    host.grafana.sign_in_status = status
                    code, out, err = run_rotate(host, self.name)
                    self.assertEqual((code, err), (1, ""), out)
                    self.assertEqual(stages(out), ["preconditions", "plan", "reset", "rotate", "verify"])
                    self.assertIn("verify: refuse", out)
                    self.assertIn("The file holds the value Grafana was given", out)
                    self.assertIn(f"{report.command(f'secrets rotate {self.name}')} again", out)
                    if status in (401, 403):
                        self.assertIn(f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}", out)
                    else:
                        self.assertIn(f"HTTP {status}", out)
                    self.assertNotIn("fictitious-response-body", out)
                    self.assertNotIn("Copy the new value", out)
                    self.assertEqual(host.writes, [self.path])
                    self.assertEqual(host.write_modes[self.path], 0o440)
                    self.assertEqual(host.chown_calls, [(self.path, 0, 4242)])
                    self.assertNotEqual(host.files[self.path], old_value)
                    value = host.files[self.path].strip()
                    self.assertEqual(host.grafana_credentials, [(GRAFANA_ADMIN_USER, value)])
                    self.assert_isolated(host, before, out + err, value)

    def test_secret_read_problem_stops_after_the_write_with_the_rerun_fix(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = self.ready_host()
                before = host.files[f"{RENDERED}/applied.yaml"]
                failure = report.Problem("Fictitious administrator secret read failure.", "unused fix")
                with patch.object(grafana, "administrator", return_value=failure):
                    code, out, err = run_rotate(host, self.name)
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(stages(out), ["preconditions", "plan", "reset", "rotate", "verify"])
                self.assertIn(failure.problem, out)
                self.assertIn(f"Run {report.command(f'secrets rotate {self.name}')} again", out)
                self.assertEqual(host.writes, [self.path])
                self.assertEqual(host.grafana_credentials, [])
                self.assertNotIn("Copy the new value", out)
                self.assert_isolated(host, before, out + err, host.files[self.path].strip())

    def test_default_ingress_factory_and_client_construction_failure(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = self.ready_host()
                hostname = "fictitious-grafana.example.invalid"
                factory = grafana_client_factory(host)
                with patch.object(grafana, "ingress_client_factory", return_value=factory) as ingress:
                    result = rotate._verify_sign_in(host, self.name, hostname, None)
                self.assertTrue(result.ok, result.detail)
                ingress.assert_called_once_with(hostname, ca_path=CA_PATH)
                self.assertEqual(host.grafana_credentials, [(GRAFANA_ADMIN_USER, host.files[self.path].strip())])
                failure = grafana.GrafanaError("Fictitious Grafana client construction failure.")
                with (
                    patch.object(grafana, "ingress_client_factory", return_value=factory),
                    patch.object(grafana.Administrator, "client", side_effect=failure),
                ):
                    result = rotate._verify_sign_in(host, self.name, hostname, None)
                self.assertFalse(result.ok)
                self.assertEqual(result.detail, failure.problem)
                self.assertIn(report.command(f"secrets rotate {self.name}"), result.fix)


class RefusalClasses(RealStack):
    def test_passwordless_session_role_is_omitted_from_the_role_map(self) -> None:
        self.assertNotIn(None, rotate._ROLE_NAMES)
        self.assertNotIn("gideon_ro_session", rotate._ROLE_NAMES.values())

    def test_fixes_follow_the_run_form_and_lock_keeps_its_name(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"

                code, out, err = run_rotate(
                    ApplyHost(healthy_commands(), base_files(), euid=1000), "engine_api_key"
                )
                self.assertEqual((code, out), (1, ""))
                root_prefix = "gideon" if installed else "python3 -m gideon"
                self.assertEqual(
                    err,
                    "gideon secrets rotate: root is required. "
                    f"Fix: Run {root_prefix} secrets rotate engine_api_key as root, for example with sudo.\n",
                )

                for name, command in (
                    ("tls_key", "tls reload"),
                    ("ldap_bind_password", "apply"),
                    ("proxy_auth", "apply"),
                ):
                    with self.subTest(name=name):
                        code, out, err = run_rotate(self.new_host(), name)
                        self.assertEqual((code, out), (1, ""))
                        self.assertIn(f"{prefix} {command}", err)
                code, out, err = run_rotate(self.new_host(), "unknown-name")
                self.assertEqual((code, out), (1, ""))
                self.assertIn(
                    f"Run {prefix} secrets rotate <name> with a rotatable name", err
                )
                self.assertIn("grafana_admin_password", err.partition("generated:")[0])
                for name in ("postgres_gideon_password", "gideon_admin_password"):
                    with self.subTest(name=name):
                        code, out, err = run_rotate(self.new_host(), name)
                        self.assertEqual((code, out), (1, ""))
                        self.assertIn(f"then {prefix} apply; a ticket of its own", err)
                        self.assertIn("or Grafana's seeded administrator", err)
                        self.assertIn("stored value it resets through Grafana's own CLI", err)

                code, out, err = run_rotate(self.new_host(), "engine_api_key")
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"Fix: Run {prefix} apply, then retry.", out)
                host = self.new_host()
                entry = next(secret for secret in SECRET_REGISTRY if secret.name == "gideon_admin_api_key")
                with patch.object(host, "unlink", side_effect=OSError("fixture refusal")):
                    result = rotate._rotate(host, entry.name, entry)
                self.assertFalse(result.ok)
                self.assertIn(f"then {prefix} apply, then retry.", result.fix)

                host = self.new_host()
                recreate = force_recreate(ENGINE_SERVICE_NAME)
                host.commands[recreate] = done(recreate, rc=1, stderr="fixture refusal")
                result = rotate._recreate(host, RENDERED, "engine_api_key", (ENGINE_SERVICE_NAME,))
                self.assertFalse(result.ok)
                self.assertIn(
                    f"then {prefix} apply, then {prefix} secrets rotate engine_api_key again.",
                    result.fix,
                )

                host = self.applied_host()
                host.lock_records.clear()
                code, out, err = run_rotate(host, "engine_api_key")
                self.assertEqual((code, err), (0, ""), out)
                record = backuplock.parse(host.lock_records[0])
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record.command, "gideon secrets rotate engine_api_key")

                host.files[SITE] = host.files[SITE].replace(
                    "csa1@example.org", "changed@example.org"
                )
                code, out, err = run_rotate(host, "engine_api_key")
                self.assertEqual((code, err), (1, ""))
                self.assertIn(
                    f"Fix: Run {prefix} render --diff, then {prefix} apply, then retry.",
                    out,
                )

    def test_refusals_are_before_any_new_write_or_compose_call(self) -> None:
        host = self.applied_host()
        cases = (
            ("unknown-name", ("engine_api_key", "webui_secret_key", "grafana_admin_password")),
            ("tls_key", ("tls reload",)),
            ("ldap_bind_password", ("/etc/gideon/secrets/ldap_bind_password", "apply", "grafana")),
            ("postgres_gideon_password", ("Postgres role", "gideon")),
            (UPLOAD_SECRET_NAME, ("Postgres role", UPLOAD_ROLE)),
            ("postgres_gideon_ro_sibling_password", (
                "Postgres role gideon_ro_sibling", "ALTER ROLE gideon_ro_sibling PASSWORD",
            )),
            ("postgres_gideon_ro_grafana_password", (
                "Postgres role gideon_ro_grafana", "ALTER ROLE gideon_ro_grafana PASSWORD",
            )),
            ("postgres_gideon_ro_owui_password", (
                "Postgres role gideon_ro_owui", "ALTER ROLE gideon_ro_owui PASSWORD",
            )),
            ("gideon_admin_password", ("gideon-admin", "frontend")),
            ("gideon_eval_password", ("gideon-eval", "frontend")),
            (REPOSITORY_PASSPHRASE_NAME, ("pgBackRest repository", "cannot re-key", "docs/runbooks/backup-restore.md §9")),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                host.calls.clear()
                host.inputs.clear()
                host.writes.clear()
                host.lock_log.clear()
                code, out, err = run_rotate(host, name)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertEqual(host.calls, [])
                self.assertEqual(host.writes, [])
                self.assertEqual(host.lock_log, [])
                for text in expected:
                    self.assertIn(text, err)
                assert_no_secret_text(self, out + err)

    def test_rotation_converges_empty_repository_without_a_next_step(self) -> None:
        host = self.applied_host()
        host.commands[PG_INFO] = done(PG_INFO, stdout=info_json(2))
        code, out, err = run_rotate(host, RERANK.secret_name)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("repository holds no backup", out)
        self.assertNotIn(report.next_step("backup run --full"), out)

    def test_root_refusal_has_the_given_name_and_no_host_call(self) -> None:
        host = ApplyHost(healthy_commands(), base_files(), euid=1000)
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("secrets rotate engine_api_key", err)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.lock_log, [])
        assert_no_secret_text(self, out + err)


class Preconditions(RealStack):
    def test_address_certificate_refuses_before_secret_write_lock_or_recreate(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                host = self.applied_host(SECOND)
                config = load_site_text(host.files[SITE]).config
                assert config is not None and config.https_address
                check = address_check_argv(config.https_address)
                host.commands[check] = done(check, stdout=f"IP {config.https_address} does NOT match certificate\n")
                before = dict(host.files)
                host.calls.clear()
                host.writes.clear()
                host.lock_log.clear()
                host.lock_records.clear()
                name = "engine_api_key"
                code, out, err = run_rotate(host, name)
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(stages(out), ["preconditions"])
                self.assertIn("preconditions: refuse — certificate does not match https_address", out)
                self.assertNotIn(config.https_address, out)
                self.assertEqual(
                    out.strip().partition(" Fix: ")[2],
                    "Install a certificate covering the hostname and https_address as described in "
                    f"docs/runbooks/office-services-setup.md §4, run {prefix} tls reload, "
                    f"then re-run {prefix} secrets rotate {name}. "
                    f"Or remove https_address from /etc/gideon/site.yaml, run {prefix} apply, "
                    f"then re-run {prefix} secrets rotate {name}.",
                )
                self.assertEqual((host.files, host.writes, host.locks), (before, [], {}))
                self.assertEqual((host.lock_log, host.lock_records), ([], []))
                self.assertEqual(argv_calls(host), [VERSION, SMI, SERVICE_GROUP, check])

    def test_pending_address_change_refuses_before_the_certificate_check(self) -> None:
        host = self.applied_host()
        host.files[SITE] += f"\nhttps_address: {ADDRESS}\n"
        before = dict(host.files)
        host.calls.clear()
        host.writes.clear()
        host.lock_log.clear()
        with patch.object(tls, "certificate_address_problem", wraps=tls.certificate_address_problem) as check:
            code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("preconditions: refuse — apply has pending changes", out)
        check.assert_not_called()
        self.assertEqual((host.files, host.writes, host.lock_log), (before, [], []))

    def test_unfinished_reseed_refuses_nonseeded_rotation_under_the_engine_lock(self) -> None:
        host = self.applied_host()
        marker = derivedstores.OPENSEARCH_RESEED_DISCARD
        host.files[str(marker / "fictitious-preserved-data")] = "fictitious contents"
        before = dict(host.files)
        host.calls.clear()
        host.writes.clear()
        host.lock_log.clear()
        listdir = host.listdir

        def read(path: PathLike) -> list[str]:
            if Path(path) == marker.parent:
                self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
                self.assertEqual([call for call in argv_calls(host) if call[:2] == VERSION[:2]], [VERSION])
            return listdir(path)

        name = "engine_api_key"
        with patch.object(host, "listdir", side_effect=read) as checked:
            code, out, err = run_rotate(host, name)
        self.assertEqual(checked.call_args_list[-1].args, (marker.parent,))
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(stages(out), ["preconditions"])
        self.assertIn(f"preconditions: refuse — an unfinished OpenSearch reseed left {marker}", out)
        self.assertIn(f"Run {report.command('index reseed --rollback')}, then run {report.command(f'secrets rotate {name}')} again.", out)
        self.assertEqual((host.files, host.writes, host.locks), (before, [], {}))
        self.assertEqual([call for call in argv_calls(host) if call[:2] == VERSION[:2]], [VERSION])
        self.assertEqual(host.lock_log, [("take", backuplock.ENGINE_LOCK.path), ("release", backuplock.ENGINE_LOCK.path)])

    def test_no_applied_record_refuses_after_only_the_version_check(self) -> None:
        host = self.new_host()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_render(argparse.Namespace(diff=False), host=host, root=ROOT), 0)
        host.calls.clear()
        host.writes.clear()
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("preconditions: refuse", out)
        self.assertIn("apply", out)
        self.assertEqual(host.files[f"{SECRETS_DIR}/engine_api_key"], "fixture-engine_api_key\n")
        self.assertEqual(host.writes, [])
        self.assertEqual(argv_calls(host), [VERSION])
        self.assertEqual(host.lock_log, [])
        assert_no_secret_text(self, out + err)

    def test_pending_render_change_refuses_before_the_secret_write(self) -> None:
        host = self.applied_host()
        host.files[SITE] = host.files[SITE].replace("csa1@example.org", "changed@example.org")
        host.calls.clear()
        host.writes.clear()
        host.lock_log.clear()
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("render --diff", out)
        self.assertIn("sudo python3 -m gideon apply", out)
        self.assertEqual(host.files[f"{SECRETS_DIR}/engine_api_key"], "fixture-engine_api_key\n")
        self.assertEqual(host.writes, [])
        self.assertEqual(host.lock_log, [])
        assert_no_secret_text(self, out + err)

    def test_missing_carried_secret_refuses_rotation_before_write_or_compose(self) -> None:
        """A rotation keeps the apply refusal for an absent carried secret."""

        host = self.applied_host()
        del host.files[f"{SECRETS_DIR}/qdrant_api_key"]
        before = dict(host.files)
        host.calls.clear()
        host.writes.clear()
        host.lock_log.clear()

        code, out, err = run_rotate(host, "engine_api_key")

        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", out)
        self.assertIn("render inputs were refused", out)
        self.assertIn("Fix: Run sudo python3 -m gideon apply", err)
        self.assertEqual(host.files, before)
        self.assertEqual(host.writes, [])
        self.assertEqual(argv_calls(host), [VERSION])
        self.assertEqual(host.lock_log, [])
        assert_no_secret_text(self, out + err)

    def test_pending_secret_entry_change_names_its_mounters(self) -> None:
        """A changed entry is named in the pending-change refusal."""

        host = self.applied_host()
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["top_level"] = "0" * 64
        applied["top_level_parts"]["secrets"]["engine_api_key"]["sha256"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        host.calls.clear()
        host.writes.clear()
        host.lock_log.clear()

        code, out, err = run_rotate(host, "engine_api_key")

        self.assertEqual((code, err), (1, ""))
        self.assertIn(
            f"changed compose secrets: {ENGINE_SERVICE_NAME}, {API_SERVICE_NAME}", out
        )
        self.assertIn("preconditions: refuse", out)
        self.assertEqual(host.writes, [])
        self.assertEqual(host.lock_log, [])
        self.assertEqual(
            [call for call in argv_calls(host) if "--force-recreate" in call], []
        )
        assert_no_secret_text(self, out + err)


class PartialRotation(RealStack):
    def test_chown_failure_reports_written_but_unowned_and_does_not_recreate(self) -> None:
        host = self.applied_host()
        baseline_calls = len(host.calls)
        old_value = host.files[f"{SECRETS_DIR}/engine_api_key"]
        host.chown_failure = True
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("written but unowned", out)
        self.assertIn("sudo chown root:gideon /etc/gideon/secrets/engine_api_key", out)
        self.assertIn("sudo python3 -m gideon apply", out)
        self.assertIn("sudo python3 -m gideon secrets rotate engine_api_key", out)
        self.assertNotEqual(host.files[f"{SECRETS_DIR}/engine_api_key"], old_value)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline_calls:] if "--force-recreate" in call],
            [],
        )
        assert_no_secret_text(self, out + err)

    def test_failed_mount_recreate_requires_apply_then_a_fresh_rotation(self) -> None:
        # The connection key is the carried secret since the cutover: its value
        # reaches the frontend's rendered env file, so a rotation that dies past
        # the write leaves a pending change the next run is refused on.
        host = self.applied_host()
        api_recreate = force_recreate(API_SERVICE_NAME)
        host.commands[api_recreate] = done(api_recreate, rc=1, stderr="service failed")
        code, out, err = run_rotate(host, "gideon_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn(f"Run {logs_fix(RENDERED, API_SERVICE_NAME)},", out)
        self.assertIn("sudo python3 -m gideon apply", out)
        self.assertIn("sudo python3 -m gideon secrets rotate gideon_api_key again", out)
        self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))
        first_value = host.files[f"{SECRETS_DIR}/gideon_api_key"]

        host.calls.clear()
        host.writes.clear()
        code, out, err = run_rotate(host, "gideon_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("preconditions: refuse", out)
        self.assertIn("apply", out)
        self.assertEqual(host.writes, [])
        self.assertEqual(host.files[f"{SECRETS_DIR}/gideon_api_key"], first_value)

        host.commands[api_recreate] = done(api_recreate)
        code, out, err = run_apply_once(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("start: ok — recreated open-webui: changed rendered files", out)
        code, out, err = run_rotate(host, "gideon_api_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("rotate: ok", out)
        assert_no_secret_text(self, out + err)

    def test_failed_engine_recreate_leaves_no_pending_change_so_a_rerun_proceeds(self) -> None:
        # The engine key is carried by nothing since the cutover — its two homes
        # are the engine's and the service's Compose mounts — so a rotation that
        # dies past the write moves no rendered byte, the recreate judgment stays
        # empty, and the recovery is the re-run itself rather than an apply.
        host = self.applied_host()
        engine_recreate = force_recreate(ENGINE_SERVICE_NAME)
        host.commands[engine_recreate] = done(engine_recreate, rc=1, stderr="engine failed")
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn(f"logs {ENGINE_SERVICE_NAME}", out)
        self.assertIn("sudo python3 -m gideon secrets rotate engine_api_key again", out)
        first_value = host.files[f"{SECRETS_DIR}/engine_api_key"]

        host.commands[engine_recreate] = done(engine_recreate)
        baseline_calls = len(host.calls)
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("preconditions: ok", out)
        self.assertIn("rotate: ok", out)
        self.assertNotEqual(host.files[f"{SECRETS_DIR}/engine_api_key"], first_value)
        calls = argv_calls(host)[baseline_calls:]
        self.assertEqual(calls.count(force_recreate(ENGINE_SERVICE_NAME)), 1)
        self.assertEqual(calls.count(force_recreate(API_SERVICE_NAME)), 1)
        self.assertEqual(calls.count(force_recreate("open-webui")), 0)
        assert_no_secret_text(self, out + err)


class OtherRotations(RealStack):
    def test_qdrant_read_only_key_rotation_recreates_store_and_api(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/qdrant_read_only_api_key"
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path].strip()
        old_env = host.files[env_path]
        baseline = len(host.calls)
        baseline_writes = len(host.writes)

        code, out, err = run_rotate(host, "qdrant_read_only_api_key")

        self.assertEqual((code, err), (0, ""), out)
        new_value = host.files[path].strip()
        self.assertNotEqual(new_value, old_value)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate("qdrant"), force_recreate(API_SERVICE_NAME)],
        )
        self.assertIn("recreated qdrant, gideon-api: mount qdrant_read_only_api_key", out)
        self.assertIn("start: ok — no other rendered file or compose block changed", out)
        self.assertEqual(host.files[env_path], old_env)
        self.assertGreater(len(host.writes), baseline_writes)
        for file_path, contents in host.files.items():
            if new_value in contents:
                self.assertEqual(file_path, path)
        for command, environment in host.calls[baseline:]:
            self.assertNotIn(new_value, command)
            if environment is not None:
                self.assertNotIn(new_value, environment.values())
        for command, input_text in host.inputs[baseline:]:
            self.assertNotIn(new_value, command)
            prefix = tuple(exec_argv(RENDERED, QDRANT_SERVICE_NAME))
            if command[:len(prefix)] == prefix and "/points/count HTTP/1.0\r\n" in (input_text or ""):
                self.assertIn(f"api-key: {new_value}\r\n", input_text or "")
            else:
                self.assertNotIn(new_value, input_text or "")
        assert_no_secret_text(self, out + err, (new_value,))

    def test_opensearch_password_rotation_recreates_the_store_and_worker(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/opensearch_password"
        old_value = host.files[path]
        baseline = len(host.calls)

        code, out, err = run_rotate(host, "opensearch_password")

        self.assertEqual((code, err), (0, ""), out)
        self.assertNotEqual(host.files[path], old_value)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call],
            [force_recreate("opensearch"), force_recreate("gideon-worker")],
        )
        self.assertIn("recreated opensearch, gideon-worker: mount opensearch_password", out)
        assert_no_secret_text(self, out + err, (host.files[path].strip(),))

    def test_opensearch_reader_password_rotations_recreate_each_mounter_once(self) -> None:
        for name, reader in (
            (OPENSEARCH_METRICS_SECRET_NAME, PrometheusService.name),
            (OPENSEARCH_TURN_SECRET_NAME, API_SERVICE_NAME),
        ):
            with self.subTest(secret=name):
                host = self.applied_host()
                path = f"{SECRETS_DIR}/{name}"
                old_value = host.files[path]
                baseline = len(host.calls)
                baseline_inputs = len(host.inputs)

                code, out, err = run_rotate(host, name)

                self.assertEqual((code, err), (0, ""), out)
                new_value = host.files[path].strip()
                self.assertNotEqual(new_value, old_value.strip())
                recreates = [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call]
                self.assertCountEqual(
                    recreates,
                    [force_recreate(OPENSEARCH_SERVICE_NAME), force_recreate(reader)],
                )
                self.assertIn(f": mount {name}", out)
                for file_path, contents in host.files.items():
                    if new_value in contents:
                        self.assertEqual(file_path, path)
                for command, environment in host.calls[baseline:]:
                    self.assertNotIn(new_value, command)
                    if environment is not None:
                        self.assertNotIn(new_value, environment.values())
                authinfo_inputs = []
                search_inputs = []
                curl = tuple(exec_argv(RENDERED, OPENSEARCH_SERVICE_NAME, "curl", "-s", "-S", "-K", "-"))
                for command, input_text in host.inputs[baseline_inputs:]:
                    self.assertNotIn(new_value, command)
                    if opensearch_authinfo_result(command, input_text, RENDERED) is not None:
                        authinfo_inputs.append(input_text)
                    elif command == curl and 'request = "POST"' in (input_text or "") and '/_search"' in (input_text or ""):
                        search_inputs.append(input_text)
                    else:
                        self.assertNotIn(new_value, input_text or "")
                self.assertEqual(len(authinfo_inputs), 1)
                self.assertEqual(len(search_inputs), sum(row.state == "live" for row in host.matters_rows.values()))
                if name == OPENSEARCH_TURN_SECRET_NAME:
                    for request in authinfo_inputs + search_inputs:
                        self.assertIn(new_value, request or "")
                else:
                    for request in authinfo_inputs + search_inputs:
                        self.assertNotIn(new_value, request or "")
                assert_no_secret_text(self, out + err, (new_value,))

    def test_opensearch_key_rotation_reissues_certificate_and_recreates_once(self) -> None:
        host = self.applied_host()
        key = f"{SECRETS_DIR}/opensearch_transport_key"
        cert = f"{SECRETS_DIR}/opensearch_transport_cert"
        old_public = host.public_keys.get(key)
        baseline = len(host.calls)

        code, out, err = run_rotate(host, "opensearch_transport_key")

        self.assertEqual((code, err), (0, ""), out)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(sum(call[:2] == ("openssl", "genpkey") for call in calls), 1)
        self.assertEqual(sum(call[:2] == ("openssl", "req") for call in calls), 1)
        self.assertEqual(host.public_keys[key], host.public_keys[cert])
        self.assertNotEqual(host.public_keys[key], old_public)
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate("opensearch")],
        )
        self.assertIn("recreated opensearch: mount opensearch_transport_key", out)
        assert_no_secret_text(self, out + err)

    def test_opensearch_certificate_rotation_recreates_opensearch_alone(self) -> None:
        host = self.applied_host()
        key = f"{SECRETS_DIR}/opensearch_transport_key"
        cert = f"{SECRETS_DIR}/opensearch_transport_cert"
        old_key = host.files[key]
        baseline = len(host.calls)

        code, out, err = run_rotate(host, "opensearch_transport_cert")

        self.assertEqual((code, err), (0, ""), out)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(sum(call[:2] == ("openssl", "genpkey") for call in calls), 0)
        self.assertEqual(sum(call[:2] == ("openssl", "req") for call in calls), 1)
        self.assertEqual(host.files[key], old_key)
        self.assertEqual(host.public_keys.get(key, PAIR_PUBLIC_TEXT), host.public_keys[cert])
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate("opensearch")],
        )
        self.assertIn("recreated opensearch: mount opensearch_transport_cert", out)
        assert_no_secret_text(self, out + err)

    def test_qdrant_key_rotation_recreates_qdrant_and_worker_then_frontend(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/qdrant_api_key"
        env_path = f"{RENDERED}/open-webui/env"
        old_value = host.files[path]
        old_env = host.files[env_path]
        baseline = len(host.calls)

        code, out, err = run_rotate(host, "qdrant_api_key")

        self.assertEqual((code, err), (0, ""), out)
        self.assertNotEqual(host.files[path], old_value)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(
            [call for call in calls if "--force-recreate" in call],
            [force_recreate("qdrant"), force_recreate("gideon-worker"), force_recreate("open-webui")],
        )
        self.assertIn("recreated qdrant, gideon-worker: mount qdrant_api_key", out)
        self.assertIn("start: ok — recreated open-webui: changed rendered files", out)
        new_value = host.files[path].strip()
        env_text = host.files[env_path]
        self.assertNotEqual(env_text, old_env)
        token = next(
            line.removeprefix("QDRANT_API_KEY=") for line in env_text.splitlines() if line.startswith("QDRANT_API_KEY=")
        )
        assert_read_token(self, token, new_value, OWUI_COLLECTION_NAMES)
        for file_path, contents in host.files.items():
            if new_value in contents:
                self.assertEqual(file_path, path)
            if token in contents:
                self.assertEqual(file_path, env_path)
        for command, environment in host.calls[baseline:]:
            self.assertNotIn(new_value, command)
            self.assertNotIn(token, command)
            if environment is not None:
                self.assertNotIn(new_value, environment.values())
                self.assertNotIn(token, environment.values())
        for command, input_text in host.inputs[baseline:]:
            self.assertNotIn(new_value, command)
            self.assertNotIn(token, command)
            prefix = tuple(exec_argv(RENDERED, QDRANT_SERVICE_NAME))
            if command[:len(prefix)] == prefix and "/points/count HTTP/1.0\r\n" not in (input_text or ""):
                self.assertIn(f"api-key: {new_value}\r\n", input_text or "")
            else:
                self.assertNotIn(new_value, input_text or "")
            self.assertNotIn(token, input_text or "")
        assert_no_secret_text(self, out + err, (new_value, token))

    def test_session_key_recreates_frontend_by_mount_and_converge_recreates_nothing(self) -> None:
        host = self.applied_host()
        baseline = len(host.calls)
        code, out, err = run_rotate(host, "webui_secret_key")
        self.assertEqual((code, err), (0, ""), out)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(calls.count(force_recreate("open-webui")), 1)
        self.assertIn("recreated open-webui: mount webui_secret_key", out)
        self.assertIn("recreate: ok — no store-tier rendered file or compose block changed", out)
        self.assertIn("start: ok — no other rendered file or compose block changed", out)
        assert_no_secret_text(self, out + err)

    def test_searxng_key_is_recreated_by_the_converge_and_skips_when_search_is_off(self) -> None:
        host = self.applied_host()
        baseline = len(host.calls)
        code, out, err = run_rotate(host, "searxng_secret_key")
        self.assertEqual((code, err), (0, ""), out)
        calls = argv_calls(host)[baseline:]
        self.assertEqual(calls.count(force_recreate("searxng")), 1)
        self.assertNotIn("mount searxng_secret_key", out)
        self.assertIn("start: ok — recreated searxng: changed rendered files", out)
        assert_no_secret_text(self, out + err)

        off = self.applied_host(SECOND)
        baseline_writes = len(off.writes)
        baseline_calls = len(off.calls)
        code, out, err = run_rotate(off, "searxng_secret_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("no service on this host consumes searxng_secret_key", out)
        self.assertEqual(len(off.writes), baseline_writes)
        self.assertEqual(argv_calls(off)[baseline_calls:].count(force_recreate("searxng")), 0)
        self.assertEqual(off.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))
        assert_no_secret_text(self, out + err)

    def test_minted_key_is_removed_and_reminted_without_recreating_a_service(self) -> None:
        host = self.applied_host()
        path = f"{SECRETS_DIR}/gideon_admin_api_key"
        self.assertIn(path, host.files)
        baseline = len(host.calls)
        code, out, err = run_rotate(host, "gideon_admin_api_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("file removed", out)
        self.assertIn("apply-manifest: ok — minted secrets: gideon_admin_api_key", out)
        self.assertIn(path, host.files)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline:] if "--force-recreate" in call], []
        )
        code, out, err = run_rotate(host, "gideon_admin_api_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("apply-manifest: ok — minted secrets: gideon_admin_api_key", out)
        self.assertIn(path, host.files)
        assert_no_secret_text(self, out + err)

    def test_no_gpu_engine_key_is_a_no_write_skip(self) -> None:
        host = self.new_host()
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        host.commands[PS] = done(
            PS,
            stdout=running_rows(render_inputs=inputs(EXAMPLE, no_gpu=True)),
        )
        code, _out, err = run_apply_once(host)
        self.assertEqual((code, err), (0, ""))
        baseline_writes = len(host.writes)
        baseline_calls = len(host.calls)
        code, out, err = run_rotate(host, "engine_api_key")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("no service on this host consumes engine_api_key", out)
        self.assertEqual(len(host.writes), baseline_writes)
        self.assertEqual(
            [call for call in argv_calls(host)[baseline_calls:] if "--force-recreate" in call], []
        )
        assert_no_secret_text(self, out + err)
