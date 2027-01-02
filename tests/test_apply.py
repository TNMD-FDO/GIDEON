"""Apply contracts: stage order, the recreate rule, digest checks, and verification."""

import argparse
import contextlib
import io
import json
import math
import os
import shlex
import ssl
import stat as stat_module
import subprocess
import sys
import unittest
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import test_corpus_coverage
import yaml  # type: ignore[import-untyped]
from derivedstores_fake import (
    LayoutStores,
    matters_record_result,
    opensearch_authinfo_result,
)
from forms_harness import COMMAND_PREFIXES, assert_logs_fix, command_form
from test_announcements import site_with_kept_turns, window_query_argv
from test_imagestore import image_listing
from test_index_record import row_for
from test_owui import banner_row, live_model_actions
from test_pgbackrest import info_json
from test_render import artifact_source_files, declared_source_files, inputs
from test_secrets import answer_pair_command
from test_servedpins import (
    INVALID_LOCK_TEXT,
    LOCK_NAME,
    LOCK_PRIVATE_VALUE,
    MODELS_LOCK_TEXT,
    lock_with_altered_generator,
)
from test_style import FakeTerminal, Screen, drawn_output, strip_sgr, terminal_output
from test_tls import ADDRESS, address_connection
from test_windowrecord import END, EVENT, KEY, START, reply

from gideon.host import (
    announcements,
    announcesync,
    backuplock,
    derivedstores,
    egress,
    grafana,
    imagestore,
    keptturns,
    nogpu,
    owui,
    owuiowner,
    pgbackrest,
    report,
    secrets,
    servedpins,
    stack,
    stores,
    style,
    tls,
    weights,
    worker,
)
from gideon.host import apply as apply_module
from gideon.host.apply import (
    _VERIFY_ATTEMPTS,
    _VERIFY_SLEEP_SECONDS,
    PRINT_ONCE_LINE,
    STORE_TIER_WAIT_SECONDS,
    PullModels,
    preconditions,
    run_apply,
    wait_for_store_tier,
)
from gideon.host.corpus import coverage, lockfile, record
from gideon.host.cotenants import network_ps_argv
from gideon.host.egress import EgressAllowlist, load_egress_allowlist
from gideon.host.images import BuiltImagePin, load_image_lock, parse_registry
from gideon.host.index import matters
from gideon.host.index.record import GenerationRow
from gideon.host.models import (
    MODELS_LOCK_FIX,
    CandidatePin,
    HardwareProfile,
    UnservedPin,
    load_models_lock,
    load_models_lock_text,
)
from gideon.host.owui import Response
from gideon.host.render import ARTIFACTS, RenderInputs
from gideon.host.render.command import run_render
from gideon.host.render.compose import (
    NETWORK_NAME,
    TURN_PATH_SERVICES,
    network_members,
    network_name,
    service_blocks,
    service_names,
)
from gideon.host.render.engine import (
    ENGINE_READY_SECONDS,
    ENGINE_SERVICE_NAME,
    INTEGRATION_NETWORK_NAME,
)
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.opensearch import (
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.render.owui import (
    BANNER_TIMESTAMP,
    BANNERS_ROUTE,
    GENERAL_MODEL_ID,
    LEGAL_COPY_ID,
    LEGAL_PIPE_ID,
)
from gideon.host.render.pgbackrest import (
    REPOSITORY_CIPHER,
    REPOSITORY_PASSPHRASE_ENV,
    REPOSITORY_PASSPHRASE_NAME,
    REPOSITORY_PATH,
)
from gideon.host.render.services import all_service_names, store_services
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.site import SiteConfig, load_site
from gideon.host.stack import compose_argv, exec_argv
from gideon.host.sysio import Command, Host, PathLike
from gideon.host.tls import CA_PATH, CERT_PATH

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
_EXAMPLE_INPUTS = inputs(EXAMPLE)
# Every template the artifact registry declares, so a new artifact never
# leaves this module's fake checkout behind.
TEMPLATE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
)
SITE = "/etc/gideon/site.yaml"
RENDERED = "/etc/gideon/rendered"
_INSTALL_LOCK = str(servedpins.INSTALL_HOME / LOCK_NAME)
_VERIFY_READY_ROW = "verify: ok — Compose services are running, ingress is verified, and Open WebUI and Grafana are ready"
_VERIFY_GENERAL_ROW = f"{_VERIFY_READY_ROW}, {GENERAL_MODEL_ID} appeared in the Open WebUI live model listing on reading 1"
# The fakes answer for whatever the committed lock pins, so a pin-watch bump
# never breaks these contracts: the digests are the lock's, not the test's.
_COMMITTED_LOCK = load_image_lock(ROOT / "images.lock").lock
assert _COMMITTED_LOCK is not None, "the committed images.lock must load"
_DIGESTS = {pin.name: pin.digest for pin in _COMMITTED_LOCK.images}
CADDY_DIGEST = _DIGESTS["caddy"]
OPEN_WEBUI_DIGEST = _DIGESTS["open-webui"]
POSTGRES_DIGEST = _DIGESTS["postgres"]
PUBLIC_REF = f"ghcr.io/tnmd-fdo/caddy@{CADDY_DIGEST}"
LOOPBACK_REF = f"127.0.0.1:5000/caddy@{CADDY_DIGEST}"
SMI = ("nvidia-smi", "-L")
SERVICE_GROUP = ("getent", "group", "gideon")
VERSION = ("docker", "compose", "version")
PULL = tuple(compose_argv(RENDERED, "pull"))
RECREATE_CADDY = tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "caddy"))
RECREATE_POSTGRES = tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "postgres"))
RECREATE_OPEN_WEBUI = tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "open-webui"))
STORE_UP = tuple(compose_argv(RENDERED, "up", "-d", *store_services()))
UP = tuple(compose_argv(RENDERED, "up", "-d", "--remove-orphans"))
PS = tuple(compose_argv(RENDERED, "ps", "--all", "--format", "json"))
INTEGRATION_READ = network_ps_argv(network_name(INTEGRATION_NETWORK_NAME))
PROJECT_READ = network_ps_argv(network_name(NETWORK_NAME))
INTEGRATION_STOP = tuple(compose_argv(RENDERED, "stop", ENGINE_SERVICE_NAME))
PROJECT_MEMBERS = network_members(_EXAMPLE_INPUTS, NETWORK_NAME)
PROJECT_STOP = tuple(compose_argv(RENDERED, "stop", *PROJECT_MEMBERS))
PSQL_POSTGRES_QUERY = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "postgres", "-tA", "-f", "-"))
PSQL_POSTGRES_STATEMENT = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-f", "-"))
PSQL_SUPERUSER_GIDEON_STATEMENT = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "-f", "-"))
PSQL_SUPERUSER_OWUI_STATEMENT = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "openwebui", "-v", "ON_ERROR_STOP=1", "-f", "-"))
PSQL_SUPERUSER_OWUI_QUERY = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "openwebui", "-tA", "-v", "ON_ERROR_STOP=1", "-f", "-"))
PSQL_GIDEON_QUERY = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "gideon", "-d", "gideon", "-tA", "-f", "-"))
PSQL_GIDEON_STATEMENT = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "gideon", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "-f", "-"))
PSQL_MIGRATION = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "gideon", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-"))
PSQL_WINDOW_QUERY = window_query_argv(RENDERED)
PSQL_KEEPING = tuple(keptturns.psql_argv(
    RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
))
SYNC_EVENTS = [("take", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path), ("release", backuplock.ANNOUNCEMENTS_SYNC_LOCK.path)]
PSQL_CORPUS_QUERY = tuple(worker.psql_argv(RENDERED))
PG_UID = tuple(exec_argv(RENDERED, "postgres", "id", "-u", "postgres"))
PG_GID = tuple(exec_argv(RENDERED, "postgres", "id", "-g", "postgres"))
PG_STANZA_CREATE = tuple(pgbackrest.exec_argv(RENDERED, "stanza-create"))
PG_CHECK = tuple(pgbackrest.exec_argv(RENDERED, "check"))
PG_ARCHIVE_HISTORY = tuple(pgbackrest.archive_history_argv(RENDERED))
PG_INFO = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
SYSTEMCTL_RELOAD = ("systemctl", "daemon-reload")
SYSTEMCTL_LINK_SERVICE = ("systemctl", "link", f"{RENDERED}/systemd/gideon-users-reconcile.service")
SYSTEMCTL_ENABLE = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-users-reconcile.timer")
SYSTEMCTL_ACTIVE = ("systemctl", "is-active", "gideon-users-reconcile.timer")
SYSTEMCTL_LINK_BACKUP = ("systemctl", "link", f"{RENDERED}/systemd/gideon-backup.service")
SYSTEMCTL_ENABLE_BACKUP = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-backup.timer")
SYSTEMCTL_ACTIVE_BACKUP = ("systemctl", "is-active", "gideon-backup.timer")
SYSTEMCTL_LINK_DRILL = ("systemctl", "link", f"{RENDERED}/systemd/gideon-backup-drill.service")
SYSTEMCTL_ENABLE_DRILL = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-backup-drill.timer")
SYSTEMCTL_ACTIVE_DRILL = ("systemctl", "is-active", "gideon-backup-drill.timer")
SYSTEMCTL_LINK_DRILL_RETRY = ("systemctl", "link", f"{RENDERED}/systemd/gideon-backup-drill-retry.service")
SYSTEMCTL_ENABLE_DRILL_RETRY = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-backup-drill-retry.timer")
SYSTEMCTL_ACTIVE_DRILL_RETRY = ("systemctl", "is-active", "gideon-backup-drill-retry.timer")
SYSTEMCTL_LINK_VERIFY = ("systemctl", "link", f"{RENDERED}/systemd/gideon-backup-verify.service")
SYSTEMCTL_ENABLE_VERIFY = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-backup-verify.timer")
SYSTEMCTL_ACTIVE_VERIFY = ("systemctl", "is-active", "gideon-backup-verify.timer")
SYSTEMCTL_LINK_NIGHTLY = ("systemctl", "link", f"{RENDERED}/systemd/gideon-eval-nightly.service")
SYSTEMCTL_ENABLE_NIGHTLY = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-eval-nightly.timer")
SYSTEMCTL_ACTIVE_NIGHTLY = ("systemctl", "is-active", "gideon-eval-nightly.timer")
SYSTEMCTL_LINK_WEEKLY = ("systemctl", "link", f"{RENDERED}/systemd/gideon-eval-weekly.service")
SYSTEMCTL_ENABLE_WEEKLY = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-eval-weekly.timer")
SYSTEMCTL_ACTIVE_WEEKLY = ("systemctl", "is-active", "gideon-eval-weekly.timer")
SYSTEMCTL_LINK_PROPOSALS = ("systemctl", "link", f"{RENDERED}/systemd/gideon-proposals-tally.service")
SYSTEMCTL_ENABLE_PROPOSALS = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-proposals-tally.timer")
SYSTEMCTL_ACTIVE_PROPOSALS = ("systemctl", "is-active", "gideon-proposals-tally.timer")
SYSTEMCTL_LINK_UPSTREAM_WATCH = ("systemctl", "link", f"{RENDERED}/systemd/gideon-upstream-watch.service")
SYSTEMCTL_ENABLE_UPSTREAM_WATCH = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-upstream-watch.timer")
SYSTEMCTL_ACTIVE_UPSTREAM_WATCH = ("systemctl", "is-active", "gideon-upstream-watch.timer")
SYSTEMCTL_LINK_RETENTION_SWEEP = ("systemctl", "link", f"{RENDERED}/systemd/gideon-retention-sweep.service")
SYSTEMCTL_ENABLE_RETENTION_SWEEP = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-retention-sweep.timer")
SYSTEMCTL_ACTIVE_RETENTION_SWEEP = ("systemctl", "is-active", "gideon-retention-sweep.timer")
SYSTEMCTL_LINK_ANNOUNCEMENTS_SYNC = ("systemctl", "link", f"{RENDERED}/systemd/gideon-announcements-sync.service")
SYSTEMCTL_ENABLE_ANNOUNCEMENTS_SYNC = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-announcements-sync.timer")
SYSTEMCTL_ACTIVE_ANNOUNCEMENTS_SYNC = ("systemctl", "is-active", "gideon-announcements-sync.timer")
SYSTEMCTL_LINK_ATTENTION_COUNT = ("systemctl", "link", f"{RENDERED}/systemd/gideon-attention-count.service")
SYSTEMCTL_ENABLE_ATTENTION_COUNT = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-attention-count.timer")
SYSTEMCTL_ACTIVE_ATTENTION_COUNT = ("systemctl", "is-active", "gideon-attention-count.timer")
SYSTEMCTL_LINK_MATTERS_SWITCH = ("systemctl", "link", f"{RENDERED}/systemd/gideon-matters-switch.service")
SYSTEMCTL_ENABLE_MATTERS_SWITCH = ("systemctl", "enable", "--now", f"{RENDERED}/systemd/gideon-matters-switch.timer")
SYSTEMCTL_ACTIVE_MATTERS_SWITCH = ("systemctl", "is-active", "gideon-matters-switch.timer")
TIMER_STARTS = (
    (SYSTEMCTL_ENABLE, SYSTEMCTL_ACTIVE),
    (SYSTEMCTL_ENABLE_BACKUP, SYSTEMCTL_ACTIVE_BACKUP),
    (SYSTEMCTL_ENABLE_DRILL, SYSTEMCTL_ACTIVE_DRILL),
    (SYSTEMCTL_ENABLE_DRILL_RETRY, SYSTEMCTL_ACTIVE_DRILL_RETRY),
    (SYSTEMCTL_ENABLE_VERIFY, SYSTEMCTL_ACTIVE_VERIFY),
    (SYSTEMCTL_ENABLE_NIGHTLY, SYSTEMCTL_ACTIVE_NIGHTLY),
    (SYSTEMCTL_ENABLE_WEEKLY, SYSTEMCTL_ACTIVE_WEEKLY),
    (SYSTEMCTL_ENABLE_PROPOSALS, SYSTEMCTL_ACTIVE_PROPOSALS),
    (SYSTEMCTL_ENABLE_UPSTREAM_WATCH, SYSTEMCTL_ACTIVE_UPSTREAM_WATCH),
    (SYSTEMCTL_ENABLE_RETENTION_SWEEP, SYSTEMCTL_ACTIVE_RETENTION_SWEEP),
    (SYSTEMCTL_ENABLE_ANNOUNCEMENTS_SYNC, SYSTEMCTL_ACTIVE_ANNOUNCEMENTS_SYNC),
    (SYSTEMCTL_ENABLE_ATTENTION_COUNT, SYSTEMCTL_ACTIVE_ATTENTION_COUNT),
    (SYSTEMCTL_ENABLE_MATTERS_SWITCH, SYSTEMCTL_ACTIVE_MATTERS_SWITCH),
)


def timer_show(unit: str) -> tuple[str, ...]:
    return ("systemctl", "show", "--property=ActiveState,UnitFileState,InactiveEnterTimestamp", unit)


CERT = CERT_PATH
HANDSHAKE = ("openssl", "s_client", "-connect", "127.0.0.1:443", "-servername", "gideon.example.org", "-verify_hostname", "gideon.example.org", "-CAfile", CA_PATH, "-verify_return_error")
SERVED_FP = ("openssl", "x509", "-noout", "-fingerprint", "-sha256")
PLACED_FP = ("openssl", "x509", "-in", CERT, "-noout", "-fingerprint", "-sha256")
LEAF = "-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----\n"
FINGERPRINT = "sha256 Fingerprint=81:2C:7A:46:FB:2D:27:AA\n"

Outcome = subprocess.CompletedProcess[str] | list[subprocess.CompletedProcess[str]]


def done(argv: tuple[str, ...], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), rc, stdout, stderr)


def healthy_ingress() -> dict[tuple[str, ...], Outcome]:
    return {
        HANDSHAKE: done(HANDSHAKE, stdout=f"CONNECTED\n{LEAF}---\nVerify return code: 0 (ok)\n"),
        SERVED_FP: done(SERVED_FP, stdout=FINGERPRINT),
        PLACED_FP: done(PLACED_FP, stdout=FINGERPRINT),
    }


def address_check_argv(address: str) -> tuple[str, ...]:
    return ("openssl", "x509", "-in", CERT, "-noout", "-checkip", address)


def healthy_address_commands(address: str) -> dict[tuple[str, ...], Outcome]:
    check = address_check_argv(address)
    handshake = (
        "openssl", "s_client", "-connect", "127.0.0.1:443", "-noservername",
        "-verify_ip", address, "-CAfile", CA_PATH, "-verify_return_error",
    )
    return {
        check: done(check, stdout=f"IP {address} does match certificate\n"),
        handshake: done(handshake, stdout=f"CONNECTED\n{LEAF}---\n"),
    }


@contextlib.contextmanager
def address_origin_response() -> Iterator[Mock]:
    connection = address_connection()
    with (
        patch.object(tls.ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
        patch.object(tls, "SniHTTPSConnection", return_value=connection),
    ):
        yield connection


def manifest_inspect(ref: str, *, insecure: bool) -> tuple[str, ...]:
    return ("docker", "manifest", "inspect", *(("--insecure",) if insecure else ()), ref)


def image_inspect(ref: str) -> tuple[str, ...]:
    return ("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref)


def ps_rows(*rows: Mapping[str, str]) -> str:
    return "\n".join(json.dumps(row) for row in rows) + "\n"


def running_rows(
    *,
    render_inputs: RenderInputs = _EXAMPLE_INPUTS,
    omit: frozenset[str] = frozenset(),
    states: Mapping[str, str] | None = None,
) -> str:
    """Every service the host renders running, healthy where its block has a healthcheck; *states* overrides a service's State."""

    states = states or {}
    rows = []
    for service, block in service_blocks(render_inputs).items():
        if service in omit:
            continue
        assert isinstance(block, Mapping)
        state = states.get(service, "running")
        health = "healthy" if state == "running" and "healthcheck" in block else ""
        rows.append({"Service": service, "State": state, "Health": health})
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
        self.model_listings: list[tuple[str, ...]] = []
        self.listed_model_ids: list[tuple[object, ...]] = []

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
                return Response(
                    200,
                    [{"id": user_id} for user_id in group["user_ids"]],
                )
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
            identifier = unquote(parts[5])
            function = next((item for item in self.functions if item.get("id") == identifier), None)
            if len(parts) == 7 and parts[6] == "valves":
                return Response(200, (function or {}).get("valves") or {})
            return Response(200, function)
        # `/list` returns preset rows while `/base` returns base-model rows.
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
        if route == "/api/models" and method == "GET":
            # Keep the final scripted listing for subsequent requests.
            models = self.models
            if self.model_listings:
                ids = self.model_listings.pop(0) if len(self.model_listings) > 1 else self.model_listings[0]
                models = [model for model in models if model["id"] in ids]
            self.listed_model_ids.append(tuple(model["id"] for model in models))
            return Response(
                200,
                {
                    "data": [
                        {
                            "id": model["id"],
                            "info": {key: value for key, value in model.items() if key != "params"},
                            "actions": live_model_actions(model, self.functions),
                        }
                        for model in models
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
        self.status = 200
        self.credential: tuple[str, str] | None = None
        self.calls: list[tuple[str, str]] = []

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> grafana.Response:
        del body, headers
        self.calls.append((method, path))
        return grafana.Response(self.status, {"database": "ok"})


def lock_stat(locks: Mapping[str, str], path: str) -> os.stat_result:
    """Supply the same lock inode as the fake kernel lock table."""

    inode = tuple(locks).index(path) + 1
    return os.stat_result((stat_module.S_IFREG | 0o600, inode, 0, 1, 0, 0, 0, 0, 0, 0))


def lock_table(locks: Mapping[str, str]) -> str:
    """List the flocks the fake host currently holds."""

    return "\n".join(f"{inode}: FLOCK ADVISORY WRITE 1 00:00:{inode} 0 EOF" for inode, _ in enumerate(locks, 1))


class ApplyHost:
    """Commands map argv → outcome (or a queue); files is the rendered filesystem plus inputs."""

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
        self.keeping_writes: list[str] = []
        self.keeping_rows: list[str] = []
        self.run_errors: set[tuple[str, ...]] = set()
        self.inputs: list[tuple[tuple[str, ...], str | None]] = []
        self.timeouts: list[tuple[tuple[str, ...], float | None]] = []
        self.writes: list[str] = []
        self.write_modes: dict[str, int] = {}
        self.mkdir_calls: list[tuple[str, int, bool, bool]] = []
        self.chmod_calls: list[tuple[str, int]] = []
        self.chown_calls: list[tuple[str, int, int]] = []
        self.pull_calls: list[tuple[SiteConfig, HardwareProfile, EgressAllowlist]] = []
        self.public_keys: dict[str, str] = {}
        self.lock_holder = lock_holder
        self.lock_error = lock_error
        self.locks: dict[str, str] = {}
        self.lock_records: list[str] = []
        self.lock_log: list[tuple[str, str]] = []
        self.frontend = FakeFrontend()
        self.grafana = FakeGrafanaClient()
        self.turn_reader_authorized = True
        self.matters_rows: dict[str, GenerationRow] = {}
        self.generation_locks: list[set[str]] = []
        self.coverage_error: subprocess.CompletedProcess[str] | None = None
        self.matters_stores = LayoutStores()

    def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        del check, cwd
        command = tuple(argv)
        self.calls.append((command, env))
        self.inputs.append((command, input))
        self.timeouts.append((command, timeout))
        if command == PSQL_KEEPING and command not in self.commands and command not in self.run_errors:
            state = "on" if "SELECT 'on'," in (input or "") else "off"
            self.keeping_writes.append(state)
            change = "unchanged"
            if self.keeping_rows[-1:] != [state]:
                self.keeping_rows.append(state)
                change = "written"
            stamp = "1234\n" if state == "on" else ""
            return done(command, stdout=f"{change}\n{stamp}")
        if command in self.run_errors:
            raise OSError("fixture Docker read failure")
        if command and command[0] in {"openssl", "mv"}:
            answered = answer_pair_command(command, self.files, self.public_keys)
            if answered is not None:
                return answered
        if (
            self.coverage_error is not None and command == PSQL_CORPUS_QUERY
            and "FROM public.index_generations AS generation" in (input or "")
            and backuplock.MODEL_RECORDS_LOCK.path in self.locks
        ):
            return self.coverage_error
        generation_reply = matters_record_result(
            command, input, RENDERED, rows=self.matters_rows, events=self.matters_stores.events,
        )
        if generation_reply is not None:
            self.generation_locks.append(set(self.locks))
            return generation_reply
        if command == PSQL_SUPERUSER_OWUI_QUERY and "pg_terminate_backend" in (input or ""):
            return done(command, stdout="0\n0\n")
        if command == PSQL_SUPERUSER_OWUI_STATEMENT and input == stores._owner_revoke_sql():
            return done(command)
        outcome = self.commands.get(command)
        if isinstance(outcome, list):
            return outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if outcome is None:
            outcome = opensearch_authinfo_result(
                command, input, RENDERED, authorized=self.turn_reader_authorized,
            )
        if outcome is None:
            outcome = self.matters_stores.result(command, input, RENDERED, files=self.files)
        if outcome is None:
            return subprocess.CompletedProcess(list(command), 127, "", "")
        return outcome

    def _is_dir(self, key: str) -> bool:
        return any(name.startswith(key.rstrip("/") + "/") for name in self.files)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        if key == backuplock.LOCK_TABLE:
            return lock_table(self.locks)
        if key in self.locks:
            return self.locks[key]
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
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
        return sorted({name[len(key):].split("/", 1)[0] for name in self.files if name.startswith(key)})

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        self.files.pop(os.fspath(path), None)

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
        self.chmod_calls.append((os.fspath(path), mode))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chown_calls.append((os.fspath(path), uid, gid))

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        self.mkdir_calls.append((os.fspath(path), mode, parents, exist_ok))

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
        _INSTALL_LOCK: MODELS_LOCK_TEXT,
        str(ROOT / "config/egress.yaml"): (ROOT / "config/egress.yaml").read_text(),
        str(ROOT / "courts.yaml"): (ROOT / "courts.yaml").read_text(),
        str(ROOT / "corpus/lockfiles/README.md"): (ROOT / "corpus/lockfiles/README.md").read_text(),
        **{
            str(ROOT / "compose" / path): (ROOT / "compose" / path).read_text()
            for path in TEMPLATE_PATHS
        },
        **artifact_source_files(),
        str(ROOT / "migrations" / "0001_audit_log.sql"): (ROOT / "migrations" / "0001_audit_log.sql").read_text(),
        SITE: site.read_text(),
        **declared_source_files(),
        CERT: "cert",
        "/etc/gideon/secrets/tls_key": "<never read>",
        "/etc/gideon/secrets/ldap_bind_password": "bind-password",
        "/etc/gideon/secrets/postgres_openwebui_password": "postgres-openwebui-password",
        "/etc/gideon/secrets/gideon_admin_password": "gideon-admin-password",
        "/etc/gideon/secrets/grafana_admin_password": "grafana-admin-password",
        "/etc/gideon/ca.pem": "ca",
    }
    site_result = load_site(site)
    assert site_result.config is not None
    if site_result.config.alerts.smtp.user:
        files["/etc/gideon/secrets/smtp_password"] = "smtp-password"
    return files


def healthy_commands(
    ref: str = PUBLIC_REF,
    *,
    insecure: bool = False,
    render_inputs: RenderInputs = _EXAMPLE_INPUTS,
) -> dict[tuple[str, ...], Outcome]:
    smi = "GPU 0: X (UUID: GPU-aaaa)\nGPU 1: X (UUID: GPU-bbbb)\n"
    commands: dict[tuple[str, ...], Outcome] = {
        SMI: done(SMI, stdout=smi),
        SERVICE_GROUP: done(SERVICE_GROUP, stdout="gideon:x:4242:\n"),
        VERSION: done(VERSION, stdout="Docker Compose version v5.5.0\n"),
        PULL: done(PULL),
        RECREATE_CADDY: done(RECREATE_CADDY),
        RECREATE_POSTGRES: done(RECREATE_POSTGRES),
        RECREATE_OPEN_WEBUI: done(RECREATE_OPEN_WEBUI),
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
        INTEGRATION_READ: done(INTEGRATION_READ),
        PROJECT_READ: done(PROJECT_READ),
        INTEGRATION_STOP: done(INTEGRATION_STOP),
        PROJECT_STOP: done(PROJECT_STOP),
        **healthy_ingress(),
    }
    if render_inputs.site.https_address:
        commands.update(healthy_address_commands(render_inputs.site.https_address))
    for _, active in TIMER_STARTS:
        show = timer_show(active[-1])
        commands[show] = done(
            show, stdout="ActiveState=active\nUnitFileState=enabled\nInactiveEnterTimestamp=\n"
        )
    # Both tiers' force-recreate commands need answers on every host, so the
    # fake covers every definition, including ones that do not apply here.
    for service in all_service_names():
        recreate = tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", service))
        commands.setdefault(recreate, done(recreate))
    # Every committed pin answers the registry and pull stages — derived from
    # the lock, so a new pin never moves this table.
    references = tuple(
        ref.replace("/caddy@", f"/{name}@").replace(CADDY_DIGEST, digest)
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


def apply(
    host: ApplyHost,
    pull_models: PullModels | None = None,
    *,
    egress_path: PathLike | None = None,
    models_path: PathLike | None = None,
    sleep_calls: list[float] | None = None,
    on_sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    now: datetime | None = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    elapsed = 0.0

    def fake_pull(
        _io: Host,
        site: SiteConfig,
        profile: HardwareProfile,
        allowlist: EgressAllowlist,
        *,
        candidates: tuple[CandidatePin, ...],
        unserved: tuple[UnservedPin, ...],
        candidate: CandidatePin | None = None,
    ) -> weights.PullOutcome:
        del candidates, candidate
        host.pull_calls.append((site, profile, allowlist))
        models = tuple(
            weights.ModelOutcome(
                model.role,
                "present",
                tuple(
                    weights.FileOutcome(file.path, "verified", file.size)
                    for file in model.files
                ),
            )
            for model in profile.models
        )
        return weights.PullOutcome(models, (), True)

    def client_factory(**credentials: str | None) -> FakeClient:
        return FakeClient(host.frontend, **credentials)

    def grafana_client_factory(
        *, credential: tuple[str, str] | None = None
    ) -> FakeGrafanaClient:
        host.grafana.credential = credential
        return host.grafana

    def fake_sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds
        if sleep_calls is not None:
            sleep_calls.append(seconds)
        if on_sleep is not None:
            on_sleep(seconds)

    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_apply(
            argparse.Namespace(),
            host=host,
            root=ROOT,
            egress_path=egress_path,
            models_path=models_path,
            pull_models=pull_models or fake_pull,
            sleep=fake_sleep,
            clock=clock or (lambda: elapsed),
            client_factory=client_factory,
            grafana_client_factory=grafana_client_factory,
            now=now,
        )
    return code, out.getvalue(), err.getvalue()


def apply_to_current_streams(
    host: ApplyHost, pull_models: PullModels | None = None, *, now: datetime | None = None,
) -> int:
    """Run the fake-host apply fixture with its output routed to the caller's streams."""

    stdout, stderr = sys.stdout, sys.stderr
    command = run_apply

    def forward(args: argparse.Namespace, **kwargs: Any) -> int:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            return command(args, **kwargs)

    with patch(f"{__name__}.run_apply", side_effect=forward):
        return apply(host, pull_models, now=now)[0]


def stages(out: str) -> list[str]:
    return [line.split(":")[0] for line in out.splitlines()]


def argv_calls(host: ApplyHost) -> list[tuple[str, ...]]:
    return [call[0] for call in host.calls]


class ApplyProgress(unittest.TestCase):
    def test_stage_starts_match_real_rows_and_clear_follows_a_raise(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host, now=START)[0], 0)
        for raised in (False, True):
            with self.subTest(raised=raised):
                if raised:
                    host.commands[PS] = [
                        done(PS, stdout=running_rows(states={"open-webui": "exited"})),
                        done(PS, stdout=running_rows()),
                    ]
                with report.observe_stages(lambda name: print(f"Starting {name}")):
                    code, out, err = apply(host, now=START)
                self.assertEqual((code, err), (0, ""), out)
                announced = next(line for line in out.splitlines() if line.startswith("announce:"))
                self.assertIn(" — raised " if raised else " — nothing raised", announced)
                events = []
                for line in out.splitlines():
                    if line.startswith("Starting "):
                        events.append(("start", line.removeprefix("Starting ")))
                    elif (row := report.read_row(line)) and row.kind == "stage":
                        events.append(("row", row.name))
                names = (*apply_module.STAGES, "clear") if raised else apply_module.STAGES
                self.assertEqual(events, [(event, name) for name in names for event in ("start", "row")])

    def test_styled_apply_ends_in_a_verdict_and_root_refusal_has_no_panel(self) -> None:
        holder = backuplock.Record("fixture lock holder", os.getpid() + 1, START)
        for euid, lock in ((0, None), (0, holder.to_json()), (42, None)):
            with self.subTest(euid=euid, lock=lock):
                stdout, stderr = FakeTerminal(), FakeTerminal(102)
                host = ApplyHost(healthy_commands(), base_files(), euid=euid, lock_holder=lock)
                with (
                    terminal_output(stdout, stderr),
                    style.live_run("apply", "applied", apply_module.STAGES, threaded=False) as run,
                ):
                    code = run.finish(apply_to_current_streams(host, now=START))
                screen = Screen(stdout.getvalue())
                self.assertEqual(screen.partial, "")
                if euid:
                    self.assertEqual(code, 1)
                    self.assertIn("root is required.", stderr.getvalue())
                    self.assertEqual((screen.frames, screen.lines), ([], []))
                else:
                    self.assertEqual(code, int(lock is not None))
                    self.assertTrue(screen.frames)
                    self.assertTrue(screen.lines[-1].endswith("┘"))
                    readable = " ".join(" ".join(line.strip("│ ") for line in screen.lines).split())
                    self.assertIn(f"exit {code}", readable)
                    if lock:
                        self.assertIn("× apply stopped at preconditions", readable)
                        self.assertEqual(readable.count(holder.command), 1)
                        self.assertEqual(readable.count(report.FIX_LABEL), 1)
                        self.assertIn("refused, below", readable)
                    else:
                        self.assertIn("√ applied in", readable)
                        self.assertEqual(readable.count(report.FIX_LABEL), 0)

    def test_failed_model_row_stays_whole_above_the_models_refusal_panel(self) -> None:
        problem, fix = "The fictitious model could not be read.", "Replace the example source."
        plain_rows: list[str] = []

        def failed(
            _io: Host, _site: SiteConfig, profile: HardwareProfile, _allowlist: EgressAllowlist,
            *, candidates: tuple[CandidatePin, ...], unserved: tuple[UnservedPin, ...], candidate: CandidatePin | None = None,
        ) -> weights.PullOutcome:
            outcome = weights.ModelOutcome(profile.models[0].role, "failed", (), problem=problem, fix=fix)
            row = weights.model_row(outcome)
            plain_rows.append(report.stage_line(row))
            report.print_stage(row)
            return weights.PullOutcome((outcome,), (), False, problem, fix)

        host = ApplyHost(healthy_commands(), base_files())
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with (
            terminal_output(stdout, stderr),
            style.live_run("apply", "applied", apply_module.STAGES, threaded=False) as run,
        ):
            self.assertEqual(run.finish(apply_to_current_streams(host, failed, now=START)), 1)
        screen = Screen(stdout.getvalue())
        self.assertEqual(screen.partial, "")
        top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
        above, panel = "\n".join(screen.lines[:top]), "\n".join(screen.lines[top:])
        self.assertIn(strip_sgr(drawn_output(plain_rows[0], 100)).rstrip(), above)
        self.assertIn("refused, below", above)
        self.assertIn("× apply stopped at models", panel)
        for text in (above, panel):
            self.assertEqual(text.count(problem), 1)
            self.assertEqual(text.count(f"{report.FIX_LABEL} {fix}"), 1)


class HappyPath(unittest.TestCase):
    def test_unfinished_reseed_refuses_after_the_engine_claim_and_before_convergence(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        marker = derivedstores.OPENSEARCH_RESEED_ASIDE
        host.files[os.fspath(marker / "fictitious-preserved-data")] = "fictitious contents"
        before = dict(host.files)
        listdir = host.listdir

        def read(path: PathLike) -> list[str]:
            self.assertEqual(Path(path), marker.parent)
            self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
            self.assertEqual(argv_calls(host), [VERSION])
            return listdir(path)

        with patch.object(host, "listdir", side_effect=read) as checked:
            code, out, err = apply(host)
        checked.assert_called_once_with(marker.parent)
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(stages(out), ["preconditions"])
        self.assertIn(f"preconditions: refuse — an unfinished OpenSearch reseed left {marker}", out)
        self.assertIn(f"Run {report.command('index reseed --rollback')}, then run {report.command('apply')} again.", out)
        self.assertEqual((host.files, host.writes, host.locks), (before, [], {}))
        self.assertEqual(argv_calls(host), [VERSION])
        self.assertEqual(host.lock_log, [("take", backuplock.ENGINE_LOCK.path), ("release", backuplock.ENGINE_LOCK.path)])

    def test_apply_claim_uses_command_and_clock_then_releases_last(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        instant = datetime(2026, 9, 3, 1, 0, tzinfo=UTC)

        code, out, err = apply(host, now=instant)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("preconditions: ok — Docker Compose is available; engine lock taken", out)
        self.assertEqual(
            backuplock.parse(host.lock_records[0]),
            backuplock.Record("gideon apply", os.getpid(), instant),
        )
        self.assertEqual(
            host.lock_log,
            [
                ("take", backuplock.ENGINE_LOCK.path),
                ("take", backuplock.UNAVAILABLE_LOCK.path),
                *SYNC_EVENTS,
                ("take", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MATTERS_LOCK.path),
                ("take", backuplock.MODEL_RECORDS_LOCK.path),
                ("take", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MATTERS_LOCK.path),
                ("release", backuplock.MODEL_RECORDS_LOCK.path),
                *SYNC_EVENTS,
                ("release", backuplock.UNAVAILABLE_LOCK.path),
                *SYNC_EVENTS,
                ("release", backuplock.ENGINE_LOCK.path),
            ],
        )
        self.assertEqual(host.locks, {})

    def test_apply_refuses_a_foreign_claim_after_compose_check(self) -> None:
        holder = backuplock.Record(
            "eval run fixture", os.getpid() + 1, datetime(2026, 9, 3, tzinfo=UTC)
        )
        host = ApplyHost(healthy_commands(), base_files(), lock_holder=holder.to_json())
        before_files = dict(host.files)
        slept: list[float] = []

        code, out, err = apply(host, sleep_calls=slept)

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(stages(out), ["preconditions"])
        self.assertIn(holder.command, out)
        self.assertIn(f"pid {holder.pid}", out)
        self.assertIn("ps -p", out)
        self.assertEqual(argv_calls(host), [VERSION])
        self.assertEqual(host.files, before_files)
        self.assertEqual(host.writes, [])
        # A holder past the bounded wait, as the nightly's hours are, still refuses: polled, then refused.
        self.assertEqual(sum(slept), backuplock.ENGINE_WAIT_SECONDS)
        self.assertEqual(set(slept), {backuplock.ENGINE_POLL_SECONDS})
        self.assertEqual(host.lock_log, [("take", backuplock.ENGINE_LOCK.path)] * (len(slept) + 1))

    def test_apply_waits_out_a_claim_freed_within_the_bound(self) -> None:
        """An apply started seconds after a sibling converge's take waits it out (hotfix engine-lock-bounded-wait)."""
        holder = backuplock.Record(
            "tools.cistack up", os.getpid() + 1, datetime(2026, 9, 3, tzinfo=UTC)
        )
        host = ApplyHost(healthy_commands(), base_files(), lock_holder=holder.to_json())
        slept: list[float] = []

        def release_after_two(_seconds: float) -> None:
            if len(slept) == 2:
                host.lock_holder = None

        code, out, err = apply(host, sleep_calls=slept, on_sleep=release_after_two)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("preconditions: ok — Docker Compose is available; engine lock taken", out)
        self.assertEqual(slept[:2], [backuplock.ENGINE_POLL_SECONDS] * 2)
        self.assertEqual(host.lock_log[:3], [("take", backuplock.ENGINE_LOCK.path)] * 3)
        self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))

    def test_apply_nested_claim_passes_without_releasing(self) -> None:
        holder = backuplock.Record(
            "outer command", os.getpid(), datetime(2026, 9, 3, tzinfo=UTC)
        )
        host = ApplyHost(healthy_commands(), base_files())
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("preconditions: ok — Docker Compose is available; engine lock held by this process", out)
        self.assertEqual(host.lock_log, [
            ("take", backuplock.ENGINE_LOCK.path),
            ("take", backuplock.UNAVAILABLE_LOCK.path),
            *SYNC_EVENTS,
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("take", backuplock.MODEL_RECORDS_LOCK.path),
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MODEL_RECORDS_LOCK.path),
            *SYNC_EVENTS,
            ("release", backuplock.UNAVAILABLE_LOCK.path),
            *SYNC_EVENTS,
        ])
        self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)

    def test_apply_releases_after_a_later_stage_refusal(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())

        def failed_pull(
            _io: Host,
            _site: SiteConfig,
            _profile: HardwareProfile,
            _allowlist: EgressAllowlist,
            *,
            candidates: tuple[CandidatePin, ...],
            unserved: tuple[UnservedPin, ...],
            candidate: CandidatePin | None = None,
        ) -> weights.PullOutcome:
            del candidates, candidate
            return weights.PullOutcome((), (), False, "fixture pull failure", "fixture fix")

        code, out, err = apply(host, failed_pull)

        self.assertEqual((code, err), (1, ""))
        self.assertIn("models: refuse — fixture pull failure", out)
        self.assertEqual(stages(out)[-2:], ["models", "clear"])
        self.assertEqual(host.lock_log[-4:], [
            ("release", backuplock.UNAVAILABLE_LOCK.path), *SYNC_EVENTS, ("release", backuplock.ENGINE_LOCK.path),
        ])
        self.assertEqual(host.locks, {})

    def test_first_apply_runs_every_stage_and_records_the_applied_manifest(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(
            stages(out),
            [
                "preconditions",
                "secrets",
                "render",
                "announce",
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
                "prune",
                "clear",
            ],
        )
        self.assertIn("network: ok — no network definition moved", out)
        self.assertNotIn(INTEGRATION_READ, argv_calls(host))
        self.assertNotIn(PROJECT_READ, argv_calls(host))
        self.assertIn(
            f"recreate: ok — recreated {', '.join(store_services())}: first apply", out
        )
        self.assertIn("engine_api_key", out)
        self.assertIn(SYSTEMCTL_LINK_PROPOSALS, argv_calls(host))
        self.assertIn(SYSTEMCTL_ENABLE_PROPOSALS, argv_calls(host))
        self.assertIn(SYSTEMCTL_ACTIVE_PROPOSALS, argv_calls(host))
        self.assertIn(SYSTEMCTL_LINK_UPSTREAM_WATCH, argv_calls(host))
        self.assertIn(SYSTEMCTL_ENABLE_UPSTREAM_WATCH, argv_calls(host))
        self.assertIn(SYSTEMCTL_ACTIVE_UPSTREAM_WATCH, argv_calls(host))
        calls = argv_calls(host)
        self.assertLess(calls.index(SYSTEMCTL_LINK_UPSTREAM_WATCH), calls.index(SYSTEMCTL_LINK_RETENTION_SWEEP))
        self.assertLess(calls.index(SYSTEMCTL_LINK_RETENTION_SWEEP), calls.index(SYSTEMCTL_ENABLE_RETENTION_SWEEP))
        self.assertLess(calls.index(SYSTEMCTL_ENABLE_RETENTION_SWEEP), calls.index(SYSTEMCTL_ACTIVE_RETENTION_SWEEP))
        started = ", ".join(
            service for service in service_names(_EXAMPLE_INPUTS)
            if service not in store_services()
        )
        self.assertIn(f"start: ok — recreated {started}: first apply", out)
        self.assertIn(RECREATE_CADDY, argv_calls(host))
        site_result = load_site(EXAMPLE)
        lock_result = load_models_lock(ROOT / "models.lock")
        allowlist_result = load_egress_allowlist(ROOT / "config/egress.yaml")
        assert site_result.config is not None
        assert lock_result.lock is not None
        assert allowlist_result.allowlist is not None
        expected_profile = lock_result.lock.profile(site_result.config.hardware_profile)
        assert expected_profile is not None
        self.assertEqual(host.pull_calls, [(site_result.config, expected_profile, allowlist_result.allowlist)])
        self.assertEqual(host.files[f"{RENDERED}/applied.yaml"], host.files[f"{RENDERED}/manifest.yaml"])
        self.assertLess(argv_calls(host).index(PSQL_MIGRATION), argv_calls(host).index(RECREATE_OPEN_WEBUI))
        self.assertEqual(host.writes[-1], f"{RENDERED}/applied.yaml")

    def test_second_apply_recreates_nothing(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        apply(host)
        host.calls.clear()
        code, out, _ = apply(host)
        self.assertEqual(code, 0)
        self.assertIn("recreate: ok — no store-tier rendered file or compose block changed", out)
        self.assertIn("start: ok — no other rendered file or compose block changed", out)
        self.assertNotIn(RECREATE_CADDY, argv_calls(host))
        self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))
        self.assertIn(UP, argv_calls(host))

    def test_standalone_render_between_applies_still_recreates_the_owner(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        apply(host)
        host.files[SITE] = host.files[SITE].replace("gideon.example.org", "gideon2.example.org")
        handshake2 = tuple("gideon2.example.org" if part == "gideon.example.org" else part for part in HANDSHAKE)
        host.commands[handshake2] = host.commands[HANDSHAKE]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_render(argparse.Namespace(diff=False), host=host, root=ROOT), 0)
        host.calls.clear()
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(
            "start: ok — recreated caddy, grafana, open-webui, blackbox-exporter: "
            "changed rendered files (caddy, blackbox-exporter); changed compose block "
            "(grafana, open-webui)",
            out,
        )

    def test_changed_store_compose_block_is_recreated_with_its_reason(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["services"]["postgres"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )
        host.calls.clear()
        recreate_postgres = tuple(
            compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "postgres")
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("recreate: ok — recreated postgres: changed compose block", out)
        self.assertIn(recreate_postgres, argv_calls(host))

    def test_changed_other_compose_block_is_recreated_in_start_with_its_reason(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["services"]["grafana"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )
        host.calls.clear()
        recreate_grafana = tuple(
            compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "grafana")
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("start: ok — recreated grafana: changed compose block", out)
        self.assertIn(recreate_grafana, argv_calls(host))

    def test_mapless_applied_manifest_recreates_every_service_as_blocks(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        del applied["services"]
        del applied["top_level"]
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )
        host.calls.clear()
        started = ", ".join(
            service for service in service_names(_EXAMPLE_INPUTS)
            if service not in store_services()
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"recreate: ok — recreated {', '.join(store_services())}: changed compose block",
            out,
        )
        self.assertIn(f"start: ok — recreated {started}: changed compose block", out)
        for service in service_names(_EXAMPLE_INPUTS):
            recreate = tuple(
                compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", service)
            )
            self.assertIn(recreate, argv_calls(host))

    def test_secret_entry_and_block_change_recreate_only_the_mounter(self) -> None:
        """A service selected twice is force recreated once with both reasons."""

        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["services"]["grafana"] = "0" * 64
        applied["top_level"] = "0" * 64
        applied["top_level_parts"]["secrets"]["grafana_admin_password"]["sha256"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        host.calls.clear()

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            "start: ok — recreated grafana: changed compose block (grafana); "
            "changed compose secrets (grafana)",
            out,
        )
        self.assertEqual(
            [call for call in argv_calls(host) if "--force-recreate" in call],
            [tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "grafana"))],
        )

    def test_mixed_recreate_reasons_are_grouped_in_fixed_order(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["files"]["caddy/Caddyfile"]["sha256"] = "0" * 64
        applied["services"]["open-webui"] = "0" * 64
        applied["top_level"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )
        host.calls.clear()
        started_services = tuple(
            service for service in service_names(_EXAMPLE_INPUTS)
            if service not in store_services()
        )
        started = ", ".join(started_services)

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"start: ok — recreated {started}: changed rendered files (caddy); "
            f"changed compose block (open-webui); changed compose top-level ({started})",
            out,
        )

    def test_loopback_registry_uses_insecure_manifest_inspect_and_proxy_env(self) -> None:
        host = ApplyHost(
            healthy_commands(LOOPBACK_REF, insecure=True, render_inputs=inputs(SECOND)),
            base_files(SECOND),
        )
        handshake2 = tuple("gideon.exd.example.internal" if part == "gideon.example.org" else part for part in HANDSHAKE)
        host.commands[handshake2] = host.commands[HANDSHAKE]
        with address_origin_response():
            code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        inspect = manifest_inspect(LOOPBACK_REF, insecure=True)
        env = next(call[1] for call in host.calls if call[0] == inspect)
        assert env is not None
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.exd.example.internal:3128")
        self.assertIn("127.0.0.1", env["NO_PROXY"])

    def test_bridge_registry_uses_insecure_manifest_inspect(self) -> None:
        bridge_ref = LOOPBACK_REF.replace("127.0.0.1", "192.168.122.1")
        files = base_files(SECOND)
        files[SITE] = files[SITE].replace(
            "registry: 127.0.0.1:5000", "registry: 192.168.122.1:5000"
        )
        host = ApplyHost(
            healthy_commands(bridge_ref, insecure=True, render_inputs=inputs(SECOND)), files
        )
        handshake2 = tuple(
            "gideon.exd.example.internal"
            if part == "gideon.example.org"
            else part
            for part in HANDSHAKE
        )
        host.commands[handshake2] = host.commands[HANDSHAKE]
        with address_origin_response():
            code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(manifest_inspect(bridge_ref, insecure=True), argv_calls(host))

    def test_hostname_registry_uses_tls_manifest_inspect(self) -> None:
        hostname_ref = LOOPBACK_REF.replace("127.0.0.1:5000", "registry.example:5000")
        files = base_files(SECOND)
        files[SITE] = files[SITE].replace(
            "registry: 127.0.0.1:5000", "registry: registry.example:5000"
        )
        host = ApplyHost(healthy_commands(hostname_ref, render_inputs=inputs(SECOND)), files)
        handshake2 = tuple(
            "gideon.exd.example.internal"
            if part == "gideon.example.org"
            else part
            for part in HANDSHAKE
        )
        host.commands[handshake2] = host.commands[HANDSHAKE]
        with address_origin_response():
            code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(manifest_inspect(hostname_ref, insecure=False), argv_calls(host))


class PruneStage(unittest.TestCase):
    """Apply prunes only superseded, unused lock references, after the record."""

    def setUp(self) -> None:
        target = parse_registry(_EXAMPLE_INPUTS.site.registry)
        assert target is not None
        self.target = target
        self.old_digest = "sha256:" + "e" * 64

    def row(self, name: str, digest: str) -> imagestore.ImageRow:
        return imagestore.ImageRow(
            imagestore.repository(self.target, name), None, digest, "b" * 12, "7.16GB"
        )

    def listing(
        self, host: ApplyHost, name: str, *rows: imagestore.ImageRow,
    ) -> tuple[str, ...]:
        argv = imagestore.list_argv(self.target, name)
        host.commands[argv] = done(argv, stdout=image_listing(*rows))
        return argv

    def test_two_digests_remove_only_the_unnamed_one_with_its_size(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        old = self.row("caddy", self.old_digest)
        self.listing(host, "caddy", self.row("caddy", _DIGESTS["caddy"]), old)
        containers = imagestore.containers_argv()
        remove = imagestore.remove_argv(f"{old.repository}@{old.digest}")
        host.commands[containers] = done(containers)
        host.commands[remove] = done(remove)

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        prune_line = next(line for line in out.splitlines() if line.startswith("prune:"))
        self.assertEqual(prune_line, f"prune: ok — removed {remove[-1]} ({old.size})")
        self.assertNotIn(_DIGESTS["caddy"], prune_line)
        self.assertEqual([call for call in argv_calls(host) if call[:3] == ("docker", "image", "rm")], [remove])

    def test_built_pin_base_is_kept_and_unnamed(self) -> None:
        assert _COMMITTED_LOCK is not None
        pin = next(pin for pin in _COMMITTED_LOCK.images if isinstance(pin, BuiltImagePin))
        host = ApplyHost(healthy_commands(), base_files())
        self.listing(host, pin.name, self.row(pin.name, pin.digest), self.row(pin.name, pin.base_digest))

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        prune_line = next(line for line in out.splitlines() if line.startswith("prune:"))
        self.assertEqual(prune_line, "prune: ok — nothing to remove")
        self.assertNotIn(pin.base_digest, prune_line)
        self.assertNotIn(imagestore.containers_argv(), argv_calls(host))
        self.assertFalse(any(call[:3] == ("docker", "image", "rm") for call in argv_calls(host)))

    def test_in_use_image_is_kept_and_named_after_one_container_read(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        old = self.row("caddy", self.old_digest)
        self.listing(host, "caddy", self.row("caddy", _DIGESTS["caddy"]), old)
        reference = f"{old.repository}@{old.digest}"
        containers = imagestore.containers_argv()
        host.commands[containers] = done(containers, stdout=json.dumps({
            "Names": "gideon-ci-caddy", "Image": reference,
        }) + "\n")

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"prune: ok — kept in use {reference} by gideon-ci-caddy", out)
        self.assertEqual(argv_calls(host).count(containers), 1)
        self.assertFalse(any(call[:3] == ("docker", "image", "rm") for call in argv_calls(host)))

    def test_every_listing_and_removal_stays_in_the_prefixed_lock_repositories(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        old = self.row("caddy", self.old_digest)
        foreign = imagestore.ImageRow(
            old.repository + "-other", None, self.old_digest, old.id, old.size,
        )
        self.listing(host, "caddy", self.row("caddy", _DIGESTS["caddy"]), old, foreign)
        containers = imagestore.containers_argv()
        remove = imagestore.remove_argv(f"{old.repository}@{old.digest}")
        host.commands[containers] = done(containers)
        host.commands[remove] = done(remove)

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertTrue(self.target.prefix)
        allowed = {
            f"{self.target.authority}/{self.target.prefix}{name}" for name in _DIGESTS
        }
        listings = [call for call in argv_calls(host) if call[:3] == ("docker", "image", "ls")]
        self.assertEqual(len(listings), len(_DIGESTS))
        self.assertEqual({call[-1] for call in listings}, {f"reference={name}" for name in allowed})
        for call in listings:
            self.assertEqual(call[-2], "--filter")
            self.assertTrue(call[-1].startswith(f"reference={self.target.authority}/{self.target.prefix}"))
        removals = [call for call in argv_calls(host) if call[:3] == ("docker", "image", "rm")]
        self.assertEqual(removals, [remove])
        for call in removals:
            self.assertEqual(len(call), 4)
            self.assertIn(call[-1].split("@", 1)[0], allowed)

    def test_removal_refusal_reports_daemon_message_after_manifest_is_written(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        old = self.row("caddy", self.old_digest)
        self.listing(host, "caddy", old)
        containers = imagestore.containers_argv()
        remove = imagestore.remove_argv(f"{old.repository}@{old.digest}")
        host.commands[containers] = done(containers)
        host.commands[remove] = done(remove, 1, stderr="fixture image is still in use")

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertIn("prune: refuse", out)
        self.assertIn("fixture image is still in use", out)
        self.assertIn(report.command("apply"), out.split("prune: refuse", 1)[1])
        self.assertIn("record: ok — applied manifest recorded", out)
        self.assertIn(f"{RENDERED}/applied.yaml", host.writes)
        self.assertEqual(host.files[f"{RENDERED}/applied.yaml"], host.files[f"{RENDERED}/manifest.yaml"])

    def test_malformed_listing_refuses_before_any_container_read_or_removal(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        listing = imagestore.list_argv(self.target, "caddy")
        host.commands[listing] = done(listing, stdout="not a JSON row\n")

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertIn("prune: refuse", out)
        self.assertIn("malformed image row", out)
        self.assertIn("Fix:", out.split("prune: refuse", 1)[1])
        self.assertIn(f"{RENDERED}/applied.yaml", host.files)
        self.assertNotIn(imagestore.containers_argv(), argv_calls(host))
        self.assertFalse(any(call[:3] == ("docker", "image", "rm") for call in argv_calls(host)))

    def test_prune_follows_record_before_clear(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        rows = stages(out)
        self.assertEqual(rows[-3:], ["record", "prune", "clear"])
        self.assertEqual(rows.count("prune"), 1)
        self.assertIn("prune: ok — nothing to remove", out)


class CommandAnnouncements(unittest.TestCase):
    def _applied_host(self) -> ApplyHost:
        host = ApplyHost(healthy_commands(), base_files())
        code, out, err = apply(host, now=START)
        self.assertEqual((code, err), (0, ""), out)
        return host

    def _generator_swap_host(self) -> ApplyHost:
        host = self._applied_host()
        checkout_lock = str(ROOT / LOCK_NAME)
        host.files[checkout_lock] = lock_with_altered_generator(
            host.files[checkout_lock], _EXAMPLE_INPUTS.profile.name,
        )
        return host

    def test_nondisruptive_apply_adds_the_model_warning_in_apply_manifest(self) -> None:
        host = self._applied_host()
        host.files[_INSTALL_LOCK] = lock_with_altered_generator(MODELS_LOCK_TEXT, _EXAMPLE_INPUTS.profile.name)

        code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("announce: ok — nothing raised", out)
        self.assertNotIn("clear", stages(out))
        [banner] = host.frontend.banners
        identifier = str(banner["id"])
        self.assertRegex(identifier, r"^model-under-test-[a-f0-9]{12}$")
        manifest_row = next(line for line in out.splitlines() if line.startswith("apply-manifest: ok"))
        self.assertIn(f"added banners: {identifier}", manifest_row)
        self.assertEqual(banner["type"], "warning")
        self.assertIs(banner["dismissible"], False)

    def test_failed_switch_on_refuses_apply_manifest_after_the_notice_is_verified(self) -> None:
        host = self._applied_host()
        host.files[SITE] = site_with_kept_turns(host.files[SITE], "90d")
        notice = announcements.kept_turn_announcement("90d")
        assert isinstance(notice, announcements.Announcement)
        diagnostic = "Fictitious message from a paper observatory."
        host.commands[PSQL_KEEPING] = done(PSQL_KEEPING, rc=2, stderr=diagnostic)

        code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("apply-manifest: refuse — keeping record failed", out)
        self.assertEqual(host.keeping_rows, ["off"])
        self.assertIn("logs postgres", out)
        self.assertNotIn("verify", stages(out))
        self.assertIn(notice.id, [banner["id"] for banner in host.frontend.banners])
        self.assertNotIn(diagnostic, out + err)
        self.assertNotIn(notice.text, out + err)

    def test_clear_keeps_the_timers_first_switch_when_policy_changes_during_apply(self) -> None:
        host = self._generator_swap_host()
        host.keeping_writes.clear()
        print_stage = apply_module.print_stage
        notice = announcements.kept_turn_announcement("90d")
        assert isinstance(notice, announcements.Announcement)

        def fire_after_manifest(row: report.StageResult) -> None:
            print_stage(row)
            if row.name != "apply-manifest":
                return
            self.assertTrue(row.ok, row)
            self.assertEqual(host.keeping_writes, ["off", "off"])
            host.files[SITE] = site_with_kept_turns(host.files[SITE], "90d")
            config = _EXAMPLE_INPUTS.site
            result = announcesync.sync(
                host, RENDERED, hostname=config.hostname, timezone=ZoneInfo(config.office.timezone),
                site_path=SITE, now=START, client_factory=lambda **credentials: FakeClient(host.frontend, **credentials),
            )
            assert isinstance(result, announcesync.SyncResult)
            self.assertIn(notice.id, result.ids)
            self.assertEqual(host.keeping_rows, ["off", "on"])

        with patch.object(apply_module, "print_stage", side_effect=fire_after_manifest):
            code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("clear: ok — cleared", out)
        self.assertEqual(host.keeping_writes, ["off", "off", "on", "on"])
        self.assertEqual(host.keeping_rows, ["off", "on"])
        self.assertEqual(host.frontend.banners[-1], banner_row(notice))

    def test_disruptive_apply_preserves_the_site_kept_turn_policy_through_all_three_syncs(self) -> None:
        host = self._generator_swap_host()
        host.files[SITE] = site_with_kept_turns(host.files[SITE], "90d")
        notice = announcements.kept_turn_announcement("90d")
        assert isinstance(notice, announcements.Announcement)
        request = host.frontend.request
        posts: list[list[object]] = []

        def track_banner_post(method: str, path: str, body: object | None = None) -> Response:
            response = request(method, path, body)
            if method == "POST" and path == BANNERS_ROUTE:
                posts.append([banner["id"] for banner in host.frontend.banners])
            return response

        with (
            patch.object(announcesync, "sync", wraps=announcesync.sync) as synced,
            patch.object(host.frontend, "request", side_effect=track_banner_post),
        ):
            code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([call.kwargs["site_path"] for call in synced.call_args_list], [SITE] * 3)
        self.assertEqual([call.kwargs.get("timeout") for call in synced.call_args_list], [
            announcesync._HOOK_TIMEOUT, None, announcesync._HOOK_TIMEOUT,
        ])
        (command_id, raised_id), (model_id, cleared_id) = posts
        self.assertEqual((raised_id, cleared_id), (notice.id, notice.id))
        self.assertIn(f"announce: ok — raised {command_id}", out)
        self.assertTrue(out.endswith(f"clear: ok — cleared {command_id}\n"), out)
        self.assertRegex(str(model_id), r"^model-under-test-")
        self.assertEqual(host.frontend.banners[-1], banner_row(notice))

    def test_generator_swap_reads_pins_and_adds_the_model_warning_during_clear(self) -> None:
        host = self._generator_swap_host()
        lock = backuplock.UNAVAILABLE_LOCK.path
        read_pins = servedpins.served_pins
        request = host.frontend.request
        read_lock_states: list[bool] = []
        banner_posts: list[tuple[bool, list[object]]] = []

        def track_pin_read(io: Host, rendered_dir: PathLike) -> tuple[servedpins.ServedPin, ...] | report.Problem:
            read_lock_states.append(lock in host.locks)
            return read_pins(io, rendered_dir)

        def track_banner_post(method: str, path: str, body: object | None = None) -> Response:
            response = request(method, path, body)
            if method == "POST" and path == BANNERS_ROUTE:
                banner_posts.append((lock in host.locks, [banner["id"] for banner in host.frontend.banners]))
            return response

        with (
            patch.object(servedpins, "served_pins", side_effect=track_pin_read),
            patch.object(host.frontend, "request", side_effect=track_banner_post),
        ):
            code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(read_lock_states, [False])
        (raise_held, [command_id]), (clear_held, [model_id]) = banner_posts
        self.assertTrue(raise_held)
        self.assertFalse(clear_held)
        self.assertRegex(str(model_id), r"^model-under-test-[a-f0-9]{12}$")
        self.assertIn(f"announce: ok — raised {command_id} (disrupted services: {ENGINE_SERVICE_NAME})", out)
        self.assertTrue(out.endswith(f"clear: ok — cleared {command_id}\n"), out)
        self.assertEqual([banner["id"] for banner in host.frontend.banners], [model_id])

    def test_generator_swap_leaves_the_command_banner_to_the_timer_when_clear_cannot_load_the_lock(self) -> None:
        host = self._generator_swap_host()
        host.files[_INSTALL_LOCK] = INVALID_LOCK_TEXT

        code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        [banner] = host.frontend.banners
        self.assertRegex(str(banner["id"]), r"^unavailable-")
        self.assertIn(f"announce: ok — raised {banner['id']} (disrupted services: {ENGINE_SERVICE_NAME})", out)
        self.assertIn("apply-manifest: ok", out)
        self.assertTrue(out.endswith(
            "clear: ok — lock released, banner left to the next announcements sync firing: "
            f"the installed models lock could not be loaded from {_INSTALL_LOCK}\n",
        ), out)
        self.assertNotIn(backuplock.UNAVAILABLE_LOCK.path, host.locks)
        self.assertNotIn(LOCK_PRIVATE_VALUE, out + err)

    def test_disruption_counts_only_rendered_turn_path_services_recreated_or_down(self) -> None:
        applied = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(applied)[0], 0)
        unreadable = (
            done(PS, 1, stdout=running_rows()),
            done(PS, stdout="fictitious non-JSON output"),
        )
        for recreated, stopped, initial_read, expected in (
            (("caddy",), {}, done(PS, stdout=running_rows()), ("caddy",)),
            (("qdrant",), {}, None, ("qdrant",)),
            (("opensearch",), {}, None, ("opensearch",)),
            (("gideon-embed",), {}, None, ("gideon-embed",)),
            ((), {"open-webui": "exited"}, None, ("open-webui",)),
            (("caddy", "grafana"), {"caddy": "exited", "open-webui": "exited"}, None, ("caddy", "open-webui")),
            (("grafana",), {"grafana": "exited"}, None, ()),
            ((), {}, unreadable[0], TURN_PATH_SERVICES),
            ((), {}, unreadable[1], TURN_PATH_SERVICES),
        ):
            with self.subTest(recreated=recreated, stopped=stopped, initial_read=initial_read):
                host = ApplyHost(healthy_commands(), applied.files)
                manifest = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
                for service in recreated:
                    manifest["services"][service] = "0" * 64
                host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(manifest, sort_keys=False)
                host.commands[PS] = [
                    initial_read if initial_read is not None else done(PS, stdout=running_rows(states=stopped)),
                    done(PS, stdout=running_rows()),
                ]

                with patch.object(stack, "running_services", wraps=stack.running_services) as running:
                    code, out, err = apply(host, now=START)

                self.assertEqual((code, err), (0, ""), out)
                running.assert_called_once_with(host, RENDERED, timeout=apply_module.ANNOUNCE_PS_TIMEOUT_SECONDS)
                self.assertLess(argv_calls(host).index(PS), argv_calls(host).index(PULL))
                self.assertEqual(stages(out)[2:5], ["render", "announce", "network"])
                if expected:
                    record = backuplock.parse(host.lock_records[1])
                    assert record is not None
                    identifier = announcements.command_announcement(record, None, START, UTC).id
                    self.assertIn(f"announce: ok — raised {identifier} (disrupted services: {', '.join(expected)})", out)
                    self.assertTrue(out.endswith(f"clear: ok — cleared {identifier}\n"), out)
                else:
                    self.assertIn(
                        "announce: ok — nothing raised (no service a turn passes through is recreated or down)", out,
                    )
                    self.assertNotIn("clear", stages(out))
                    self.assertEqual(host.lock_log, [
                        ("take", backuplock.ENGINE_LOCK.path),
                        ("take", backuplock.MATTERS_LOCK.path),
                        ("release", backuplock.MATTERS_LOCK.path),
                        ("take", backuplock.MODEL_RECORDS_LOCK.path),
                        ("take", backuplock.MATTERS_LOCK.path),
                        ("release", backuplock.MATTERS_LOCK.path),
                        ("release", backuplock.MODEL_RECORDS_LOCK.path),
                        *SYNC_EVENTS,
                        ("release", backuplock.ENGINE_LOCK.path),
                    ])
                self.assertEqual(host.frontend.banners, [])

    def test_a_stalled_compose_read_expires_and_counts_every_turn_path_service_down(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        host.timeouts.clear()
        run = host.run
        stalled = False

        def stall_first_read(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            nonlocal stalled
            if tuple(argv) == PS and not stalled:
                stalled = True
                host.timeouts.append((PS, kwargs.get("timeout")))
                raise subprocess.TimeoutExpired(list(argv), kwargs.get("timeout") or 0)
            return run(argv, **kwargs)

        with patch.object(host, "run", side_effect=stall_first_read):
            code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(next(entry for entry in host.timeouts if entry[0] == PS), (PS, apply_module.ANNOUNCE_PS_TIMEOUT_SECONDS))
        self.assertIn(f"(disrupted services: {', '.join(TURN_PATH_SERVICES)})", out)

    def test_nested_apply_leaves_parents_announcement_standing(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        host.lock_log.clear()
        parent = backuplock.Record("fixture upgrade", os.getpid() + 1, EVENT.at)
        host.locks[backuplock.UNAVAILABLE_LOCK.path] = parent.to_json()
        host.commands[PS] = [
            done(PS, stdout=running_rows(states={"caddy": "exited"})), done(PS, stdout=running_rows()),
        ]

        code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"announce: ok — announcement stands under {parent.command} (disrupted services: caddy)", out)
        self.assertTrue(out.endswith(f"clear: ok — announcement still stands under {parent.command}\n"), out)
        self.assertEqual(host.lock_log, [
            ("take", backuplock.ENGINE_LOCK.path),
            ("take", backuplock.UNAVAILABLE_LOCK.path),
            ("take", backuplock.UNAVAILABLE_NESTED_LOCK.path),
            *SYNC_EVENTS,
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("take", backuplock.MODEL_RECORDS_LOCK.path),
            ("take", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MATTERS_LOCK.path),
            ("release", backuplock.MODEL_RECORDS_LOCK.path),
            *SYNC_EVENTS,
            ("release", backuplock.UNAVAILABLE_NESTED_LOCK.path),
            *SYNC_EVENTS,
            ("release", backuplock.ENGINE_LOCK.path),
        ])
        identifier = announcements.command_announcement(parent, None, START, UTC).id
        self.assertEqual([item["id"] for item in host.frontend.banners], [identifier])

    def test_interrupt_after_announce_clears_before_releasing_engine(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        host.lock_log.clear()
        host.commands[PS] = done(PS, stdout=running_rows(states={"caddy": "exited"}))

        def interrupt(_io: Host, _context: object) -> None:
            self.assertEqual(len(host.frontend.banners), 1)
            raise KeyboardInterrupt

        with (
            patch.object(apply_module, "_network_stage", side_effect=interrupt),
            patch.object(apply_module, "print_stage", wraps=apply_module.print_stage) as printed,
            self.assertRaises(KeyboardInterrupt),
        ):
            apply(host, now=START)

        self.assertEqual([call.args[0].name for call in printed.call_args_list][-2:], ["announce", "clear"])
        self.assertEqual(host.lock_log[-4:], [
            ("release", backuplock.UNAVAILABLE_LOCK.path), *SYNC_EVENTS, ("release", backuplock.ENGINE_LOCK.path),
        ])
        self.assertEqual(host.locks, {})
        self.assertEqual(host.frontend.banners, [])

    def test_clear_failure_does_not_change_a_successful_apply_exit(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        request = host.frontend.request

        def refuse_clear(method: str, path: str, body: object | None = None) -> Response:
            if path == BANNERS_ROUTE and backuplock.UNAVAILABLE_LOCK.path not in host.locks:
                return Response(503, {})
            return request(method, path, body)

        with patch.object(host.frontend, "request", side_effect=refuse_clear):
            code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("clear: ok — lock released, banner left to the next announcements sync firing", out)
        self.assertEqual(host.lock_log[-4:], [
            ("release", backuplock.UNAVAILABLE_LOCK.path), *SYNC_EVENTS, ("release", backuplock.ENGINE_LOCK.path),
        ])


class NetworkChanges(unittest.TestCase):
    def moved_host(self, key: str) -> ApplyHost:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["top_level"] = "0" * 64
        applied["top_level_parts"]["networks"][key] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        host.calls.clear()
        host.pull_calls.clear()
        return host

    def test_unmarked_container_refuses_before_preparation_or_recreate(self) -> None:
        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ, stdout="outside-client\t\n"
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(stages(out), ["preconditions", "secrets", "render", "announce", "network", "clear"])
        self.assertIn("no Compose project (outside-client)", out)
        self.assertIn("Announce the change", out)
        self.assertIn("wait until they have left gideon_integration", out)
        self.assertIn(f"re-run {report.command('apply')}", out)
        self.assertEqual(argv_calls(host)[-3:], [INTEGRATION_READ, PSQL_KEEPING, PSQL_WINDOW_QUERY])
        self.assertFalse(any(call[:2] == ("docker", "manifest") for call in argv_calls(host)))
        self.assertNotIn(PULL, argv_calls(host))
        self.assertNotIn(INTEGRATION_STOP, argv_calls(host))
        self.assertFalse(any("--force-recreate" in call for call in argv_calls(host)))
        self.assertNotIn(UP, argv_calls(host))

    def test_ci_project_container_refuses_with_the_sibling_down_fix(self) -> None:
        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ, stdout="relay\tgideon-ci\n"
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(stages(out)[-2:], ["network", "clear"])
        self.assertIn("project gideon-ci (relay)", out)
        self.assertIn("sudo python3 -m tools.cistack down", out)
        self.assertNotIn(PULL, argv_calls(host))

    def test_unlabelled_marked_container_is_a_sibling_in_first_seen_groups(self) -> None:
        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ,
            stdout="relay-one\tgideon-ci\ngideon-registry\t\nrelay-two\tgideon-ci\n",
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertEqual(stages(out)[-2:], ["network", "clear"])
        self.assertIn(
            "project gideon-ci (relay-one, relay-two); no Compose project (gideon-registry)",
            out,
        )
        self.assertIn("tools.cistack down", out)
        self.assertNotIn(PULL, argv_calls(host))

    def test_unreadable_attached_read_refuses_with_the_network_name(self) -> None:
        for failure in ("nonzero", "oserror"):
            with self.subTest(failure=failure):
                host = self.moved_host(INTEGRATION_NETWORK_NAME)
                if failure == "nonzero":
                    host.commands[INTEGRATION_READ] = done(INTEGRATION_READ, 1, stderr="unavailable")
                else:
                    host.run_errors.add(INTEGRATION_READ)

                code, out, err = apply(host)

                self.assertEqual((code, err), (1, ""))
                self.assertEqual(stages(out)[-2:], ["network", "clear"])
                self.assertIn("cannot read what is attached to gideon_integration", out)
                self.assertIn("docker-engine", out)
                self.assertNotIn(PULL, argv_calls(host))
                self.assertNotIn(INTEGRATION_STOP, argv_calls(host))

    def test_generator_alone_passes_and_is_stopped_before_recreate(self) -> None:
        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ, stdout=f"{ENGINE_SERVICE_NAME}\tgideon\n"
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"network: ok — network gideon_integration moved; {ENGINE_SERVICE_NAME} stops for its recreate",
            out,
        )
        self.assertIn(
            f"recreate: ok — stopped network members before recreate: {ENGINE_SERVICE_NAME}; recreated {', '.join(store_services())}: changed compose top-level",
            out,
        )
        self.assertEqual(argv_calls(host).count(INTEGRATION_STOP), 1)
        self.assertLess(argv_calls(host).index(INTEGRATION_READ), argv_calls(host).index(PULL))
        self.assertLess(argv_calls(host).index(PULL), argv_calls(host).index(INTEGRATION_STOP))
        self.assertLess(argv_calls(host).index(INTEGRATION_STOP), argv_calls(host).index(RECREATE_POSTGRES))
        self.assertLess(stages(out).index("models"), stages(out).index("recreate"))
        self.assertEqual(len(host.pull_calls), 1)

    def test_unjudged_member_of_a_moved_network_is_force_recreated(self) -> None:
        """A stopped member left to ``up -d`` would point at the removed network."""

        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        applied["top_level"] = manifest["top_level"]
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ, stdout=f"{ENGINE_SERVICE_NAME}\tgideon\n"
        )
        recreate_generator = tuple(
            compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", ENGINE_SERVICE_NAME)
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"start: ok — recreated {ENGINE_SERVICE_NAME}: moved network member", out
        )
        calls = argv_calls(host)
        self.assertNotIn(RECREATE_POSTGRES, calls)
        self.assertLess(calls.index(INTEGRATION_STOP), calls.index(recreate_generator))
        self.assertLess(calls.index(recreate_generator), calls.index(UP))

    def test_preparation_refusals_never_stop_a_moved_network(self) -> None:
        for failure in ("registry", "pull", "models"):
            with self.subTest(failure=failure):
                host = self.moved_host(INTEGRATION_NETWORK_NAME)
                egress_path: str | None = None
                if failure == "registry":
                    inspect = manifest_inspect(PUBLIC_REF, insecure=False)
                    host.commands[inspect] = done(inspect, 1, stderr="unavailable")
                elif failure == "pull":
                    host.commands[PULL] = done(PULL, 1, stderr="unavailable")
                else:
                    egress_path = "/fixture/missing-egress.yaml"

                code, out, err = apply(host, egress_path=egress_path)

                self.assertEqual((code, err), (1, ""))
                self.assertEqual(stages(out)[-2:], [failure, "clear"])
                self.assertIn(INTEGRATION_READ, argv_calls(host))
                self.assertNotIn(INTEGRATION_STOP, argv_calls(host))
                self.assertFalse(any("--force-recreate" in call for call in argv_calls(host)))

    def test_old_record_without_network_parts_reads_and_stops_nothing(self) -> None:
        host = self.moved_host(INTEGRATION_NETWORK_NAME)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        del applied["top_level_parts"]["networks"]
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("network: ok — no network definition moved", out)
        self.assertNotIn(INTEGRATION_READ, argv_calls(host))
        self.assertNotIn(PROJECT_READ, argv_calls(host))
        self.assertNotIn(INTEGRATION_STOP, argv_calls(host))

    def test_project_network_stops_all_its_members_once_in_document_order(self) -> None:
        host = self.moved_host(NETWORK_NAME)
        host.commands[PROJECT_READ] = done(
            PROJECT_READ,
            stdout="".join(f"{service}-1\tgideon\n" for service in PROJECT_MEMBERS),
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("network: ok — network gideon_gideon moved", out)
        self.assertIn(f"stopped network members before recreate: {', '.join(PROJECT_MEMBERS)}", out)
        self.assertEqual(argv_calls(host).count(PROJECT_STOP), 1)
        self.assertLess(argv_calls(host).index(PROJECT_STOP), argv_calls(host).index(RECREATE_POSTGRES))
        self.assertLess(argv_calls(host).index(RECREATE_POSTGRES), argv_calls(host).index(UP))

    def test_failed_stop_refuses_recreate_with_first_members_logs_fix(self) -> None:
        for failure in ("nonzero", "oserror"):
            with self.subTest(failure=failure):
                host = self.moved_host(NETWORK_NAME)
                if failure == "nonzero":
                    host.commands[PROJECT_STOP] = done(PROJECT_STOP, 1, stderr="stop failed")
                else:
                    host.run_errors.add(PROJECT_STOP)

                code, out, err = apply(host)

                self.assertEqual((code, err), (1, ""))
                self.assertEqual(stages(out)[-2:], ["recreate", "clear"])
                self.assertIn("Compose stop failed", out)
                self.assertIn("logs caddy", out)
                self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))
                self.assertNotIn(UP, argv_calls(host))

    def test_unmoved_integration_attachment_does_not_block_project_recreate(self) -> None:
        host = self.moved_host(NETWORK_NAME)
        host.commands[INTEGRATION_READ] = done(
            INTEGRATION_READ, stdout="outside-client\t\n"
        )
        blocks = service_blocks(_EXAMPLE_INPUTS)
        generator = blocks[ENGINE_SERVICE_NAME]
        assert isinstance(generator, Mapping)
        self.assertEqual(generator["networks"], [NETWORK_NAME, INTEGRATION_NETWORK_NAME])

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("network: ok — network gideon_gideon moved", out)
        self.assertNotIn(INTEGRATION_READ, argv_calls(host))
        self.assertEqual(argv_calls(host).count(PROJECT_READ), 1)
        self.assertEqual(argv_calls(host).count(PROJECT_STOP), 1)
        recreated = [call[-1] for call in argv_calls(host) if "--force-recreate" in call]
        self.assertEqual(len(recreated), len(service_names(_EXAMPLE_INPUTS)))
        self.assertEqual(set(recreated), set(service_names(_EXAMPLE_INPUTS)))
        self.assertEqual(recreated[0], "postgres")
        self.assertLess(argv_calls(host).index(PROJECT_STOP), argv_calls(host).index(RECREATE_POSTGRES))


class Refusals(unittest.TestCase):
    def test_fixes_follow_the_run_form_and_lock_keeps_its_name(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                root_prefix = "gideon" if installed else "python3 -m gideon"

                code, _, err = apply(ApplyHost(healthy_commands(), base_files(), euid=1000))
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Fix: Run {root_prefix} apply as root, for example with sudo.", err
                )

                for returncode in (127, 9):
                    with self.subTest(returncode=returncode):
                        commands = healthy_commands()
                        commands[VERSION] = done(VERSION, returncode)
                        result = preconditions(ApplyHost(commands, base_files()))
                        self.assertFalse(result.ok)
                        self.assertEqual(
                            result.fix,
                            f"Run {prefix} host provision --only docker-engine, then re-run apply.",
                        )
                host = ApplyHost(healthy_commands(), base_files())
                with patch.object(host, "run", side_effect=OSError("compose absent")):
                    result = preconditions(host)
                self.assertFalse(result.ok)
                self.assertEqual(
                    result.fix,
                    f"Run {prefix} host provision --only docker-engine, then re-run apply.",
                )

                commands = healthy_commands()
                commands[manifest_inspect(PUBLIC_REF, insecure=False)] = done(
                    manifest_inspect(PUBLIC_REF, insecure=False), 1
                )
                code, out, _ = apply(ApplyHost(commands, base_files()))
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Fix: Run {prefix} registry mirror on the box, then re-run apply.",
                    out,
                )

                host = ApplyHost(healthy_commands(), base_files())
                code, _, err = apply(host)
                self.assertEqual((code, err), (0, ""))
                record = backuplock.parse(host.lock_records[0])
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record.command, "gideon apply")

    def test_root_required(self) -> None:
        host = ApplyHost(healthy_commands(), base_files(), euid=1000)
        code, _, err = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)
        self.assertEqual(host.lock_log, [])

    def test_missing_docker_compose_names_the_provision_step(self) -> None:
        commands = healthy_commands()
        del commands[VERSION]
        code, out, _ = apply(ApplyHost(commands, base_files()))
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", out)
        self.assertIn("docker-engine", out)

    def test_malformed_services_map_refuses_in_render_stage_with_repair_fix(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/applied.yaml"])
        applied["services"] = []
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )

        code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""))
        self.assertIn("render: refuse", out)
        self.assertIn("Repair the applied manifest, then re-run apply.", out)

    def test_address_certificate_refusal_preserves_rendered_tree_before_disruption(self) -> None:
        check = address_check_argv(ADDRESS)
        for installed in (False, True):
            with command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                host = ApplyHost(healthy_commands(), base_files())
                self.assertEqual(apply(host)[0], 0)
                host.files[SITE] += f"\nhttps_address: {ADDRESS}\n"
                reissue = (
                    "Install a certificate covering the hostname and https_address as described in "
                    f"docs/runbooks/office-services-setup.md §4, run {prefix} tls reload if "
                    f"https_address is already applied, then re-run {prefix} apply."
                )
                withdraw = f" Or remove https_address from /etc/gideon/site.yaml, then re-run {prefix} apply."
                for certificate, outcome, expected, fix in (
                    ("cert", done(check, stdout=f"IP {ADDRESS} does NOT match certificate\n"),
                     "certificate does not match https_address", reissue + withdraw),
                    ("cert", done(check, 1, stderr="unable to load certificate"),
                     "certificate check for https_address failed", reissue),
                    (None, done(check), "TLS file is missing for the https_address check", reissue),
                ):
                    with self.subTest(installed=installed, expected=expected):
                        if certificate is None:
                            del host.files[CERT]
                        else:
                            host.files[CERT] = certificate
                        host.commands[check] = outcome
                        before = dict(host.files)
                        host.calls.clear()
                        host.writes.clear()
                        host.pull_calls.clear()
                        code, out, err = apply(host)
                        self.assertEqual((code, err), (1, ""), out)
                        self.assertEqual(stages(out), ["preconditions", "secrets", "render"])
                        row = out.splitlines()[-1]
                        self.assertIn(f"render: refuse — {expected}", row)
                        self.assertNotIn(ADDRESS, row)
                        self.assertEqual(row.partition(" Fix: ")[2], fix)
                        self.assertEqual((host.files, host.writes, host.pull_calls), (before, [], []))
                        calls = argv_calls(host)
                        self.assertEqual([call for call in calls if call[0] == "docker"], [VERSION])
                        self.assertEqual(calls.count(check), int(certificate is not None))
                        self.assertEqual(host.locks, {})

    def test_missing_digest_in_registry_names_it_and_the_mirror_fix(self) -> None:
        references = (
            (PUBLIC_REF, CADDY_DIGEST),
            (PUBLIC_REF.replace("/caddy@", "/open-webui@").replace(CADDY_DIGEST, OPEN_WEBUI_DIGEST), OPEN_WEBUI_DIGEST),
            (PUBLIC_REF.replace("/caddy@", "/postgres@").replace(CADDY_DIGEST, POSTGRES_DIGEST), POSTGRES_DIGEST),
        )
        for image_reference, digest in references:
            with self.subTest(digest=digest):
                commands = healthy_commands()
                commands[manifest_inspect(image_reference, insecure=False)] = done(
                    manifest_inspect(image_reference, insecure=False),
                    1,
                    stderr="manifest unknown",
                )
                host = ApplyHost(commands, base_files())
                code, out, _ = apply(host)
                self.assertEqual(code, 1)
                self.assertIn(digest, out)
                self.assertIn("registry mirror", out)
                self.assertNotIn(PULL, argv_calls(host))

    def test_repo_digest_mismatch_refuses(self) -> None:
        commands = healthy_commands()
        commands[image_inspect(PUBLIC_REF)] = done(image_inspect(PUBLIC_REF), stdout=json.dumps(["ghcr.io/tnmd-fdo/caddy@sha256:" + "0" * 64]))
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("pull: refuse", out)
        self.assertNotIn(RECREATE_CADDY, argv_calls(host))

    def test_missing_service_fails_verify_and_records_nothing(self) -> None:
        commands = healthy_commands()
        commands[PS] = done(PS, stdout="")
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("stores: refuse", out)
        self.assertIn(f"missing service(s): {', '.join(sorted(store_services()))}", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_stopped_service_names_it_with_the_logs_fix(self) -> None:
        commands = healthy_commands()
        commands[PS] = done(PS, stdout=running_rows(states={"caddy": "exited"}))
        code, out, _ = apply(ApplyHost(commands, base_files()))
        self.assertEqual(code, 1)
        self.assertIn("caddy is not running", out)
        self.assertIn("logs caddy", out)

    def test_engine_health_polls_past_the_default_bound(self) -> None:
        commands = healthy_commands()
        starting = running_rows(states={ENGINE_SERVICE_NAME: "starting"})
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            *(done(PS, stdout=starting) for _ in range(32)),
            done(PS, stdout=running_rows()),
        ]
        host = ApplyHost(commands, base_files())
        sleeps: list[float] = []
        code, out, _ = apply(host, sleep_calls=sleeps)
        self.assertEqual(code, 0, out)
        self.assertGreater(sum(sleeps), _VERIFY_ATTEMPTS * _VERIFY_SLEEP_SECONDS)
        self.assertIn(f"{_VERIFY_GENERAL_ROW}, model servers healthy", out)

    def test_engine_failure_after_exhausted_budget_names_engine_logs(self) -> None:
        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows(states={ENGINE_SERVICE_NAME: "starting"})),
        ]
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(
            host,
            clock=iter((0.0, ENGINE_READY_SECONDS + 1.0)).__next__,
        )
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse", out)
        self.assertIn(f"logs {ENGINE_SERVICE_NAME}", out)
        self.assertEqual(argv_calls(host).count(PS), 4)

    def test_engine_attempts_shrink_after_time_since_start(self) -> None:
        commands = healthy_commands()
        expected_attempts = max(
            1,
            math.floor(
                (ENGINE_READY_SECONDS - (950.0 - 100.0)) / _VERIFY_SLEEP_SECONDS
            ),
        )
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            *(
                done(PS, stdout=running_rows(states={ENGINE_SERVICE_NAME: "starting"}))
                for _ in range(expected_attempts - 1)
            ),
            done(PS, stdout=running_rows()),
        ]
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(
            host,
            clock=iter((100.0, 950.0, 962.0, 963.0)).__next__,
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(argv_calls(host).count(PS), expected_attempts + 4)
        self.assertIn(
            f"{_VERIFY_GENERAL_ROW}, model servers healthy 862 s after start; "
            "turn readers read 1 generation(s) in opensearch, 1 generation(s) in qdrant",
            out.splitlines(),
        )

    def test_non_engine_failure_is_reported_before_engine_wait(self) -> None:
        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(
                PS,
                stdout=running_rows(
                    omit=frozenset({"caddy"}),
                    states={ENGINE_SERVICE_NAME: "starting"},
                ),
            ),
        ]
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("missing service(s): caddy", out)
        self.assertIn("logs caddy", out)
        self.assertEqual(argv_calls(host).count(PS), _VERIFY_ATTEMPTS + 2)

    def test_unexpected_service_fails_the_final_exact_read(self) -> None:
        rows = [json.loads(line) for line in running_rows().splitlines()]
        rows.append({"Service": "unexpected", "State": "running", "Health": ""})
        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=ps_rows(*rows)),
        ]
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        row = next(line for line in out.splitlines() if line.startswith("verify: refuse"))
        detail, _, fix = row.partition(" Fix: ")
        self.assertIn("unexpected service(s): unexpected", detail)
        # No log source carries an undeclared service's name, so the fix lists the containers.
        listing = shlex.join(compose_argv(RENDERED, "ps", "--all"))
        self.assertEqual(fix, f"Run sudo {listing} to find the unexpected container this render does not declare.")

    def test_slow_start_is_polled_then_passes(self) -> None:
        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=""),
            done(PS, stdout=running_rows()),
        ]
        code, out, _ = apply(ApplyHost(commands, base_files()))
        self.assertEqual(code, 0, out)

    def test_ingress_probe_failure_fails_verify(self) -> None:
        commands = healthy_commands()
        commands[PLACED_FP] = done(PLACED_FP, stdout="sha256 Fingerprint=00:00\n")
        code, out, _ = apply(ApplyHost(commands, base_files()))
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse", out)
        self.assertIn("does not match", out)

    def test_turn_reader_refusal_stops_verify_before_ingress_and_record(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.turn_reader_authorized = False
        with patch.object(apply_module.tls, "probe_ingress") as probe:
            code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("verify: refuse — the lexical store's turn reader cannot sign in", out)
        self.assertIn(
            f"Fix: Run {report.command('index reseed')}, then run {report.command('apply')} again.", out,
        )
        self.assertNotIn("Unauthorized", out)
        password = host.files[str(secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME))].strip()
        self.assertNotIn(password, out + err)
        authinfo = [
            index for index, (argv, request) in enumerate(host.inputs)
            if opensearch_authinfo_result(argv, request, RENDERED) is not None
        ]
        self.assertEqual(len(authinfo), 1)
        self.assertLess(argv_calls(host).index(UP), authinfo[0])
        probe.assert_not_called()
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_live_generation_search_refusal_names_reseed_before_ingress(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        space = _EXAMPLE_INPUTS.profile.embedding_space
        assert space is not None
        name = matters.generation_name(space.id)
        host.matters_stores.reader_refused.add(name)
        with patch.object(apply_module.tls, "probe_ingress") as probe:
            code, out, err = apply(host)
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(host.matters_rows[name].state, "live")
        self.assertIn(f"verify: refuse — the lexical store's turn reader cannot read {name}", out)
        self.assertIn(f"Fix: Run {report.command('index reseed')}, then run {report.command('apply')} again.", out)
        probe.assert_not_called()
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_verify_reports_readers_counts_and_absent_store_pairs(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        corpus = row_for()
        corpus_live = replace(
            corpus, state="live", dense_built_at=corpus.lexical_built_at,
            built_at=corpus.lexical_built_at, promoted_at=corpus.lexical_built_at,
        )
        host.matters_rows[corpus.gen_id] = corpus_live
        code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        row = next(line for line in out.splitlines() if line.startswith("verify:"))
        self.assertIn("turn readers read 1 generation(s) in opensearch, 1 generation(s) in qdrant", row)
        self.assertIn(f"absent: {corpus.gen_id} in {OPENSEARCH_SERVICE_NAME}, {corpus.gen_id} in qdrant", row)

    def test_corrupt_applied_manifest_refuses(self) -> None:
        files = base_files()
        files[f"{RENDERED}/applied.yaml"] = "files: [nope]\n"
        host = ApplyHost(healthy_commands(), files)
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("render: refuse", out)
        self.assertEqual(stages(out), ["preconditions", "secrets", "render"])
        self.assertNotIn(PS, argv_calls(host))
        self.assertEqual(host.lock_log, [
            ("take", backuplock.ENGINE_LOCK.path), ("release", backuplock.ENGINE_LOCK.path),
        ])

    def test_foreign_file_refuses_before_any_docker_call(self) -> None:
        files = base_files()
        files[f"{RENDERED}/notes.txt"] = "hand-written\n"
        host = ApplyHost(healthy_commands(), files)
        code, _out, err = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("notes.txt", err)
        self.assertNotIn(PULL, argv_calls(host))


class ModelsStage(unittest.TestCase):
    def test_passes_candidates_and_unserved_from_the_selected_lock(self) -> None:
        files = base_files()
        lock_path = "/fixture/models.lock"
        committed = load_models_lock(ROOT / "models.lock").lock
        assert committed is not None
        profile = committed.profile(committed.reference)
        assert profile is not None
        role = profile.models[0].role
        document = yaml.safe_load(files[str(ROOT / "models.lock")])
        document.update(
            {
                "candidates": {
                    "alternate-model": {
                        "role": role,
                        "repo": "example-org/alternate-model",
                        "revision": "a" * 40,
                        "serve": {
                            "served_name": "fictitious-alternate",
                            "env": {},
                            "flags": {},
                        },
                        "files": {
                            "config.json": {
                                "sha256": "sha256:" + "b" * 64,
                                "size": 1,
                            }
                        },
                    }
                },
                "unserved": {
                    # The parse block renders the committed parse models' pins.
                    **document["unserved"],
                    "example-parser": {
                        "repo": "example-org/parser",
                        "revision": "c" * 40,
                        "follows": "example-v1000",
                        "files": {
                            "nested/model.bin": {
                                "sha256": "sha256:" + "d" * 64,
                                "size": 17,
                            }
                        },
                    }
                },
            },
        )
        files[lock_path] = yaml.safe_dump(document, sort_keys=False)
        loaded = load_models_lock_text(files[lock_path]).lock
        assert loaded is not None
        host = ApplyHost(healthy_commands(), files)
        received: list[tuple[tuple[CandidatePin, ...], tuple[UnservedPin, ...]]] = []

        def capture_pull(
            _io: Host,
            _site: SiteConfig,
            profile: HardwareProfile,
            _allowlist: EgressAllowlist,
            *,
            candidates: tuple[CandidatePin, ...],
            unserved: tuple[UnservedPin, ...],
            candidate: CandidatePin | None = None,
        ) -> weights.PullOutcome:
            self.assertIsNone(candidate)
            received.append((candidates, unserved))
            rows = (
                *(weights.ModelOutcome(model.role, "present", ()) for model in profile.models),
                *(weights.ModelOutcome(pin.name, "present", ()) for pin in unserved),
            )
            return weights.PullOutcome(rows, (), True)

        code, out, err = apply(host, capture_pull, models_path=lock_path)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(received, [(loaded.candidates, loaded.unserved)])
        self.assertEqual(len(loaded.candidates), 1)
        self.assertEqual(len(loaded.unserved), len(committed.unserved) + 1)
        self.assertIn(f"models: ok — {len(profile.models) + len(loaded.unserved)} model(s) present", out.splitlines())

    def test_present_and_fetched_details(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        profile = host.pull_calls[0][1]
        self.assertIn(f"models: ok — {len(profile.models)} model(s) present", out)

        def fetched(
            _io: Host,
            site: SiteConfig,
            received_profile: HardwareProfile,
            allowlist: EgressAllowlist,
            *,
            candidates: tuple[CandidatePin, ...],
            unserved: tuple[UnservedPin, ...],
            candidate: CandidatePin | None = None,
        ) -> weights.PullOutcome:
            del candidates, candidate
            host.pull_calls.append((site, received_profile, allowlist))
            outcomes = tuple(
                weights.ModelOutcome(model.role, "fetched", ())
                for model in received_profile.models
            )
            return weights.PullOutcome(outcomes, (), True)

        host.calls.clear()
        code, out, _ = apply(host, fetched)
        self.assertEqual(code, 0, out)
        self.assertIn(
            f"models: ok — {len(profile.models)} model(s) fetched, 0 present", out
        )

    def test_failed_pull_stops_before_recreate(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        problem = "the model could not be verified"
        fix = "Republish the source, then re-pin models.lock."

        def failed(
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
            model = profile.models[0]
            return weights.PullOutcome(
                (
                    weights.ModelOutcome(
                        model.role, "failed", (), problem=problem, fix=fix
                    ),
                ),
                (),
                False,
                problem,
                fix,
            )

        code, out, _ = apply(host, failed)
        self.assertEqual(code, 1)
        self.assertIn(f"models: refuse — {problem} Fix: {fix}", out)
        self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))
        self.assertNotIn(RECREATE_CADDY, argv_calls(host))

    def test_a_pull_exception_is_one_refuse_row(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())

        def raising(
            _io: Host,
            _site: SiteConfig,
            _profile: HardwareProfile,
            _allowlist: EgressAllowlist,
            *,
            candidates: tuple[CandidatePin, ...],
            unserved: tuple[UnservedPin, ...],
            candidate: CandidatePin | None = None,
        ) -> weights.PullOutcome:
            del candidates, candidate
            raise OSError(30, "Read-only file system", "/data/models/gideon")

        code, out, err = apply(host, raising)
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("models: refuse — weights pull failed: OSError:", out)
        self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))

    def test_unloadable_models_after_render_fails_before_pull(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())

        def remove_lock_before_models(name: str) -> None:
            if name == "models":
                del host.files[str(ROOT / LOCK_NAME)]

        with report.observe_stages(remove_lock_before_models):
            code, out, _ = apply(host)
        self.assertEqual(code, 1)
        line, = (line for line in out.splitlines() if line.startswith("models: refuse"))
        row = report.read_row(line)
        assert row is not None
        self.assertEqual(row.fix, f"{MODELS_LOCK_FIX} Then re-run apply.")
        self.assertNotIn("Correct models.lock, then re-run apply.", out)
        self.assertEqual(host.pull_calls, [])
        self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))

    def test_unloadable_egress_fails_before_pull(self) -> None:
        files = base_files()
        bad_path = "/fixture/egress.yaml"
        files[bad_path] = "version: nope\n"
        host = ApplyHost(healthy_commands(), files)
        code, out, _ = apply(host, egress_path=bad_path)
        self.assertEqual(code, 1)
        line, = (line for line in out.splitlines() if line.startswith("models: refuse"))
        row = report.read_row(line)
        assert row is not None
        self.assertEqual(row.fix, f"{egress.ALLOWLIST_FIX} Then re-run apply.")
        self.assertNotIn("Correct config/egress.yaml", out)
        self.assertEqual(host.pull_calls, [])
        self.assertNotIn(RECREATE_POSTGRES, argv_calls(host))


class ServedFingerprint(unittest.TestCase):
    def test_probe_commands_are_part_of_verify(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        with patch.object(tls, "certificate_address_problem", wraps=tls.certificate_address_problem) as check:
            code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        check.assert_not_called()
        self.assertEqual([
            call for call in argv_calls(host)
            if call[:2] == ("openssl", "s_client") or "-fingerprint" in call or "-checkip" in call
        ], [HANDSHAKE, SERVED_FP, PLACED_FP])

    def test_verify_passes_the_configured_address_to_ingress(self) -> None:
        render_inputs = replace(_EXAMPLE_INPUTS, site=replace(_EXAMPLE_INPUTS.site, https_address=ADDRESS))
        files = base_files()
        files[SITE] += f"\nhttps_address: {ADDRESS}\n"
        host = ApplyHost(healthy_commands(render_inputs=render_inputs), files)
        with address_origin_response() as connection, patch.object(tls, "probe_ingress", wraps=tls.probe_ingress) as probe:
            code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        probe.assert_called_once()
        self.assertEqual(probe.call_args.args, (host, render_inputs.site.hostname))
        self.assertEqual(probe.call_args.kwargs["address"], ADDRESS)
        connection.request.assert_called_once_with("GET", "/grafana", headers={"Host": ADDRESS})
        calls = argv_calls(host)
        self.assertEqual(calls.count(address_check_argv(ADDRESS)), 1)
        self.assertLess(calls.index(address_check_argv(ADDRESS)), calls.index(PULL))


class VerifyModelListing(unittest.TestCase):
    """A converge proves General is listed, as the evaluation identity sees it, before writing its record."""

    def test_verify_passes_when_general_appears_after_the_manifest_stage(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.frontend.model_listings = [(LEGAL_PIPE_ID,), (GENERAL_MODEL_ID, LEGAL_PIPE_ID)]

        with patch.object(host.frontend, "request", wraps=host.frontend.request) as request:
            code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(
            f"{_VERIFY_GENERAL_ROW}, model servers healthy 0 s after start; "
            "turn readers read 1 generation(s) in opensearch, 1 generation(s) in qdrant",
            out.splitlines(),
        )
        self.assertEqual(host.frontend.listed_model_ids, [(LEGAL_PIPE_ID,), (GENERAL_MODEL_ID, LEGAL_PIPE_ID)])
        self.assertEqual(
            [call.args[:2] for call in request.call_args_list if call.args[1] in {"/ready", "/api/models"}],
            [("GET", "/ready"), ("GET", "/api/models"), ("GET", "/ready"), ("GET", "/api/models")],
        )
        self.assertIn(f"{RENDERED}/applied.yaml", host.files)

    def test_verify_refuses_when_general_never_appears(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.frontend.model_listings = [(LEGAL_PIPE_ID,)]
        sleeps: list[float] = []

        code, out, err = apply(host, sleep_calls=sleeps)

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("apply-manifest: ok", out)
        self.assertIn(
            f"verify: refuse — Open WebUI live model listing /api/models did not show {GENERAL_MODEL_ID} "
            f"after 30 readings. Fix: {stack.logs_fix(RENDERED, 'open-webui')}",
            out.splitlines(),
        )
        self.assertEqual(sum(sleeps), 60.0)
        self.assertEqual(host.frontend.listed_model_ids, [(LEGAL_PIPE_ID,)] * 31)
        self.assertEqual(host.grafana.calls, [])
        self.assertEqual(stages(out)[-3:], ["apply-manifest", "verify", "clear"])
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_missing_eval_key_at_verify_names_apply_in_both_forms(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        key_path = str(secrets.secret_path("gideon_eval_api_key"))

        def apply_with_key_loss(host: ApplyHost) -> tuple[int, str, str]:
            request = host.frontend.request

            def lose_key(method: str, path: str, body: object | None = None) -> Response:
                if path == "/ready" and host.frontend.listed_model_ids:
                    del host.files[key_path]
                return request(method, path, body)

            with patch.object(host.frontend, "request", side_effect=lose_key):
                return apply(host)

        for installed, command in ((False, "sudo python3 -m gideon apply"), (True, "gideon apply")):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = ApplyHost(healthy_commands(), base_files())
                code, out, err = apply_with_key_loss(host)

                self.assertEqual((code, err), (1, ""), out)
                self.assertIn("apply-manifest: ok", out)
                self.assertIn(
                    f"verify: refuse — Secret file is missing: {key_path}. "
                    f"Fix: Run {command} to mint the evaluation API key.",
                    out.splitlines(),
                )
                self.assertEqual(host.frontend.listed_model_ids, [(GENERAL_MODEL_ID, LEGAL_PIPE_ID)])
                self.assertEqual(host.grafana.calls, [])
                self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_no_gpu_apply_keeps_the_verify_row_and_only_bootstrap_lists(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        host.commands[PS] = done(PS, stdout=running_rows(render_inputs=inputs(EXAMPLE, no_gpu=True)))

        code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(
            [line for line in out.splitlines(keepends=True) if line.startswith("verify:")],
            [f"{_VERIFY_READY_ROW}; turn readers read 1 generation(s) in opensearch, 1 generation(s) in qdrant\n"],
        )
        self.assertEqual(host.frontend.listed_model_ids, [()])


class NoGpuModeSwitch(unittest.TestCase):
    def test_no_gpu_verify_keeps_the_single_default_wait(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        rendered = inputs(EXAMPLE, no_gpu=True)
        host.commands[PS] = done(
            PS,
            stdout=running_rows(render_inputs=rendered),
        )
        sleeps: list[float] = []
        code, out, _ = apply(host, sleep_calls=sleeps)
        self.assertEqual(code, 0, out)
        self.assertEqual(argv_calls(host).count(PS), 3)
        disrupted = ", ".join(name for name in service_names(rendered) if name in TURN_PATH_SERVICES)
        self.assertIn(f"(disrupted services: {disrupted})", out)
        self.assertNotIn("model servers healthy", out)
        self.assertLessEqual(len(sleeps), _VERIFY_ATTEMPTS - 1)
        # Only stores and verify read generations on this host without Legal.
        self.assertEqual(host.matters_stores.events.count("record read"), 2)
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        self.assertEqual(
            [event for event in host.lock_log if event[1] == model_lock],
            [("take", model_lock), ("release", model_lock)],
        )
        self.assertNotIn("Legal's description", out)

    def test_switching_mode_removes_and_restores_gpu_rendered_files(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())

        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        host.commands[PS] = done(
            PS,
            stdout=running_rows(render_inputs=inputs(EXAMPLE, no_gpu=True)),
        )
        gpu_unit_disables = (
            ("systemctl", "disable", "--now", SYSTEMCTL_ACTIVE_DRILL_RETRY[-1]),
            ("systemctl", "disable", "--now", Path(SYSTEMCTL_LINK_DRILL_RETRY[-1]).name),
            ("systemctl", "disable", "--now", "gideon-eval-nightly.timer"),
            ("systemctl", "disable", "--now", "gideon-eval-nightly.service"),
            ("systemctl", "disable", "--now", "gideon-eval-weekly.timer"),
            ("systemctl", "disable", "--now", "gideon-eval-weekly.service"),
        )
        for argv in gpu_unit_disables:
            host.commands[argv] = done(argv)
        host.calls.clear()

        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        for argv in gpu_unit_disables:
            self.assertIn(argv, argv_calls(host))
        self.assertNotIn(f"{RENDERED}/grafana/dashboards/gpu.json", host.files)
        self.assertNotIn("dcgm-exporter", yaml.safe_load(host.files[f"{RENDERED}/compose.yaml"])["services"])
        self.assertNotIn("dcgm-exporter:9400", host.files[f"{RENDERED}/prometheus/prometheus.yml"])
        # The registry and pull stages judge the rendered stack's images: the
        # exporter's pin is neither probed nor verified on a no-GPU host, since
        # compose pull never fetches it (the acceptance VM's first install).
        dcgm_ref = PUBLIC_REF.replace("/caddy@", "/dcgm-exporter@").replace(CADDY_DIGEST, _DIGESTS["dcgm-exporter"])
        self.assertNotIn(manifest_inspect(dcgm_ref, insecure=False), argv_calls(host))
        self.assertNotIn(image_inspect(dcgm_ref), argv_calls(host))

        del host.files[os.fspath(nogpu.NO_GPU_PATH)]
        host.commands[PS] = done(PS, stdout=running_rows())
        host.calls.clear()

        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(SYSTEMCTL_ENABLE_DRILL_RETRY, argv_calls(host))
        self.assertIn(f"{RENDERED}/grafana/dashboards/gpu.json", host.files)
        self.assertIn("dcgm-exporter", yaml.safe_load(host.files[f"{RENDERED}/compose.yaml"])["services"])
        self.assertIn("dcgm-exporter:9400", host.files[f"{RENDERED}/prometheus/prometheus.yml"])
        self.assertIn(manifest_inspect(dcgm_ref, insecure=False), argv_calls(host))
        self.assertIn(image_inspect(dcgm_ref), argv_calls(host))


class NewStages(unittest.TestCase):
    """The stages this release adds: secrets, stores, start, apply-manifest, timers."""

    def test_stores_stage_prepares_and_checks_the_pgbackrest_stanza(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        calls = argv_calls(host)
        self.assertIn(PG_UID, calls)
        self.assertIn(PG_GID, calls)
        self.assertIn(PG_STANZA_CREATE, calls)
        self.assertIn(PG_CHECK, calls)
        self.assertIn(PG_INFO, calls)
        self.assertLess(calls.index(PG_UID), calls.index(PG_STANZA_CREATE))
        self.assertLess(calls.index(PG_STANZA_CREATE), calls.index(PG_CHECK))
        self.assertLess(calls.index(PG_CHECK), calls.index(PG_ARCHIVE_HISTORY))
        self.assertLess(calls.index(PG_ARCHIVE_HISTORY), calls.index(PG_INFO))
        self.assertIn("pgBackRest stanza gideon current; archiving verified", out)
        self.assertIn(f"repository cipher {REPOSITORY_CIPHER}", out)
        self.assertNotIn(report.next_step("backup run --full"), out)
        space = _EXAMPLE_INPUTS.profile.embedding_space
        assert space is not None
        name = matters.generation_name(space.id)
        self.assertIn(f"matters {name}: created and live", out)
        self.assertEqual(host.matters_rows[name].state, "live")
        read = next(
            index for index, (_, sql) in enumerate(host.inputs)
            if "SELECT row_to_json(generation) FROM public.index_generations" in (sql or "")
        )
        self.assertLess(calls.index(PG_CHECK), read)
        self.assertLess(read, calls.index(UP))
        # Generated secrets are chowned to the service group as they are written;
        # the repository is the stores stage's one chown.
        self.assertEqual(
            [call for call in host.chown_calls if not call[0].startswith("/etc/gideon/secrets/")],
            [(REPOSITORY_PATH, 1234, 2345)],
        )

    def test_first_apply_mints_and_renders_passphrase_and_names_the_full_backup(self) -> None:
        files = base_files()
        path = str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))
        self.assertNotIn(path, files)
        commands = healthy_commands()
        commands[PG_INFO] = done(PG_INFO, stdout=info_json(2))
        host = ApplyHost(commands, files)
        code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"repository cipher {REPOSITORY_CIPHER}; repository holds no backup", out)
        self.assertEqual(out.splitlines()[-1], report.next_step("backup run --full"))
        passphrase = host.files[path].strip()
        self.assertRegex(passphrase, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(host.write_modes[path], 0o440)
        self.assertEqual(host.files[f"{RENDERED}/postgres/env"], f"{REPOSITORY_PASSPHRASE_ENV}={passphrase}\n")
        self.assertNotIn(passphrase, out + err)
        self.assertNotIn(passphrase, str(argv_calls(host)))

    def test_stores_refuses_a_failed_history_archive_before_info(self) -> None:
        commands = healthy_commands()
        commands[PG_ARCHIVE_HISTORY] = done(PG_ARCHIVE_HISTORY, 1, stderr="fictitious history archive failure")
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1, out)
        self.assertIn("stores: refuse — pgBackRest timeline history archive failed", out)
        self.assertIn("fictitious history archive failure", out)
        self.assertIn(report.command("logs postgres"), out)
        calls = argv_calls(host)
        self.assertEqual(calls[calls.index(PG_CHECK) + 1], PG_ARCHIVE_HISTORY)
        self.assertNotIn(PG_INFO, calls)
        self.assertNotIn(UP, calls)

    def test_stores_refuses_unreadable_or_plain_repository(self) -> None:
        for reading, fix in ((info_json(99), str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))), (info_json(cipher="none"), report.apply_fix())):
            with self.subTest(reading=reading):
                commands = healthy_commands()
                commands[PG_INFO] = done(PG_INFO, stdout=reading)
                host = ApplyHost(commands, base_files())
                code, out, _ = apply(host)
                self.assertEqual(code, 1, out)
                self.assertIn("stores: refuse", out)
                self.assertIn(fix, out)
                self.assertNotIn(UP, argv_calls(host))
                self.assertNotIn(report.next_step("backup run --full"), out)

    def test_empty_repository_does_not_print_next_step_if_a_later_stage_fails(self) -> None:
        commands = healthy_commands()
        commands[PG_INFO] = done(PG_INFO, stdout=info_json(2))
        commands[UP] = done(UP, 1, stderr="fictitious start failure")
        code, out, _ = apply(ApplyHost(commands, base_files()))
        self.assertEqual(code, 1, out)
        self.assertIn("repository holds no backup", out)
        self.assertIn("start: refuse", out)
        self.assertNotIn(report.next_step("backup run --full"), out)

    def test_matters_refusal_stops_the_stores_stage_before_start(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.matters_stores.unconfirmed_fields.add("kb_id")
        with patch.object(matters, "ensure_generation", wraps=matters.ensure_generation) as ensure:
            code, out, _ = apply(host)
        self.assertEqual(code, 1, out)
        ensure.assert_called_once()
        self.assertIn("stores: refuse", out)
        self.assertIn("qdrant payload index kb_id could not be confirmed", out)
        self.assertIn(report.command("index report"), out)
        self.assertIn(report.command("apply"), out)
        self.assertNotIn(UP, argv_calls(host))
        self.assertNotIn("start:", out)
        self.assertNotIn("verify:", out)
        self.assertEqual({row.state for row in host.matters_rows.values()}, {"building"})
        self.assertNotIn("record make live", host.matters_stores.events)
        self.assertNotIn(backuplock.MATTERS_LOCK.path, host.locks)
        self.assertIn(("release", backuplock.MATTERS_LOCK.path), host.lock_log)

    def test_stores_waits_for_the_switch_and_releases_after_the_generation_check(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        path = backuplock.MATTERS_LOCK.path
        holder = backuplock.Record("fixture promotion", os.getpid() + 1, START).to_json()
        host.locks[path] = holder
        pauses: list[float] = []

        def finish(seconds: float) -> None:
            self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
            self.assertFalse(host.matters_stores.events)
            self.assertEqual(host.locks.pop(path), holder)
            pauses.append(seconds)

        code, out, err = apply(host, now=START, on_sleep=finish)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(len(pauses), 1)
        self.assertIn("record make live", host.matters_stores.events)
        # Verify reads the generations again after the stores stage has returned.
        self.assertGreater(len(host.generation_locks), 1)
        self.assertTrue(all(path in held for held in host.generation_locks[:-1]))
        self.assertNotIn(path, host.generation_locks[-1])
        self.assertEqual([entry for entry in host.lock_log if entry[1] == path], [
            ("take", path), ("take", path), ("release", path), ("take", path), ("release", path),
        ])
        self.assertFalse(host.locks)

    def test_stores_releases_an_ordinary_claim_on_interrupt_and_keeps_a_nested_claim(self) -> None:
        path = backuplock.MATTERS_LOCK.path
        host = ApplyHost(healthy_commands(), base_files())
        run = host.run

        def interrupted(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "FROM public.index_generations" in (kwargs.get("input") or ""):
                self.assertIn(path, host.locks)
                raise KeyboardInterrupt
            return run(argv, **kwargs)

        with patch.object(host, "run", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            apply(host)
        self.assertIn(("release", path), host.lock_log)
        self.assertFalse(host.locks)

        host = ApplyHost(healthy_commands(), base_files())
        parent = backuplock.Record("fixture parent", os.getpid(), START).to_json()
        host.locks[path] = parent
        code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(host.locks, {path: parent})
        self.assertNotIn(("release", path), host.lock_log)

    def test_stores_refuses_inaccessible_matters_lock_without_sleeping_or_reading_a_generation(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        take = host.take_lock

        def denied(path: PathLike, record: str) -> str | None:
            if path == backuplock.MATTERS_LOCK.path:
                raise PermissionError("fictitious access failure")
            return take(path, record)

        with patch.object(host, "take_lock", side_effect=denied):
            code, out, err = apply(host, on_sleep=self.fail)
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("stores: refuse", out)
        self.assertIn("Repair access to the matters lock", out)
        self.assertIn(report.command("apply"), out)
        self.assertFalse(host.matters_stores.events)
        self.assertFalse(host.locks)

    def test_stores_refuses_a_long_check_before_the_generation_read(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        path = backuplock.MATTERS_LOCK.path
        holder = backuplock.Record("fixture promotion", os.getpid() + 1, START)
        host.locks[path] = holder.to_json()
        pauses: list[float] = []
        code, out, err = apply(host, now=START, sleep_calls=pauses)
        self.assertEqual((code, err), (1, ""), out)
        row = next(line for line in out.splitlines() if line.startswith("stores: refuse"))
        self.assertIn(f"matters lock is held by {holder.command}", row)
        self.assertIn(f"Wait for {holder.command} to finish", row)
        self.assertIn(report.command("apply"), row)
        self.assertEqual(sum(pauses), MATTERS_LOCK_WAIT_SECONDS)
        self.assertFalse(host.matters_stores.events)
        self.assertNotIn(UP, argv_calls(host))
        self.assertEqual(host.locks, {path: holder.to_json()})

    def test_failed_points_check_starts_every_service_refuses_at_verify_and_rechecks_on_retry(self) -> None:
        for installed in (True, False):
            with self.subTest(installed=installed), command_form(installed):
                host = ApplyHost(healthy_commands(), base_files())
                host.matters_stores.points = [{"kb_id": "invented-matter", "doc_id": "a" * 64}]
                host.matters_stores.ignored_deletes["qdrant"] = 2
                code, out, err = apply(host)
                self.assertEqual((code, err), (1, ""), out)
                name, = host.matters_rows
                self.assertEqual(host.matters_rows[name].state, "building")
                self.assertIn("stores: ok", out)
                self.assertIn(f"matters {name}: held, points unchecked", out)
                self.assertIn(UP, argv_calls(host))
                started = ", ".join(service for service in service_names(_EXAMPLE_INPUTS) if service not in store_services())
                self.assertIn(f"start: ok — recreated {started}: first apply", out)
                self.assertIn("apply-manifest: ok", out)
                self.assertIn(f"verify: refuse — matters {name}: held, points unchecked", out)
                self.assertIn("still have points after two deletes", out)
                self.assertIn(
                    f"Fix: Run {report.command('index level --repair')}, then run {report.command('apply')} again.", out,
                )
                self.assertNotIn("timers:", out)
                self.assertNotIn("record:", out)
                self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)
                self.assertNotIn(f"{RENDERED}/applied.yaml", host.writes)
                self.assertNotIn("record make live", host.matters_stores.events)
                self.assertNotIn("record ask", host.matters_stores.events)

                code, out, err = apply(host)
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn(f"matters {name}: made live; points:", out)
                self.assertEqual(host.matters_stores.events.count("record bindings"), 2)
                self.assertEqual(host.matters_stores.events.count("record ask"), 1)
                self.assertEqual(host.matters_rows[name].state, "live")
                self.assertEqual(host.matters_stores.points, [])
                self.assertEqual(host.files[f"{RENDERED}/applied.yaml"], host.files[f"{RENDERED}/manifest.yaml"])

    def test_verify_reports_its_own_failure_before_the_held_generation(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.turn_reader_authorized = False
        host.matters_stores.points = [{"kb_id": "invented-matter", "doc_id": "a" * 64}]
        host.matters_stores.ignored_deletes["qdrant"] = 2
        code, out, _ = apply(host)
        self.assertEqual(code, 1, out)
        self.assertIn("held, points unchecked", out)
        self.assertIn("verify: refuse — the lexical store's turn reader cannot sign in", out)
        self.assertNotIn("--repair", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_stanza_mismatch_refuses_before_the_frontend_starts(self) -> None:
        commands = healthy_commands()
        commands[PG_STANZA_CREATE] = done(
            PG_STANZA_CREATE,
            1,
            stderr="ERROR: archive info files do not match the database",
        )
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("stores: refuse", out)
        self.assertIn("sudo python3 -m gideon restore --from staging", out)
        self.assertIn(f"move {REPOSITORY_PATH} aside", out)
        self.assertNotIn(RECREATE_OPEN_WEBUI, argv_calls(host))

    def test_break_glass_password_prints_once_on_the_run_that_generates_it(self) -> None:
        files = base_files()
        del files["/etc/gideon/secrets/gideon_admin_password"]
        del files["/etc/gideon/secrets/grafana_admin_password"]
        host = ApplyHost(healthy_commands(), files)
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        lines = [line for line in out.splitlines() if "into the office password manager now" in line]
        self.assertEqual(len(lines), 2)
        written = host.files["/etc/gideon/secrets/gideon_admin_password"].strip()
        admin_lines = [PRINT_ONCE_LINE.fullmatch(line) for line in lines]
        self.assertTrue(all(match is not None for match in admin_lines))
        admin_match = next(
            match for match in admin_lines if match is not None and "gideon-admin" in match.string
        )
        self.assertEqual(admin_match.group("value"), written)
        grafana_written = host.files["/etc/gideon/secrets/grafana_admin_password"].strip()
        grafana_match = next(
            match for match in admin_lines if match is not None and GRAFANA_ADMIN_USER in match.string
        )
        self.assertEqual(grafana_match.group("value"), grafana_written)
        self.assertEqual(host.write_modes["/etc/gideon/secrets/gideon_admin_password"], 0o440)
        self.assertIn("secrets: ok — created generated secrets:", out)
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertNotIn("password manager", out)
        self.assertIn("secrets: ok — no generated secret was missing", out)

    def test_wrapper_refuses_missing_print_once_password_before_writing_any_secret(self) -> None:
        print_once = [secret.name for secret in secrets.SECRET_REGISTRY if secret.print_once]
        ordinary = next(secret.name for secret in secrets.SECRET_REGISTRY if secret.kind == "password" and not secret.print_once)
        for missing in print_once:
            with self.subTest(missing=missing):
                files = base_files()
                for name in print_once:
                    files[str(secrets.secret_path(name))] = f"fictitious-standing-{name}\n"
                del files[str(secrets.secret_path(missing))]
                files.pop(str(secrets.secret_path(ordinary)), None)
                host = ApplyHost(healthy_commands(), files)
                value = "fictitious-minted-password"
                with (
                    patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}),
                    patch.object(secrets, "mint_password", return_value=value) as mint,
                ):
                    code, out, err = apply(host)
                self.assertEqual(code, 1, out + err)
                self.assertEqual(stages(out), ["preconditions", "secrets"])
                self.assertIn("secrets: refuse", out)
                self.assertIn(str(secrets.secret_path(missing)), out)
                self.assertIn("The box administrator must run gideon apply", out)
                self.assertIn("office password manager", out)
                self.assertNotIn(value, out + err)
                for name in print_once:
                    self.assertNotIn(f"fictitious-standing-{name}", out + err)
                self.assertFalse(any(PRINT_ONCE_LINE.fullmatch(line) for line in (out + err).splitlines()))
                self.assertEqual(host.files, files)
                self.assertEqual(host.writes, [])
                mint.assert_not_called()

    def test_wrapper_applies_when_print_once_passwords_already_exist(self) -> None:
        files = base_files()
        print_once = {str(secrets.secret_path(secret.name)): files[str(secrets.secret_path(secret.name))]
                      for secret in secrets.SECRET_REGISTRY if secret.print_once}
        ordinary = next(secret.name for secret in secrets.SECRET_REGISTRY if secret.kind == "password" and not secret.print_once)
        path = str(secrets.secret_path(ordinary))
        files.pop(path, None)
        host = ApplyHost(healthy_commands(), files)
        with patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}):
            code, out, err = apply(host)
        self.assertEqual(code, 0, out + err)
        self.assertIn(path, host.writes)
        self.assertTrue(host.files[path].strip())
        self.assertEqual({name: host.files[name] for name in print_once}, print_once)
        self.assertFalse(any(PRINT_ONCE_LINE.fullmatch(line) for line in (out + err).splitlines()))

    def test_migration_failure_refuses_in_stores_before_the_frontend_starts(self) -> None:
        commands = healthy_commands()
        commands[PSQL_MIGRATION] = done(PSQL_MIGRATION, 1, stderr="ERROR: syntax error")
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("stores: refuse", out)
        self.assertIn("0001_audit_log.sql", out)
        self.assertNotIn(RECREATE_OPEN_WEBUI, argv_calls(host))
        self.assertNotIn(UP, argv_calls(host))
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_frontend_refusal_stops_before_verify_and_records_nothing(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        original = host.frontend.request

        def failing(method: str, path: str, body: object | None = None) -> Response:
            if path == "/api/v1/groups/create":
                return Response(500, {"detail": "boom"})
            return original(method, path, body)

        host.frontend.request = failing  # type: ignore[method-assign]
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertRegex(out, r"apply-manifest: refuse — group [^\n]+HTTP 500")
        self.assertIn("HTTP 500", out)
        self.assertIn("logs open-webui", out)
        self.assertNotIn(HANDSHAKE, argv_calls(host))
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)
        self.assertNotIn("sk-", out)
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        self.assertIn(("release", model_lock), host.lock_log)
        self.assertNotIn(model_lock, host.locks)

    def test_manifest_stage_converges_reader_after_ready_and_before_loading(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        order = Mock()
        with (
            patch.object(owui, "wait_ready", wraps=owui.wait_ready) as ready,
            patch.object(stores, "converge_owui_reader", wraps=stores.converge_owui_reader) as reader,
            patch.object(stores, "converge_owui_owner_change", wraps=stores.converge_owui_owner_change) as owner,
            patch.object(owui, "load_manifest", wraps=owui.load_manifest) as loaded,
        ):
            order.attach_mock(ready, "ready")
            order.attach_mock(reader, "reader")
            order.attach_mock(owner, "owner")
            order.attach_mock(loaded, "load")
            code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        reader.assert_called_once_with(host, RENDERED)
        owner.assert_called_once_with(host, RENDERED)
        self.assertEqual([call[0] for call in order.mock_calls[:4]], ["ready", "reader", "owner", "load"])
        row = next(line for line in out.splitlines() if line.startswith("apply-manifest: ok"))
        self.assertTrue(row.endswith("; frontend reader grants are current; frontend owner change is current"), row)

    def assert_owner_change_closed(self, host: ApplyHost) -> None:
        sql = [statement or "" for _, statement in host.inputs]
        disable = sql.index(f"ALTER ROLE {owuiowner.CALLER} NOLOGIN;\n")
        self.assertIn("pg_terminate_backend", sql[disable + 1])
        self.assertIn(f"usename = '{owuiowner.CALLER}'", sql[disable + 1])
        self.assertEqual([statement for statement in sql if owuiowner.FUNCTION in statement], [stores._owner_revoke_sql()])
        self.assertNotIn(f"ALTER ROLE {owuiowner.CALLER} LOGIN;\n", sql)

    def test_owner_change_refusal_precedes_manifest_load_and_push(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        problem = report.Problem("Fixture owner privileges differ", stack.logs_fix(RENDERED, "postgres"))
        with (
            patch.object(stores, "converge_owui_owner_change", return_value=problem) as owner,
            patch.object(owui, "load_manifest", wraps=owui.load_manifest) as loaded,
            patch.object(owui, "bootstrap", wraps=owui.bootstrap) as pushed,
        ):
            code, out, err = apply(host)
        self.assertEqual((code, err), (1, ""), out)
        owner.assert_called_once_with(host, RENDERED)
        loaded.assert_not_called()
        pushed.assert_not_called()
        self.assertIn(report.stage_line(report.StageResult("apply-manifest", False, problem.problem, problem.fix)), out)
        self.assertNotIn("verify:", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_reader_refusal_stops_manifest_before_loading_or_pushing(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        problem = report.Problem("Fixture catalog differs at public.fixture_table.id", stack.logs_fix(RENDERED, "open-webui"))
        with (
            patch.object(stores, "converge_owui_reader", return_value=problem) as reader,
            patch.object(owui, "load_manifest", wraps=owui.load_manifest) as loaded,
            patch.object(owui, "bootstrap", wraps=owui.bootstrap) as pushed,
        ):
            code, out, err = apply(host)
        self.assertEqual((code, err), (1, ""), out)
        reader.assert_called_once_with(host, RENDERED)
        self.assert_owner_change_closed(host)
        loaded.assert_not_called()
        pushed.assert_not_called()
        row = report.stage_line(report.StageResult("apply-manifest", False, problem.problem, problem.fix))
        self.assertIn(row, out.splitlines())
        self.assertNotIn("verify:", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_manifest_readiness_refusal_does_not_converge_reader(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        problem = owui.ReadyResult(False, "Fixture frontend is not ready", stack.logs_fix(RENDERED, "open-webui"))
        with (
            patch.object(owui, "wait_ready", return_value=problem),
            patch.object(stores, "converge_owui_reader", wraps=stores.converge_owui_reader) as reader,
            patch.object(owui, "load_manifest", wraps=owui.load_manifest) as loaded,
        ):
            code, out, err = apply(host)
        self.assertEqual((code, err), (1, ""), out)
        self.assertIn("apply-manifest: refuse — Fixture frontend is not ready", out)
        reader.assert_not_called()
        self.assert_owner_change_closed(host)
        loaded.assert_not_called()

    def test_manifest_stage_reports_removals_and_minting(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.frontend.functions.append({"id": "hand_added"})
        host.frontend.functions.append({"id": "gideon-branch-gate"})
        site = load_site(EXAMPLE).config
        models = load_models_lock(ROOT / "models.lock").lock
        assert site is not None and models is not None
        profile = models.profile(site.hardware_profile)
        assert profile is not None
        generator = profile.model("generator")
        assert generator is not None
        served_name = generator.serve.served_name
        host.frontend.models.append({"id": served_name, "base_model_id": None})
        banner_id = "moon-library"
        banner_text = "The moon library has moved to a new crater."
        host.frontend.banners.append({
            "id": banner_id,
            "type": "info",
            "content": banner_text,
            "dismissible": True,
            "timestamp": BANNER_TIMESTAMP,
        })
        code, out, err = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn("removed functions: hand_added, gideon-branch-gate", out)
        manifest_row = next(line for line in out.splitlines() if line.startswith("apply-manifest: ok"))
        self.assertIn(f"removed models: {served_name}", manifest_row)
        self.assertIn(f"removed banners: {banner_id}", manifest_row)
        self.assertIn("minted secrets: gideon_admin_api_key, gideon_eval_api_key", out)
        self.assertNotIn(banner_text, out + err)
        self.assertEqual(host.write_modes["/etc/gideon/secrets/gideon_admin_api_key"], 0o440)
        self.assertEqual(
            [item["id"] for item in host.frontend.functions],
            [LEGAL_PIPE_ID, LEGAL_COPY_ID],
        )
        self.assertEqual([item["id"] for item in host.frontend.models], [GENERAL_MODEL_ID, LEGAL_PIPE_ID])
        self.assertEqual(host.frontend.banners, [])
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        line = _EXAMPLE_INPUTS.profile.corpus_line or lockfile.DEFAULT_LINE_WORD
        self.assertIn(
            "apply-manifest: ok — frontend state matches the manifest; Legal's description is its "
            f"fixed text because no live case-law generation names a lockfile on line {line!r} "
            "in this checkout; frontend reader grants are current; frontend owner change is current\n", out,
        )

    def test_manifest_stage_holds_lock_through_coverage_read_and_push(self) -> None:
        (small, _), _ = test_corpus_coverage.coverage_fixtures()
        court_map = _EXAMPLE_INPUTS.courts
        assert court_map is not None
        sentence = coverage.build_coverage(small, court_map)
        host = ApplyHost(healthy_commands(), base_files())
        fixture_dir = test_corpus_coverage.FIXTURES / "corpus/lockfiles"
        for fixture in ((fixture_dir / f"{small.label}.yaml"), *(fixture_dir / small.label).iterdir()):
            path = ROOT / "corpus/lockfiles" / fixture.relative_to(fixture_dir)
            host.files[str(path)] = fixture.read_text(encoding="utf-8")
        self.assertEqual(apply(host)[0], 0)
        live = test_corpus_coverage.generation_row(small)
        host.matters_rows[live.gen_id] = live
        manifest_path = Path(RENDERED) / "open-webui/manifest.yaml"
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        take = backuplock.take_with_wait
        read = coverage.read_coverage
        bootstrap = owui.bootstrap
        sync = announcesync.sync

        def take_after_manifest(*args: Any, **kwargs: Any) -> backuplock.Outcome:
            if kwargs["lock"] == backuplock.ENGINE_LOCK:
                # The engine claim's bounded wait comes first, before any manifest read.
                loaded.assert_not_called()
            elif kwargs["lock"] == backuplock.MATTERS_LOCK and model_lock not in host.locks:
                loaded.assert_not_called()
            else:
                loaded.assert_called_once_with(host, manifest_path)
            return take(*args, **kwargs)

        def read_under_lock(*args: Any, **kwargs: Any) -> coverage.CoverageOutcome | report.Problem:
            self.assertIn(model_lock, host.locks)
            self.assertIn(backuplock.MATTERS_LOCK.path, host.locks)
            return read(*args, **kwargs)

        def push_under_lock(*args: Any, **kwargs: Any) -> owui.BootstrapReport:
            selected.assert_called_once_with(
                host, RENDERED, ROOT, _EXAMPLE_INPUTS.profile.corpus_line, command_path="apply",
            )
            self.assertIn(model_lock, host.locks)
            self.assertEqual(kwargs["legal_coverage"], sentence)
            return bootstrap(*args, **kwargs)

        def sync_after_release(*args: Any, **kwargs: Any) -> announcesync.SyncResult | report.Problem:
            pushed.assert_called_once()
            self.assertNotIn(model_lock, host.locks)
            return sync(*args, **kwargs)

        with (
            patch.object(owui, "load_manifest", wraps=owui.load_manifest) as loaded,
            patch.object(backuplock, "take_with_wait", side_effect=take_after_manifest) as waited,
            patch.object(coverage, "read_coverage", side_effect=read_under_lock) as selected,
            patch.object(owui, "bootstrap", side_effect=push_under_lock) as pushed,
            patch.object(announcesync, "sync", side_effect=sync_after_release) as synced,
        ):
            code, out, err = apply(host)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([call.kwargs["lock"].path for call in waited.call_args_list], [
            backuplock.ENGINE_LOCK.path, backuplock.MATTERS_LOCK.path, model_lock, backuplock.MATTERS_LOCK.path,
            backuplock.ANNOUNCEMENTS_SYNC_LOCK.path,
        ])
        self.assertNotIn(backuplock.MATTERS_LOCK.path, host.locks)
        synced.assert_called_once()
        manifest = yaml.safe_load(host.files[str(manifest_path)])
        fixed = next(model["meta"] for model in manifest["models"] if model["id"] == LEGAL_PIPE_ID)
        legal = next(model for model in host.frontend.models if model["id"] == LEGAL_PIPE_ID)
        self.assertEqual(legal["meta"], {**fixed, "description": f"{fixed['description']} {sentence}"})
        self.assertNotIn(sentence, out)
        row = next(line for line in out.splitlines() if line.startswith("apply-manifest:"))
        self.assertEqual(
            row, f"apply-manifest: ok — frontend state matches the manifest; Legal coverage is from {small.label}; "
            "frontend reader grants are current; frontend owner change is current",
        )
        code, out, err = apply(host)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(next(line for line in out.splitlines() if line.startswith("apply-manifest:")), row)

    def test_expired_matters_wait_at_the_coverage_read_refuses_and_releases_the_model_records_lock(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        path = backuplock.MATTERS_LOCK.path
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        holder = backuplock.Record("fixture promotion", os.getpid() + 1, START)
        take = backuplock.take_with_wait

        def held_at_the_coverage_read(*args: Any, **kwargs: Any) -> backuplock.Outcome:
            if kwargs["lock"] == backuplock.MATTERS_LOCK and model_lock in host.locks:
                host.locks[path] = holder.to_json()
            return take(*args, **kwargs)

        sleeps: list[float] = []
        with (
            patch.object(backuplock, "take_with_wait", side_effect=held_at_the_coverage_read),
            patch.object(coverage, "read_coverage", wraps=coverage.read_coverage) as read,
            patch.object(owui, "bootstrap", wraps=owui.bootstrap) as bootstrap,
        ):
            code, out, err = apply(host, now=START, sleep_calls=sleeps)

        self.assertEqual((code, err), (1, ""), out)
        row = next(line for line in out.splitlines() if line.startswith("apply-manifest:"))
        self.assertIn(f"apply-manifest: refuse — the matters lock is held by {holder.command}", row)
        self.assertIn(f"Wait for {holder.command} to finish", row)
        self.assertTrue(row.endswith(f"run {report.command('apply')} again."), row)
        self.assertEqual(sum(sleeps), MATTERS_LOCK_WAIT_SECONDS)
        read.assert_not_called()
        bootstrap.assert_not_called()
        self.assertEqual(host.locks, {path: holder.to_json()})
        self.assertIn(("release", model_lock), host.lock_log)
        self.assertNotIn("verify:", out)

    def test_expired_model_records_wait_refuses_before_the_corpus_read(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        holder = backuplock.Record("fictitious corpus install", os.getpid() + 1, START)
        host.locks[model_lock] = holder.to_json()
        sleeps: list[float] = []

        with patch.object(owui, "bootstrap", wraps=owui.bootstrap) as bootstrap:
            code, out, err = apply(host, now=START, sleep_calls=sleeps)

        self.assertEqual((code, err), (1, ""), out)
        row = next(line for line in out.splitlines() if line.startswith("apply-manifest:"))
        self.assertIn("apply-manifest: refuse — the model records lock is held by", row)
        self.assertIn(holder.command, row)
        self.assertIn(f"pid {holder.pid}", row)
        self.assertTrue(row.endswith(f"run {report.command('apply')} again."), row)
        self.assertEqual(sum(sleeps), backuplock.MODEL_RECORDS_WAIT_SECONDS)
        self.assertEqual(host.locks[model_lock], holder.to_json())
        # Only the stores stage read generations before the lock wait expired.
        self.assertEqual(host.matters_stores.events.count("record read"), 1)
        bootstrap.assert_not_called()
        self.assertNotIn("verify:", out)

    def test_manifest_stage_leaves_nested_model_records_lock_held(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        held = backuplock.Record("fictitious outer command", os.getpid(), START).to_json()
        host.locks[model_lock] = held

        code, out, err = apply(host, now=START)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([event for event in host.lock_log if event[1] == model_lock], [("take", model_lock)])
        self.assertEqual(host.locks[model_lock], held)

    def test_unreadable_corpus_record_refuses_before_bootstrap_and_releases_the_lock(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.coverage_error = done(PSQL_CORPUS_QUERY, 1, stdout="fictitious generation record reply")

        with patch.object(owui, "bootstrap", wraps=owui.bootstrap) as bootstrap:
            code, out, err = apply(host)

        self.assertEqual((code, err), (1, ""), out)
        self.assertIn(
            "apply-manifest: refuse — generation record read failed (exit 1) "
            f"Fix: {record.database_fix(RENDERED, 'apply')}", out,
        )
        self.assertNotIn("fictitious generation record reply", out)
        model_lock = backuplock.MODEL_RECORDS_LOCK.path
        self.assertIn(("release", model_lock), host.lock_log)
        self.assertNotIn(model_lock, host.locks)
        bootstrap.assert_not_called()
        self.assertNotIn("verify:", out)

    def test_manifest_stage_applies_the_standing_window_in_the_site_timezone(self) -> None:
        commands = healthy_commands()
        commands[PSQL_WINDOW_QUERY] = done(PSQL_WINDOW_QUERY, stdout=reply())
        host = ApplyHost(commands, base_files())
        code, out, err = apply(host, now=EVENT.at)
        banner_id = f"window-{KEY}-ahead"
        self.assertEqual((code, err), (0, ""), out)
        manifest_row = next(line for line in out.splitlines() if line.startswith("apply-manifest: ok"))
        zone = ZoneInfo(_EXAMPLE_INPUTS.site.office.timezone)
        holder = backuplock.parse(host.lock_records[1])
        assert holder is not None
        command_id = announcements.command_announcement(holder, None, EVENT.at, zone).id
        self.assertIn(f"added banners: {command_id}, {banner_id}", manifest_row)
        start, end = announcements.office_time(START, zone), announcements.office_time(END, zone)
        text = f"This system will be unavailable for maintenance from {start} until {end}."
        self.assertEqual(host.frontend.banners, [{
            "id": banner_id, "type": "info", "content": text, "dismissible": True, "timestamp": BANNER_TIMESTAMP,
        }])
        self.assertNotIn(text, out + err)
        calls = argv_calls(host)
        announce_read, manifest_read, clear_read = [
            index for index, call in enumerate(calls) if call == PSQL_WINDOW_QUERY
        ]
        self.assertLess(announce_read, calls.index(PSQL_MIGRATION))
        self.assertLess(calls.index(PSQL_MIGRATION), manifest_read)
        self.assertLess(manifest_read, clear_read)
        self.assertEqual(
            [timeout for command, timeout in host.timeouts if command == PSQL_WINDOW_QUERY],
            [announcesync._HOOK_TIMEOUT, None, announcesync._HOOK_TIMEOUT],
        )

    def test_manifest_retries_a_timer_post_between_its_post_and_read_back(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        self.assertEqual(apply(host)[0], 0)
        host.calls.clear()
        host.timeouts.clear()
        host.commands[PSQL_WINDOW_QUERY] = done(PSQL_WINDOW_QUERY, stdout=reply())
        request = host.frontend.request
        posts = 0

        def timer_post(method: str, path: str, body: object | None = None) -> Response:
            nonlocal posts
            response = request(method, path, body)
            if method == "POST" and path == BANNERS_ROUTE:
                posts += 1
                if posts == 1:
                    host.frontend.banners = []
            return response

        with (
            patch.object(host.frontend, "request", side_effect=timer_post),
            patch.object(owui, "bootstrap", wraps=owui.bootstrap) as bootstrap,
        ):
            code, out, err = apply(host, now=EVENT.at)

        self.assertEqual((code, err), (0, ""), out)
        bootstrap.assert_called_once()
        self.assertIsNone(bootstrap.call_args.kwargs.get("announcements"))
        self.assertEqual(posts, 2)
        identifier = f"window-{KEY}-ahead"
        self.assertIn(f"apply-manifest: ok — added banners: {identifier}", out)
        self.assertEqual([item["id"] for item in host.frontend.banners], [identifier])
        self.assertEqual([t for command, t in host.timeouts if command == PSQL_WINDOW_QUERY], [None, None])

    def test_manifest_stage_refuses_an_unreadable_record_without_touching_banners(self) -> None:
        commands = healthy_commands()
        commands[PSQL_WINDOW_QUERY] = done(PSQL_WINDOW_QUERY, stdout="fictitious unreadable reply")
        host = ApplyHost(commands, base_files())
        banner: dict[str, object] = {"id": "moon-library", "content": "The moon library has moved to a new crater."}
        host.frontend.banners.append(banner)
        code, out, err = apply(host)
        self.assertEqual((code, err), (1, ""))
        self.assertIn(
            "apply-manifest: refuse — maintenance window reader returned an unreadable event. "
            f"Fix: Run {report.command('apply')}, then retry.", out,
        )
        self.assertNotIn("verify:", out)
        self.assertNotIn("fictitious unreadable reply", out)
        self.assertEqual(host.frontend.banners, [banner])

    def _restored_onto_a_no_gpu_host(self, disable_stderr: str, load_state: str) -> ApplyHost:
        # The restored applied record names GPU-only units this host never linked.
        host = ApplyHost(healthy_commands(), base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        host.files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
        no_gpu_inputs = inputs(EXAMPLE, no_gpu=True)
        host.commands[PS] = done(PS, stdout=running_rows(render_inputs=no_gpu_inputs))
        for artifact in ARTIFACTS:
            if (
                not artifact.relative_path.startswith("systemd/")
                or not artifact.applies(_EXAMPLE_INPUTS)
                or artifact.applies(no_gpu_inputs)
            ):
                continue
            unit = Path(artifact.relative_path).name
            disable = ("systemctl", "disable", "--now", unit)
            host.commands[disable] = done(disable, 1, stderr=disable_stderr.format(unit=unit))
            show = ("systemctl", "show", "--property=LoadState", "--value", unit)
            host.commands[show] = done(show, stdout=f"{load_state}\n")
        host.calls.clear()
        host.writes.clear()
        return host

    def test_stale_unit_this_host_never_loaded_counts_as_disabled(self) -> None:
        host = self._restored_onto_a_no_gpu_host(
            "Failed to disable unit: Unit {unit} does not exist\n", "not-found"
        )
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(
            ("systemctl", "show", "--property=LoadState", "--value", "gideon-eval-nightly.timer"),
            argv_calls(host),
        )
        for unit in (SYSTEMCTL_ACTIVE_DRILL_RETRY[-1], Path(SYSTEMCTL_LINK_DRILL_RETRY[-1]).name):
            self.assertIn(("systemctl", "show", "--property=LoadState", "--value", unit), argv_calls(host))

    def test_stale_unit_disable_failure_on_a_loaded_unit_still_refuses(self) -> None:
        host = self._restored_onto_a_no_gpu_host("Failed to disable unit: Access denied\n", "loaded")
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn(f"timers: refuse — systemctl disable failed for {SYSTEMCTL_ACTIVE_DRILL_RETRY[-1]}", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.writes)

    def test_timer_that_will_not_activate_refuses_with_the_logs_fix(self) -> None:
        commands = healthy_commands()
        commands[SYSTEMCTL_ACTIVE] = done(SYSTEMCTL_ACTIVE, 3, stdout="inactive\n")
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("timers: refuse", out)
        source = Path(SYSTEMCTL_ACTIVE[-1]).stem.removeprefix("gideon-")
        self.assertIn(f"Fix: {stack.logs_fix(RENDERED, source)}", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)
        calls = argv_calls(host)
        self.assertLess(calls.index(SYSTEMCTL_RELOAD), calls.index(SYSTEMCTL_LINK_SERVICE))
        self.assertLess(calls.index(SYSTEMCTL_LINK_SERVICE), calls.index(SYSTEMCTL_ENABLE))

    def test_service_timer_and_stale_unit_log_reads_in_both_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = ApplyHost(healthy_commands(), base_files())
                host.grafana.status = 503
                code, out, err = apply(host)
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("verify: refuse"))
                self.assertIn("Grafana health endpoint returned HTTP 503", row)
                assert_logs_fix(self, row.partition(" Fix: ")[2], ("grafana",), PRODUCTION_STACK)

                commands = healthy_commands()
                commands[SYSTEMCTL_ACTIVE] = done(SYSTEMCTL_ACTIVE, 3, stdout="inactive\n")
                code, out, err = apply(ApplyHost(commands, base_files()))
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("timers: refuse"))
                source = Path(SYSTEMCTL_ACTIVE[-1]).stem.removeprefix("gideon-")
                assert_logs_fix(self, row.partition(" Fix: ")[2], (source,), PRODUCTION_STACK)

                stale = self._restored_onto_a_no_gpu_host("Failed to disable unit: Access denied\n", "loaded")
                code, out, err = apply(stale)
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("timers: refuse"))
                unit = SYSTEMCTL_ACTIVE_DRILL_RETRY[-1]
                assert_logs_fix(self, row.partition(" Fix: ")[2], (unit,), PRODUCTION_STACK)

    def test_person_stopped_timer_stays_stopped_and_is_reported(self) -> None:
        commands = healthy_commands()
        show = timer_show("gideon-eval-nightly.timer")
        commands[show] = done(
            show,
            stdout=(
                "ActiveState=inactive\nUnitFileState=enabled\n"
                "InactiveEnterTimestamp=Tue 2026-10-06 20:49:17 CDT\n"
            ),
        )
        enable = ("systemctl", "enable", f"{RENDERED}/systemd/gideon-eval-nightly.timer")
        commands[enable] = done(enable)
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        calls = argv_calls(host)
        self.assertIn(show, calls)
        self.assertIn(enable, calls)
        self.assertNotIn(SYSTEMCTL_ENABLE_NIGHTLY, calls)
        self.assertNotIn(SYSTEMCTL_ACTIVE_NIGHTLY, calls)
        self.assertIn(
            "left stopped: gideon-eval-nightly.timer (stopped 2026-10-06 20:49; "
            "resume: sudo systemctl start gideon-eval-nightly.timer)", out,
        )
        self.assertEqual(host.files[f"{RENDERED}/applied.yaml"], host.files[f"{RENDERED}/manifest.yaml"])
        for enabled, active in TIMER_STARTS:
            if enabled == SYSTEMCTL_ENABLE_NIGHTLY:
                continue
            self.assertIn(timer_show(active[-1]), calls)
            self.assertIn(enabled, calls)
            self.assertIn(active, calls)

    def test_person_stopped_timer_without_timestamp_reports_unknown_time(self) -> None:
        commands = healthy_commands()
        show = timer_show("gideon-eval-nightly.timer")
        commands[show] = done(
            show, stdout="ActiveState=inactive\nUnitFileState=enabled\nInactiveEnterTimestamp=\n"
        )
        enable = ("systemctl", "enable", f"{RENDERED}/systemd/gideon-eval-nightly.timer")
        commands[enable] = done(enable)
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn("left stopped: gideon-eval-nightly.timer (stopped time unknown;", out)
        self.assertNotIn(SYSTEMCTL_ACTIVE_NIGHTLY, argv_calls(host))

    def test_unreadable_timer_show_uses_existing_start_path(self) -> None:
        commands = healthy_commands()
        show = timer_show("gideon-eval-nightly.timer")
        commands[show] = done(show, 127)
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        calls = argv_calls(host)
        self.assertLess(calls.index(show), calls.index(SYSTEMCTL_ENABLE_NIGHTLY))
        self.assertIn(SYSTEMCTL_ACTIVE_NIGHTLY, calls)
        self.assertNotIn("left stopped:", out)

    def test_active_timers_keep_their_enable_and_is_active_calls(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        calls = argv_calls(host)
        self.assertLess(calls.index(SYSTEMCTL_LINK_WEEKLY), calls.index(timer_show(SYSTEMCTL_ACTIVE_WEEKLY[-1])))
        for enabled, active in TIMER_STARTS:
            self.assertLess(calls.index(timer_show(active[-1])), calls.index(enabled))
            self.assertLess(calls.index(enabled), calls.index(active))

    def test_verify_requires_the_frontend_to_report_ready(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        original = host.frontend.request
        seen: list[str] = []

        def flaky_ready(method: str, path: str, body: object | None = None) -> Response:
            if path == "/ready":
                seen.append(path)
                # Ready during the manifest stage's wait, then not during verify.
                return Response(200, {"status": len(seen) == 1})
            return original(method, path, body)

        host.frontend.request = flaky_ready  # type: ignore[method-assign]
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse", out)
        self.assertIn("/ready did not report status true", out)
        self.assertNotIn(f"{RENDERED}/applied.yaml", host.files)

    def test_verify_checks_grafana_after_the_frontend_and_names_its_logs_fix(self) -> None:
        host = ApplyHost(healthy_commands(), base_files())
        host.grafana.status = 503
        code, out, _ = apply(host)
        self.assertEqual(code, 1)
        self.assertIn("verify: refuse", out)
        self.assertIn("Grafana health endpoint returned HTTP 503", out)
        self.assertIn("logs grafana", out)
        self.assertEqual(host.grafana.calls[-1], ("GET", "/api/health"))
        # The health check carries no credential: the break-glass password is
        # read by `alerts test`, never by apply's verify.
        self.assertIsNone(host.grafana.credential)

    def test_stores_stage_waits_for_a_healthy_store_tier_only(self) -> None:
        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=ps_rows({"Service": "postgres", "State": "running", "Health": "starting"})),
            done(PS, stdout=ps_rows({"Service": "postgres", "State": "running", "Health": "healthy"})),
            done(PS, stdout=running_rows()),
        ]
        host = ApplyHost(commands, base_files())
        code, out, _ = apply(host)
        self.assertEqual(code, 0, out)
        self.assertIn(
            f"stores: ok — created roles: {', '.join(spec.name for spec in stores.ROLE_SPECS)}; created databases: "
            "openwebui, gideon; applied migrations: 0001_audit_log",
            out,
        )
        self.assertIn(
            f"gideon_retention, gideon_owners, gideon_holds, gideon_import, {owuiowner.CALLER}, {owuiowner.DEFINER}, "
            f"{stores.OWUI_READER_ROLE}; created databases:",
            out,
        )

    def test_store_tier_wait_uses_the_release_bound(self) -> None:
        rows = [json.loads(line) for line in running_rows().splitlines()]
        for row in rows:
            if row["Service"] == "qdrant":
                row["Health"] = "starting"
        host = ApplyHost({PS: done(PS, stdout=ps_rows(*rows))}, base_files())
        sleeps: list[float] = []

        ready, detail, service = wait_for_store_tier(host, RENDERED, sleeps.append)

        attempts = math.ceil(STORE_TIER_WAIT_SECONDS / _VERIFY_SLEEP_SECONDS)
        self.assertFalse(ready)
        self.assertIn("qdrant", detail)
        self.assertEqual(service, "qdrant")
        self.assertEqual(argv_calls(host).count(PS), attempts)
        self.assertEqual(sleeps, [_VERIFY_SLEEP_SECONDS] * (attempts - 1))
