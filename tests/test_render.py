"""Render contracts: host facts, artifacts, and the pure core."""

import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import stat as stat_module
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]
from forms_harness import host_without_units
from regenerate_render_fixtures import FIXED_SECRETS, fixture_lockfile_inputs

from gideon.cli import build_parser, main
from gideon.evaluation import challenger, command, runlists, window
from gideon.evaluation.evalset import SET_ROOT, EvalSetLoadResult
from gideon.host import gpus, nogpu, report, secrets, weights
from gideon.host.corpus.lockfile import read_lockfile_directory
from gideon.host.courts import load_court_map
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import (
    ImageLock,
    MirroredImagePin,
    load_image_lock,
    load_image_lock_text,
)
from gideon.host.index import matters
from gideon.host.lock import load_host_lock
from gideon.host.models import (
    GIGABYTE,
    HardwareProfile,
    MemoryRow,
    load_models_lock,
    select_profile,
)
from gideon.host.render import ARTIFACTS, RenderInputs, compose, render_all, systemd
from gideon.host.render.api import (
    API_COURTS_PATH,
    API_JOB_NAME,
    API_METRICS_JOB_NAME,
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    OPINION_INGRESS_PREFIX,
    OPINION_POLICY_HEADERS,
    OPINION_UNAVAILABLE_TEXT,
    api_base_url,
    api_health_url,
    opinion_ingress_matcher,
    opinion_upstream_address,
)
from gideon.host.render.caddy import CaddyfileArtifact
from gideon.host.render.ci import ci_compose_document
from gideon.host.render.command import (
    _GENERATED_SECRET_PLACEHOLDER,
    GENERATED_SECRETS_LABEL,
    RENDERED_DIRECTORY_MODE,
    AppliedManifest,
    FileChange,
    RecreateJudgment,
    SecretPart,
    compose_digests,
    gather_source_digests,
    gather_sources_digest,
    load_shipped_slices,
    manifest_document,
    read_applied_manifest,
    recreate_judgment,
    recreate_services,
    render_to_disk,
    run_render,
)
from gideon.host.render.compose import (
    NETWORK_NAME,
    PROJECT_NAME,
    ComposeArtifact,
    compose_top_level,
    network_members,
    network_name,
    service_blocks,
    service_images,
    service_names,
)
from gideon.host.render.consumers import secret_consumers
from gideon.host.render.drill import drill_compose_document
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.engine import (
    ENGINE_JOB_NAME,
    ENGINE_PORT,
    ENGINE_READY_SECONDS,
    ENGINE_SECRET_NAME,
    ENGINE_SERVICE_NAME,
    GENERATOR,
    INTEGRATION_NETWORK_NAME,
    MODEL_SERVERS,
    RERANK,
    engine_metrics_target,
)
from gideon.host.render.facts import FactsError, HostFacts, gather_facts
from gideon.host.render.grafana import (
    DASHBOARDS_MOUNT,
    GRAFANA_ADMIN_USER,
    GRAFANA_SUB_PATH,
    NOTIFICATION_LOG_RETENTION,
    ROWS_SECRET_NAME,
    GrafanaContactPointsArtifact,
    GrafanaOverviewArtifact,
    GrafanaRulesArtifact,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_JOB_NAME,
    OPENSEARCH_SERVICE_NAME,
    opensearch_health_url,
)
from gideon.host.render.owui import GENERAL_MODEL_ID, OWUI_COLLECTION_NAMES
from gideon.host.render.parse import PARSE_SHM_BYTES, parse_service_names
from gideon.host.render.pgbackrest import (
    PGDATA,
    REPOSITORY_CIPHER,
    REPOSITORY_PASSPHRASE_ENV,
    REPOSITORY_PASSPHRASE_NAME,
    REPOSITORY_PATH,
    STANZA,
    PgBackRestConfArtifact,
)
from gideon.host.render.prometheus import (
    BLACKBOX_TEMPLATE,
    DCGM_COUNTERS_MOUNT,
    DCGM_COUNTERS_PATH,
    DCGM_COUNTERS_TEMPLATE,
    BlackboxConfigArtifact,
    PrometheusConfigArtifact,
)
from gideon.host.render.qdrant import qdrant_read_token
from gideon.host.render.routeguard import (
    ROUTE_GUARD_MOUNT_DIR,
    ROUTE_GUARD_RENDERED_PATH,
    route_guard_import_path,
    route_guard_mount,
)
from gideon.host.render.scoretemplate import SCORE_TEMPLATE_PATH
from gideon.host.render.searxng import (
    SEARCH_HOP_PORT,
    SEARXNG_JOB_NAME,
    SEARXNG_SERVICE_NAME,
    searxng_health_url,
    searxng_upstream_address,
)
from gideon.host.render.services import declared_sources, internal_members
from gideon.host.render.services.caddy import CaddyService
from gideon.host.render.services.grafana import grafana_environment
from gideon.host.render.services.model_server import (
    ENGINE_ACCESS_LOG_EXCLUDED_PATHS,
    ENGINE_HEALTHCHECK,
    ENGINE_USAGE_SWITCHES,
    model_command,
    model_pin,
    model_service,
    model_wrapper,
)
from gideon.host.render.services.node_exporter import (
    BUILD_BOX_UNIT_PATTERN,
    TEXTFILE_DIRECTORY,
    UNIT_PATTERN,
)
from gideon.host.render.services.open_webui import OWUI_COMMAND
from gideon.host.render.services.postgres import POSTGRES_SHM_SIZE_BYTES
from gideon.host.render.worker import (
    MATTERS_GENERATION_PATTERN,
    METRICS_SECRET_NAME,
    WORKER_JOB_NAME,
    WORKER_SERVICE_NAME,
)
from gideon.host.render.yamlout import dump_fragment
from gideon.host.site import SiteConfig, load_site, load_site_text
from gideon.host.steps.site_dirs import _DIR_MODES
from gideon.host.sysio import Command, PathLike, RealHost
from gideon.status import record
from tools.exportboundary import absent_from_export, is_excluded

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
EGRESS = ROOT / "config/egress.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
TEMPLATE = "caddy/Caddyfile.tmpl"
HOP_TEMPLATE = "caddy/search-hop.caddyfile.tmpl"
PROMETHEUS_TEMPLATE = "prometheus/prometheus.yml.tmpl"
PERMISSIONS_TEMPLATE = "open-webui/permissions.yaml"
SERVICE_TEMPLATE = "systemd/gideon-users-reconcile.service.tmpl"
TIMER_TEMPLATE = "systemd/gideon-users-reconcile.timer.tmpl"
PG_BACKREST_TEMPLATE = "postgres/pgbackrest.conf.tmpl"
TEMPLATE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
)
SOURCE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.source_paths)
)


def artifact_source_texts() -> dict[str, str]:
    """Read declared artifact sources under the checkout root."""

    return {path: (ROOT / path).read_text() for path in SOURCE_PATHS}


def render_templates() -> dict[str, str]:
    """Build the render input map from templates and declared sources."""

    return {
        **{path: (ROOT / "compose" / path).read_text() for path in TEMPLATE_PATHS},
        **artifact_source_texts(),
    }


def artifact_source_files() -> dict[str, str]:
    """Seed a fake checkout with the artifact sources it declares."""

    return {str(ROOT / path): text for path, text in artifact_source_texts().items()}


FACTS = HostFacts(
    ("GPU-11111111-1111-1111-1111-111111111111", "GPU-22222222-2222-2222-2222-222222222222"),
    service_gid=4242,
)
NVIDIA_SMI_L = (
    "GPU 0: NVIDIA RTX PRO 6000 Blackwell Server Edition (UUID: GPU-aaaa)\n"
    "GPU 1: NVIDIA RTX PRO 6000 Blackwell Server Edition (UUID: GPU-bbbb)\n"
)


class FakeHost:
    """A command-and-file Host for the facts gatherer."""

    def __init__(
        self,
        *,
        commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        self.commands = dict(commands or {})
        self.files = dict(files or {})
        self.calls: list[tuple[str, ...]] = []
        self.reads: list[str] = []
        self.record_writes: list[tuple[str, str, int]] = []
        self.mkdirs: list[tuple[str, int, bool, bool]] = []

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
        del check, input, cwd, env, timeout
        command = tuple(argv)
        self.calls.append(command)
        return self.commands.get(command, subprocess.CompletedProcess(list(command), 127, "", ""))

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        del encoding
        key = os.fspath(path)
        self.record_writes.append((key, text, mode))
        self.files[key] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        self.mkdirs.append((os.fspath(path), mode, parents, exist_ok))

    def geteuid(self) -> int:
        return 0


def site(path: Path = EXAMPLE) -> SiteConfig:
    result = load_site(path)
    assert result.config is not None, result.errors
    return result.config


def inputs(site_path: Path = EXAMPLE, **overrides: object) -> RenderInputs:
    egress = load_egress_allowlist(ROOT / "config/egress.yaml").allowlist
    courts = load_court_map(ROOT / "courts.yaml").court_map
    assert courts is not None
    lock = load_host_lock(ROOT / "host.lock").lock
    images = load_image_lock(ROOT / "images.lock").lock
    models = load_models_lock(ROOT / "models.lock").lock
    site_config = site(site_path)
    assert lock is not None and images is not None and models is not None and egress is not None
    profile = select_profile(models, site_config.hardware_profile)
    assert isinstance(profile, HardwareProfile)
    base = RenderInputs(
        site=site_config,
        lock=lock,
        images=images,
        facts=FACTS,
        profile=profile,
        unserved=models.unserved,
        templates=render_templates(),
        release="fixture",
        secrets={
            "ldap_bind_password": "bind-$-'\"#password",
            "postgres_openwebui_password": "postgres-openwebui-password",
            "gideon_admin_password": "gideon-admin-password",
            "engine_api_key": "engine-api-key",
            "embed_api_key": "embed-api-key",
            "gideon_api_key": "gideon-api-key",
            EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
            REPOSITORY_PASSPHRASE_NAME: FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
            "searxng_secret_key": "searxng-secret-key",
            "qdrant_api_key": "qdrant-api-key",
            "qdrant_read_only_api_key": "qdrant-read-only-api-key",
            **(
                {"proxy_auth": "proxy-user:p@$$-'\"#password"}
                if site_path == SECOND
                else {}
            ),
        },
        checkout="/opt/gideon",
        source_digests=dict.fromkeys(declared_sources(), "sha256:" + "0" * 64),
        egress=egress,
        courts=courts,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def trial_inputs() -> RenderInputs:
    lock = load_models_lock(ROOT / "models.lock").lock
    assert lock is not None
    profile = lock.profile("1x32v-120d")
    assert profile is not None
    base = inputs()
    return replace(
        base,
        profile=profile,
        site=replace(base.site, hardware_profile=profile.name),
        facts=replace(base.facts, gpu_uuids=base.facts.gpu_uuids[:profile.requires.gpu.count]),
    )


class Facts(unittest.TestCase):
    SMI = ("nvidia-smi", "-L")

    def test_first_gather_records_nvidia_smi_order(self) -> None:
        group = ("getent", "group", "gideon")
        host = FakeHost(
            commands={
                self.SMI: subprocess.CompletedProcess(list(self.SMI), 0, NVIDIA_SMI_L, ""),
                group: subprocess.CompletedProcess(list(group), 0, "gideon:x:4242:\n", ""),
            }
        )
        self.assertEqual(gather_facts(host), HostFacts(("GPU-aaaa", "GPU-bbbb"), service_gid=4242))
        self.assertEqual(len(host.record_writes), 1)
        path, text, mode = host.record_writes[0]
        self.assertEqual(path, os.fspath(gpus.GPU_RECORD_PATH))
        self.assertEqual(mode, 0o644)
        self.assertTrue(text.startswith("#"))
        self.assertEqual(yaml.safe_load(text), {"gpus": ["GPU-aaaa", "GPU-bbbb"]})
        self.assertIn(
            (os.fspath(gpus.GPU_RECORD_PATH.parent), 0o755, True, True), host.mkdirs
        )

    def test_reordered_probe_keeps_recorded_positions(self) -> None:
        group = ("getent", "group", "gideon")
        host = FakeHost(
            commands={
                self.SMI: subprocess.CompletedProcess(
                    list(self.SMI), 0,
                    "GPU 0: X (UUID: GPU-bbbb)\nGPU 1: X (UUID: GPU-aaaa)\n", "",
                ),
                group: subprocess.CompletedProcess(list(group), 0, "gideon:x:4242:\n", ""),
            },
            files={os.fspath(gpus.GPU_RECORD_PATH): "gpus:\n  - GPU-aaaa\n  - GPU-bbbb\n"},
        )
        self.assertEqual(gather_facts(host), HostFacts(("GPU-aaaa", "GPU-bbbb"), 4242))
        self.assertEqual(host.record_writes, [])

    def test_missing_recorded_card_refuses_with_position_and_fix(self) -> None:
        group = ("getent", "group", "gideon")
        host = FakeHost(
            commands={
                self.SMI: subprocess.CompletedProcess(
                    list(self.SMI), 0, "GPU 0: X (UUID: GPU-aaaa)\n", ""
                ),
                group: subprocess.CompletedProcess(list(group), 0, "gideon:x:4242:\n", ""),
            },
            files={os.fspath(gpus.GPU_RECORD_PATH): "gpus:\n  - GPU-aaaa\n  - GPU-bbbb\n"},
        )
        facts = gather_facts(host)
        self.assertIsInstance(facts, FactsError)
        assert isinstance(facts, FactsError)
        for fragment in (str(gpus.GPU_RECORD_PATH), "GPU index 1", "GPU-bbbb"):
            self.assertIn(fragment, facts.problem)
        for fragment in (str(gpus.GPU_RECORD_PATH), "as root", "render --diff"):
            self.assertIn(fragment, facts.fix)
        self.assertEqual(host.record_writes, [])

    def test_malformed_record_refuses_by_file(self) -> None:
        group = ("getent", "group", "gideon")
        host = FakeHost(
            commands={
                self.SMI: subprocess.CompletedProcess(list(self.SMI), 0, NVIDIA_SMI_L, ""),
                group: subprocess.CompletedProcess(list(group), 0, "gideon:x:4242:\n", ""),
            },
            files={os.fspath(gpus.GPU_RECORD_PATH): "gpus: []\n"},
        )
        facts = gather_facts(host)
        self.assertIsInstance(facts, FactsError)
        assert isinstance(facts, FactsError)
        self.assertIn(str(gpus.GPU_RECORD_PATH), facts.problem)
        self.assertIn("render --diff", facts.fix)
        self.assertEqual(host.record_writes, [])

    def test_missing_service_group_refuses_with_the_service_user_fix(self) -> None:
        host = FakeHost(
            commands={
                self.SMI: subprocess.CompletedProcess(list(self.SMI), 0, NVIDIA_SMI_L, ""),
            }
        )
        facts = gather_facts(host)
        self.assertIsInstance(facts, FactsError)
        assert isinstance(facts, FactsError)
        self.assertIn("service-user", facts.fix)
        self.assertEqual(host.record_writes, [])
        self.assertNotIn(os.fspath(gpus.GPU_RECORD_PATH), host.reads)

    def test_absent_nvidia_smi_refuses_naming_the_driver_step(self) -> None:
        facts = gather_facts(FakeHost())
        self.assertIsInstance(facts, FactsError)
        assert isinstance(facts, FactsError)
        self.assertIn("nvidia-driver", facts.fix)
        self.assertIn("host provision --no-gpu", facts.fix)

    def test_no_gpu_facts_skip_nvidia_smi_and_keep_the_service_gid(self) -> None:
        group = ("getent", "group", "gideon")
        host = FakeHost(
            commands={
                group: subprocess.CompletedProcess(
                    list(group), 0, "gideon:x:4242:\n", ""
                )
            }
        )
        self.assertEqual(
            gather_facts(host, no_gpu=True),
            HostFacts((), service_gid=4242),
        )
        self.assertNotIn(self.SMI, host.calls)
        self.assertNotIn(os.fspath(gpus.GPU_RECORD_PATH), host.reads)
        self.assertEqual(host.record_writes, [])

    def test_failing_nvidia_smi_refuses_with_its_stderr(self) -> None:
        host = FakeHost(commands={self.SMI: subprocess.CompletedProcess(list(self.SMI), 9, "", "NVML: Driver/library version mismatch")})
        facts = gather_facts(host)
        assert isinstance(facts, FactsError)
        self.assertIn("version mismatch", facts.problem)


class Registry(unittest.TestCase):
    def test_artifacts_are_in_order_with_owners_and_modes(self) -> None:
        self.assertEqual(
            [artifact.relative_path for artifact in ARTIFACTS],
            [
                "compose.yaml",
                "prometheus/prometheus.yml",
                "blackbox/blackbox.yml",
                "grafana/ldap.toml",
                "grafana/provisioning/datasources/datasources.yaml",
                "grafana/provisioning/dashboards/provider.yaml",
                "grafana/provisioning/alerting/contact-points.yaml",
                "grafana/provisioning/alerting/policies.yaml",
                "grafana/provisioning/alerting/time-intervals.yaml",
                "grafana/provisioning/alerting/rules.yaml",
                "grafana/provisioning/plugins/plugins.yaml",
                "grafana/dashboards/overview.json",
                "grafana/dashboards/backup.json",
                "grafana/dashboards/gpu.json",
                "grafana/dashboards/retrieval.json",
                "grafana/dashboards/generation.json",
                "grafana/dashboards/gideon-evaluation.json",
                "grafana/dashboards/corpus.json",
                "grafana/dashboards/retention.json",
                "loki/config.yaml",
                "postgres/pgbackrest.conf",
                "postgres/env",
                "caddy/Caddyfile",
                "open-webui/env",
                "open-webui/manifest.yaml",
                "gideon-api/instruction.txt",
                API_COURTS_PATH,
                "model-servers/gideon_route_guard.py",
                SCORE_TEMPLATE_PATH,
                "searxng/settings.yml",
                "searxng/env",
                "gideon-egress/env",
                "searxng/logging.json",
                "opensearch/opensearch.yml",
                "opensearch/security/config.yml",
                "opensearch/security/internal_users.yml",
                "opensearch/security/roles_mapping.yml",
                "opensearch/security/roles.yml",
                "opensearch/security/action_groups.yml",
                "opensearch/security/tenants.yml",
                "systemd/gideon-users-reconcile.service",
                "systemd/gideon-users-reconcile.timer",
                "systemd/gideon-backup.service",
                "systemd/gideon-backup.timer",
                "systemd/gideon-backup-drill.service",
                "systemd/gideon-backup-drill.timer",
                "systemd/gideon-backup-drill-retry.service",
                "systemd/gideon-backup-drill-retry.timer",
                "systemd/gideon-backup-verify.service",
                "systemd/gideon-backup-verify.timer",
                "systemd/gideon-eval-nightly.service",
                "systemd/gideon-eval-nightly.timer",
                "systemd/gideon-eval-weekly.service",
                "systemd/gideon-eval-weekly.timer",
                "systemd/gideon-proposals-tally.service",
                "systemd/gideon-proposals-tally.timer",
                "systemd/gideon-upstream-watch.service",
                "systemd/gideon-upstream-watch.timer",
                "systemd/gideon-archive-push.service",
                "systemd/gideon-archive-push.timer",
                "systemd/gideon-retention-sweep.service",
                "systemd/gideon-retention-sweep.timer",
                "systemd/gideon-announcements-sync.service",
                "systemd/gideon-announcements-sync.timer",
                "systemd/gideon-attention-count.service",
                "systemd/gideon-attention-count.timer",
                "systemd/gideon-matters-switch.service",
                "systemd/gideon-matters-switch.timer",
                DCGM_COUNTERS_PATH,
            ],
        )
        self.assertEqual(ARTIFACTS[0].owners, ())
        self.assertEqual(ARTIFACTS[1].owners, ("prometheus",))
        self.assertEqual(ARTIFACTS[2].owners, ("blackbox-exporter",))
        self.assertEqual(ARTIFACTS[3].owners, ("grafana",))
        # ldap.toml carries a file reference, never the password: readable by
        # Grafana's own unprivileged user like every other rendered file.
        self.assertEqual(ARTIFACTS[3].mode, 0o644)
        self.assertEqual(ARTIFACTS[4].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[5].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[6].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[7].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[8].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[9].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[10].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[11].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[12].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[13].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[14].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[15].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[16].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[17].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[18].owners, ("grafana",))
        self.assertEqual(ARTIFACTS[19].owners, ("loki",))
        self.assertEqual(ARTIFACTS[20].owners, ("postgres",))
        self.assertEqual(ARTIFACTS[21].owners, ("postgres",))
        self.assertTrue(ARTIFACTS[21].secret)
        self.assertEqual(ARTIFACTS[21].mode, 0o600)
        self.assertEqual(ARTIFACTS[22].owners, ("caddy",))
        self.assertEqual(ARTIFACTS[23].owners, ("open-webui",))
        self.assertTrue(ARTIFACTS[23].secret)
        self.assertEqual(ARTIFACTS[23].mode, 0o600)
        self.assertEqual(ARTIFACTS[24].owners, ())
        self.assertEqual(ARTIFACTS[25].owners, (API_SERVICE_NAME,))
        self.assertEqual(ARTIFACTS[25].mode, 0o644)
        self.assertFalse(ARTIFACTS[25].secret)
        self.assertEqual(ARTIFACTS[26].owners, (API_SERVICE_NAME,))
        self.assertEqual(ARTIFACTS[26].mode, 0o644)
        self.assertFalse(ARTIFACTS[26].secret)
        self.assertEqual(
            ARTIFACTS[27].owners,
            tuple(member.service_name for member in MODEL_SERVERS),
        )
        self.assertEqual(ARTIFACTS[27].mode, 0o644)
        self.assertEqual(ARTIFACTS[28].owners, (RERANK.service_name,))
        self.assertEqual(ARTIFACTS[28].mode, 0o644)
        self.assertEqual(ARTIFACTS[29].owners, ("searxng",))
        self.assertEqual(ARTIFACTS[29].mode, 0o644)
        self.assertEqual(ARTIFACTS[30].owners, ("searxng",))
        self.assertTrue(ARTIFACTS[30].secret)
        self.assertEqual(ARTIFACTS[30].mode, 0o600)
        self.assertEqual(ARTIFACTS[31].relative_path, "gideon-egress/env")
        self.assertEqual(ARTIFACTS[31].owners, ("gideon-egress",))
        self.assertTrue(ARTIFACTS[31].secret)
        self.assertEqual(ARTIFACTS[31].mode, 0o600)
        self.assertEqual(ARTIFACTS[32].relative_path, "searxng/logging.json")
        self.assertEqual(ARTIFACTS[32].owners, ("searxng",))
        self.assertFalse(ARTIFACTS[32].secret)
        self.assertEqual(ARTIFACTS[32].mode, 0o644)
        self.assertEqual(ARTIFACTS[-1].owners, ("dcgm-exporter",))
        self.assertEqual(ARTIFACTS[-1].mode, 0o644)
        self.assertTrue(
            all(
                artifact.mode == 0o644
                for artifact in ARTIFACTS
                if artifact.relative_path
                not in {"postgres/env", "grafana/ldap.toml", "open-webui/env", "searxng/env", "gideon-egress/env"}
            )
        )


class Compose(unittest.TestCase):
    def test_node_exporter_reads_the_status_directory_through_the_host_mount(self) -> None:
        self.assertEqual(TEXTFILE_DIRECTORY, f"/host{record.DIRECTORY}")
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                exporter = yaml.safe_load(ComposeArtifact().emit(rendered_inputs))["services"]["node-exporter"]
                self.assertIn("/:/host:ro,rslave", exporter["volumes"])
                self.assertEqual(
                    [arg for arg in exporter["command"] if arg.startswith("--collector.textfile.directory=")],
                    [f"--collector.textfile.directory={TEXTFILE_DIRECTORY}"],
                )

    def test_namespace_has_no_service_fragment_re_exports(self) -> None:
        source = (ROOT / "gideon/host/render/compose.py").read_text()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    with self.subTest(line=node.lineno, name=alias.name):
                        self.assertIsNone(alias.asname)
        # Ruff's F401 is the half that fails a plain unused import.
        former_names = (
            "ENGINE_READY_SECONDS",
            "image_pin",
            "ENGINE_ACCESS_LOG_EXCLUDED_PATHS",
            "ENGINE_HEALTHCHECK",
            "ENGINE_USAGE_SWITCHES",
            "engine_command",
            "engine_service",
            "engine_wrapper",
            "grafana_environment",
            "BUILD_BOX_UNIT_PATTERN",
            "UNIT_PATTERN",
            "OWUI_COMMAND",
            "OWUI_ENV_FILE",
            "OWUI_HEALTHCHECK",
            "POSTGRES_HEALTHCHECK",
            "POSTGRES_SHM_SIZE_BYTES",
            "SEARXNG_HEALTHCHECK",
        )
        for name in former_names:
            with self.subTest(name=name):
                self.assertFalse(hasattr(compose, name))

    def test_networks_are_declared_in_project_internal_integration_order(self) -> None:
        networks = compose_top_level(inputs())["networks"]
        assert isinstance(networks, Mapping)
        self.assertEqual(
            networks,
            {
                NETWORK_NAME: {},
                INTERNAL_NETWORK_NAME: {"internal": True},
                INTEGRATION_NETWORK_NAME: {},
            },
        )
        self.assertEqual(
            tuple(networks),
            (NETWORK_NAME, INTERNAL_NETWORK_NAME, INTEGRATION_NETWORK_NAME),
        )

    def test_integration_members_follow_the_rendered_service_blocks(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu)
                blocks = service_blocks(rendered_inputs)
                joiners = tuple(
                    name
                    for name, block in blocks.items()
                    if isinstance(block, Mapping)
                    and INTEGRATION_NETWORK_NAME in block.get("networks", ())
                )
                for name, block in blocks.items():
                    assert isinstance(block, Mapping)
                    if name in parse_service_names():
                        self.assertNotIn("networks", block)
                    else:
                        self.assertIn("networks", block)
                self.assertTrue(set(parse_service_names()).isdisjoint(network_members(rendered_inputs, NETWORK_NAME)))
                self.assertEqual(joiners, () if no_gpu else (ENGINE_SERVICE_NAME,))
                self.assertEqual(
                    network_members(rendered_inputs, INTEGRATION_NETWORK_NAME), joiners
                )
                internal = network_members(rendered_inputs, INTERNAL_NETWORK_NAME)
                self.assertEqual(
                    set(internal),
                    set(internal_members(rendered_inputs)),
                )
                self.assertEqual(
                    internal, tuple(name for name in blocks if name in internal)
                )

    def test_network_names(self) -> None:
        networks = compose_top_level(inputs())["networks"]
        assert isinstance(networks, Mapping)
        for key in networks:
            self.assertEqual(network_name(key), f"{PROJECT_NAME}_{key}")

    def test_compose_digests_identify_each_network_definition(self) -> None:
        rendered_inputs = inputs()
        networks = compose_top_level(rendered_inputs)["networks"]
        assert isinstance(networks, Mapping)
        digests = compose_digests(rendered_inputs).top_level_parts.networks
        assert digests is not None
        self.assertEqual(tuple(digests), tuple(networks))
        for key, entry in networks.items():
            with self.subTest(network=key):
                self.assertIsInstance(entry, Mapping)
                self.assertEqual(
                    digests[key], hashlib.sha256(dump_fragment(entry).encode()).hexdigest()
                )

    def test_moved_network_definition_moves_the_static_part(self) -> None:
        """Every member of a moved network is then judged, so each is force-recreated.

        A stopped member Compose never recreates still points at the removed
        network and fails at ``up -d``, so the static part must cover the entries.
        """

        rendered_inputs = inputs()
        before = compose_digests(rendered_inputs).top_level_parts
        top_level = dict(compose_top_level(rendered_inputs))
        networks = top_level["networks"]
        assert isinstance(networks, Mapping)
        top_level["networks"] = {**networks, INTEGRATION_NETWORK_NAME: {"internal": True}}
        with mock.patch(
            "gideon.host.render.command.compose_top_level", return_value=top_level
        ):
            after = compose_digests(rendered_inputs).top_level_parts
        assert before.networks is not None and after.networks is not None
        self.assertNotEqual(before.static, after.static)
        self.assertNotEqual(
            before.networks[INTEGRATION_NETWORK_NAME], after.networks[INTEGRATION_NETWORK_NAME]
        )
        self.assertEqual(before.networks[NETWORK_NAME], after.networks[NETWORK_NAME])

    def test_frontend_command_is_explicit_in_production_and_drill_documents(self) -> None:
        documents = (
            yaml.safe_load(ComposeArtifact().emit(inputs())),
            drill_compose_document(inputs()),
        )
        for document in documents:
            with self.subTest(document=document):
                services = document["services"]
                assert isinstance(services, Mapping)
                frontend = services["open-webui"]
                assert isinstance(frontend, Mapping)
                command = frontend["command"]
                assert isinstance(command, list)
                self.assertEqual(command, list(OWUI_COMMAND))
                self.assertEqual(command[:2], ["bash", "start.sh"])
                self.assertEqual(command[2:6], ["--workers", "1", "--ws-per-message-deflate", "true"])
                self.assertEqual(command[-1], "--no-access-log")

    def test_only_postgres_and_parse_services_have_explicit_shared_memory(self) -> None:
        shared_memory = {
            "postgres": POSTGRES_SHM_SIZE_BYTES,
            **dict.fromkeys(parse_service_names(), PARSE_SHM_BYTES),
        }
        documents = [
            (name, yaml.safe_load(ComposeArtifact().emit(
                inputs(site_path, no_gpu=no_gpu, build_box=build_box)
            )))
            for name, site_path, no_gpu, build_box in FIXTURE_CASES
        ]
        documents.append(("drill", drill_compose_document(inputs())))
        for name, document in documents:
            services = document["services"]
            assert isinstance(services, Mapping)
            if name == "drill":
                self.assertTrue(set(parse_service_names()).isdisjoint(services))
            for service, block in services.items():
                with self.subTest(document=name, service=service):
                    assert isinstance(block, Mapping)
                    if service in shared_memory:
                        self.assertIs(type(block["shm_size"]), int)
                        self.assertEqual(block["shm_size"], shared_memory[service])
                        self.assertLess(
                            list(block).index("shm_size"), list(block).index("mem_limit")
                        )
                    else:
                        self.assertNotIn("shm_size", block)

    def test_no_gpu_omits_dcgm_but_gpu_hosts_keep_it(self) -> None:
        self.assertIn("dcgm-exporter", service_names(inputs()))
        self.assertNotIn("dcgm-exporter", service_names(inputs(no_gpu=True)))
        self.assertIn(DCGM_COUNTERS_PATH, render_all(inputs()).by_path)
        self.assertNotIn(DCGM_COUNTERS_PATH, render_all(inputs(no_gpu=True)).by_path)
        self.assertIn(ENGINE_SERVICE_NAME, service_names(inputs()))
        self.assertNotIn(ENGINE_SERVICE_NAME, service_names(inputs(no_gpu=True)))
        self.assertIn("gideon-api", service_names(inputs()))
        self.assertNotIn("gideon-api", service_names(inputs(no_gpu=True)))
        self.assertIn(WORKER_SERVICE_NAME, service_names(inputs()))
        self.assertIn(WORKER_SERVICE_NAME, service_names(inputs(no_gpu=True)))
        # The images apply pulls follow the rendered services, one per service.
        gpu_images = service_images(inputs())
        no_gpu_images = service_images(inputs(no_gpu=True))
        self.assertEqual(len(gpu_images), len(service_names(inputs())))
        self.assertEqual(len(no_gpu_images), len(service_names(inputs(no_gpu=True))))
        self.assertTrue(any("/dcgm-exporter@" in image for image in gpu_images))
        self.assertFalse(any("/dcgm-exporter@" in image for image in no_gpu_images))
        no_gpu = yaml.safe_load(ComposeArtifact().emit(inputs(no_gpu=True)))
        self.assertNotIn("dcgm-exporter", no_gpu["services"])
        self.assertNotIn(ENGINE_SERVICE_NAME, no_gpu["services"])

    def test_every_rendered_service_has_its_profile_memory_limit_at_the_end(self) -> None:
        for rendered_inputs in (inputs(), inputs(no_gpu=True)):
            with self.subTest(no_gpu=rendered_inputs.no_gpu):
                document = yaml.safe_load(ComposeArtifact().emit(rendered_inputs))
                services = document["services"]
                for name in service_names(rendered_inputs):
                    with self.subTest(service=name):
                        row = rendered_inputs.profile.memory_row(name)
                        self.assertIsNotNone(row)
                        assert row is not None
                        block = services[name]
                        self.assertIsInstance(block["mem_limit"], int)
                        self.assertEqual(block["mem_limit"], row.gb * GIGABYTE)
                        if "memswap_limit" in block:
                            self.assertEqual(
                                tuple(block)[-2:], ("mem_limit", "memswap_limit")
                            )
                        else:
                            self.assertEqual(next(reversed(block)), "mem_limit")

    def test_memory_table_names_equal_the_rendered_service_union(self) -> None:
        profile = inputs().profile
        rendered_names = set(service_names(inputs())) | set(service_names(inputs(no_gpu=True)))
        table_names = {row.service for row in profile.memory}
        self.assertEqual(table_names, rendered_names)

    def test_missing_rendered_memory_row_refuses_with_its_fix(self) -> None:
        rendered_inputs = inputs()
        service = service_names(rendered_inputs)[0]
        profile = replace(
            rendered_inputs.profile,
            memory=tuple(
                row for row in rendered_inputs.profile.memory if row.service != service
            ),
        )
        with self.assertRaises(ValueError) as caught:
            ComposeArtifact().emit(replace(rendered_inputs, profile=profile))
        message = str(caught.exception)
        self.assertIn("Cannot render Compose:", message)
        self.assertIn(f"service '{service}'", message)
        self.assertIn(f"memory.{service}.gb", message)
        self.assertTrue(message.endswith("then re-run render."))

    def test_missing_row_for_an_unrendered_service_refuses_on_every_host(self) -> None:
        # The table is release content, complete on every host: a no-GPU host
        # renders no engine, but a lock without the engine's row is refused
        # there too, so one lock is valid everywhere or nowhere.
        rendered_inputs = inputs(no_gpu=True)
        self.assertNotIn(ENGINE_SERVICE_NAME, service_names(rendered_inputs))
        profile = replace(
            rendered_inputs.profile,
            memory=tuple(
                row for row in rendered_inputs.profile.memory if row.service != ENGINE_SERVICE_NAME
            ),
        )
        with self.assertRaises(ValueError) as caught:
            ComposeArtifact().emit(replace(rendered_inputs, profile=profile))
        message = str(caught.exception)
        self.assertIn(f"service '{ENGINE_SERVICE_NAME}'", message)
        self.assertIn(f"memory.{ENGINE_SERVICE_NAME}.gb", message)
        self.assertTrue(message.endswith("then re-run render."))

    def test_unknown_memory_table_row_refuses_with_its_fix(self) -> None:
        rendered_inputs = inputs()
        extra = MemoryRow("fictitious-service", rendered_inputs.profile.memory[0].gb, None)
        profile = replace(
            rendered_inputs.profile,
            memory=(*rendered_inputs.profile.memory, extra),
        )
        with self.assertRaises(ValueError) as caught:
            ComposeArtifact().emit(replace(rendered_inputs, profile=profile))
        message = str(caught.exception)
        self.assertIn("fictitious-service", message)
        for service in service_names(rendered_inputs):
            self.assertIn(service, message)
        self.assertTrue(
            message.endswith(
                "Remove or rename the row in models.lock, then re-run render."
            )
        )

    def test_reranker_pin_requires_a_memory_row_on_every_host(self) -> None:
        base = inputs()
        profile = replace(
            base.profile,
            memory=tuple(row for row in base.profile.memory if row.service != RERANK.service_name),
        )
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                with self.assertRaises(ValueError) as caught:
                    ComposeArtifact().emit(replace(base, profile=profile, no_gpu=no_gpu))
                refusal = str(caught.exception)
                self.assertIn(f"has no memory row for service '{RERANK.service_name}'", refusal)
                self.assertIn(f"Add memory.{RERANK.service_name}.gb to models.lock", refusal)

    def test_trial_memory_table_refuses_a_row_for_an_unpinned_reranker(self) -> None:
        base = trial_inputs()
        document = yaml.safe_load(ComposeArtifact().emit(base))
        self.assertNotIn(RERANK.service_name, document["services"])
        reference_row = inputs().profile.memory_row(RERANK.service_name)
        assert reference_row is not None
        profile = replace(base.profile, memory=(*base.profile.memory, replace(reference_row, role=None)))
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                with self.assertRaises(ValueError) as caught:
                    ComposeArtifact().emit(replace(base, profile=profile, no_gpu=no_gpu))
                refusal = str(caught.exception)
                self.assertIn(f"profile {profile.name} pins no model for the roles of '{RERANK.service_name}'", refusal)
                self.assertIn(f"Remove memory.{RERANK.service_name} from models.lock", refusal)


class Engine(unittest.TestCase):
    def test_command_environment_device_volume_secret_and_healthcheck_follow_inputs(self) -> None:
        rendered_inputs = inputs()
        model = rendered_inputs.profile.model("generator")
        self.assertIsNotNone(model)
        assert model is not None
        service = model_service(rendered_inputs, GENERATOR)

        expected_command = [
            model.repo,
            "--revision",
            model.revision,
            "--served-model-name",
            model.serve.served_name,
            "--host",
            "0.0.0.0",
            "--port",
            str(ENGINE_PORT),
            "--disable-access-log-for-endpoints",
            ",".join(ENGINE_ACCESS_LOG_EXCLUDED_PATHS),
            "--middleware",
            route_guard_import_path(),
        ]
        for name, value in model.serve.flags.items():
            expected_command.append(f"--{name}")
            if value is not True:
                expected_command.append(str(value))
        self.assertEqual(service["command"], expected_command)
        self.assertEqual(service["command"], model_command(model, GENERATOR))
        command = service["command"]
        assert isinstance(command, list)
        for forbidden in (
            "--api-key",
            "--enable-prefix-caching",
            "--mamba-cache-mode",
            "--default-chat-template-kwargs",
            "--enable-log-requests",
            "--enable-log-outputs",
            "--disable-uvicorn-access-log",
        ):
            self.assertNotIn(forbidden, command)
        self.assertFalse(any("speculative" in argument for argument in command))

        expected_environment = dict(model.serve.env)
        expected_environment.update(ENGINE_USAGE_SWITCHES)
        expected_environment["TZ"] = rendered_inputs.site.office.timezone
        expected_environment["PYTHONPATH"] = ROUTE_GUARD_MOUNT_DIR
        self.assertEqual(service["environment"], expected_environment)
        self.assertNotIn("VLLM_API_KEY", expected_environment)
        self.assertEqual(
            service["devices"],
            [f"nvidia.com/gpu={FACTS.gpu_uuids[model.gpu]}"],
        )
        self.assertEqual(
            service["volumes"],
            [f"{weights.MODELS_ROOT}:{model.serve.env['HF_HOME']}:ro", route_guard_mount()],
        )
        self.assertEqual(service["secrets"], [ENGINE_SECRET_NAME])
        self.assertNotIn("ports", service)
        self.assertNotIn("group_add", service)
        self.assertNotIn("shm_size", service)
        self.assertNotIn("ipc", service)
        self.assertEqual(service["healthcheck"], dict(ENGINE_HEALTHCHECK))
        healthcheck = service["healthcheck"]
        assert isinstance(healthcheck, Mapping)
        self.assertEqual(healthcheck["start_period"], f"{ENGINE_READY_SECONDS}s")
        self.assertIn(f"127.0.0.1:{ENGINE_PORT}/health", healthcheck["test"][-1])
        self.assertEqual(
            model.serve.served_name,
            ENGINE_SERVICE_NAME,
        )
        manifest = yaml.safe_load(
            render_all(rendered_inputs).by_path["open-webui/manifest.yaml"].content
        )
        first_model = manifest["models"][0]
        self.assertEqual(first_model["id"], GENERAL_MODEL_ID)
        self.assertIsNone(first_model["base_model_id"])
        frontend = yaml.safe_load(ComposeArtifact().emit(rendered_inputs))["services"]["open-webui"]
        frontend_environment = frontend["environment"]
        self.assertEqual(frontend_environment["DEFAULT_MODELS"], first_model["id"])
        self.assertEqual(
            json.loads(frontend_environment["MODEL_ORDER_LIST"]),
            [model["id"] for model in manifest["models"]],
        )
        self.assertEqual(frontend_environment["TASK_MODEL_EXTERNAL"], GENERAL_MODEL_ID)
        self.assertEqual(urlsplit(frontend_environment["OPENAI_API_BASE_URLS"]).hostname, API_SERVICE_NAME)
        self.assertEqual(frontend_environment["OPENAI_API_BASE_URLS"], api_base_url())

    def test_wrapper_has_its_dollar_zero_element_so_arguments_start_at_the_repository(self) -> None:
        wrapper = model_wrapper("/run/secrets/engine_api_key", "vllm serve", GENERATOR)
        self.assertEqual(len(wrapper), 4)
        self.assertEqual(wrapper[:2], ["sh", "-c"])
        self.assertEqual(wrapper[3], ENGINE_SERVICE_NAME)
        self.assertIn('exec vllm serve "$@"', wrapper[2])
        self.assertIn("set -eu", wrapper[2])

    def test_wrapper_exports_a_temporary_secret_to_the_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "engine-key"
            secret.write_text("fixture-engine-key\n")
            server = sys.executable
            result = subprocess.run(
                model_wrapper(str(secret), server, GENERATOR)
                + [
                    "-c",
                    "import os; raise SystemExit(os.environ['VLLM_API_KEY'] != 'fixture-engine-key')",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrapper_refuses_absent_and_empty_secret_without_exec(self) -> None:
        server = sys.executable
        with tempfile.TemporaryDirectory() as directory:
            absent = Path(directory) / "absent-key"
            empty = Path(directory) / "empty-key"
            empty.write_text("")
            for secret in (absent, empty):
                with self.subTest(secret=secret):
                    result = subprocess.run(
                        model_wrapper(str(secret), server, GENERATOR) + ["-c", "raise SystemExit(23)"],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(result.returncode, 23)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                    self.assertIn(str(secret), result.stderr)

    def test_missing_generator_pin_gpu_and_home_refuse_with_fixes(self) -> None:
        rendered_inputs = inputs()
        model = model_pin(rendered_inputs, GENERATOR)
        with self.assertRaises(ValueError) as missing_model:
            model_service(
                replace(
                    rendered_inputs,
                    profile=replace(rendered_inputs.profile, models=()),
                ),
                GENERATOR,
            )
        self.assertIn("models.lock", str(missing_model.exception))

        with self.assertRaises(ValueError) as missing_gpu:
            model_service(
                replace(rendered_inputs, facts=HostFacts((), FACTS.service_gid)), GENERATOR
            )
        self.assertIn("nvidia-smi -L", str(missing_gpu.exception))
        self.assertIn("hardware-profile", str(missing_gpu.exception))

        without_home = replace(model.serve, env={key: value for key, value in model.serve.env.items() if key != "HF_HOME"})
        profile = replace(rendered_inputs.profile, models=(replace(model, serve=without_home),))
        with self.assertRaises(ValueError) as missing_home:
            model_service(replace(rendered_inputs, profile=profile), GENERATOR)
        self.assertIn("models.lock's serve.env", str(missing_home.exception))

    def test_missing_engine_image_pin_refuses_with_image_pin_shape(self) -> None:
        rendered_inputs = inputs()
        images = ImageLock(
            rendered_inputs.images.version,
            tuple(pin for pin in rendered_inputs.images.images if pin.name != "vllm-openai"),
        )
        with self.assertRaises(ValueError) as missing_pin:
            model_service(replace(rendered_inputs, images=images), GENERATOR)
        self.assertIn("vllm-openai", str(missing_pin.exception))

    def test_public_registry_reference_and_ingress_shape(self) -> None:
        text = ComposeArtifact().emit(inputs())
        self.assertIn('image: "ghcr.io/tnmd-fdo/caddy@sha256:', text)
        self.assertIn('- "0.0.0.0:443:443"', text)
        self.assertIn('file: "/etc/gideon/secrets/tls_key"', text)
        self.assertNotIn("80:80", text)
        self.assertIn('format: "raw"', text)
        self.assertIn('POSTGRES_PASSWORD_FILE: "/run/secrets/postgres_superuser_password"', text)
        self.assertIn('pg_isready', text)
        self.assertIn('image: "ghcr.io/tnmd-fdo/open-webui@sha256:', text)
        self.assertIn('image: "ghcr.io/tnmd-fdo/prometheus@sha256:', text)
        self.assertIn('127.0.0.1:9090:9090', text)
        self.assertIn('--storage.tsdb.retention.time=1y', text)
        self.assertIn('image: "ghcr.io/tnmd-fdo/node-exporter@sha256:', text)
        self.assertIn('pid: "host"', text)
        self.assertIn('--collector.systemd', text)
        self.assertIn('--path.rootfs=/host', text)
        self.assertIn(
            "--collector.systemd.unit-include="
            + BUILD_BOX_UNIT_PATTERN.replace("\\", "\\\\"),
            ComposeArtifact().emit(inputs(build_box=True)),
        )
        self.assertIn(
            "--collector.systemd.unit-include=" + UNIT_PATTERN.replace("\\", "\\\\"),
            text,
        )
        self.assertIn('"/:/host:ro,rslave"', text)
        self.assertIn('/run/dbus/system_bus_socket:/var/run/dbus/system_bus_socket:ro', text)
        # The systemd collector reaches D-Bus only outside Docker's default
        # AppArmor profile (Ubuntu's bus mediates callers by label).
        self.assertIn("apparmor=unconfined", text)
        self.assertIn('image: "ghcr.io/tnmd-fdo/grafana@sha256:', text)
        self.assertIn('GF_SERVER_ROOT_URL: "https://gideon.example.org/grafana/"', text)
        self.assertIn('GF_SERVER_SERVE_FROM_SUB_PATH: "true"', text)
        self.assertIn('GF_AUTH_LDAP_CONFIG_FILE: "/etc/grafana/ldap.toml"', text)
        self.assertIn('GF_SECURITY_ADMIN_USER: "grafana-admin"', text)
        self.assertIn('GF_SECURITY_ADMIN_PASSWORD__FILE: "/run/secrets/grafana_admin_password"', text)
        self.assertIn('GF_SMTP_STARTTLS_POLICY: "OpportunisticStartTLS"', text)
        self.assertIn(
            f'GF_UNIFIED_ALERTING_NOTIFICATION_LOG_RETENTION: "{NOTIFICATION_LOG_RETENTION}"',
            text,
        )
        self.assertIn('group_add:\n      - "4242"', text)
        self.assertIn('/data/observability/grafana:/var/lib/grafana', text)
        self.assertIn('/etc/gideon/rendered/grafana/provisioning:/etc/grafana/provisioning:ro', text)
        self.assertIn('/etc/gideon/rendered/grafana/dashboards:/etc/grafana/dashboards:ro', text)
        self.assertIn('/etc/gideon/rendered/grafana/ldap.toml:/etc/grafana/ldap.toml:ro', text)
        self.assertIn('/etc/gideon/ca.pem:/etc/ssl/certs/gideon-ca.pem:ro', text)
        self.assertIn('  grafana_admin_password:\n    file: "/etc/gideon/secrets/grafana_admin_password"', text)
        self.assertNotIn('  smtp_password:\n', text)
        self.assertEqual(grafana_environment(inputs())["GF_SECURITY_ADMIN_USER"], GRAFANA_ADMIN_USER)
        self.assertEqual(
            grafana_environment(inputs())["GF_UNIFIED_ALERTING_NOTIFICATION_LOG_RETENTION"],
            NOTIFICATION_LOG_RETENTION,
        )
        self.assertEqual(
            grafana_environment(inputs())["GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH"],
            DASHBOARDS_MOUNT + "/" + Path(GrafanaOverviewArtifact.relative_path).name,
        )
        self.assertTrue(grafana_environment(inputs())["GF_SERVER_ROOT_URL"].endswith(GRAFANA_SUB_PATH))
        self.assertNotIn("GF_SMTP_USER", grafana_environment(inputs()))
        smtp = grafana_environment(inputs(SECOND))
        self.assertEqual(smtp["GF_SMTP_STARTTLS_POLICY"], "MandatoryStartTLS")
        self.assertEqual(smtp["GF_SMTP_USER"], "gideon-relay")
        self.assertEqual(smtp["GF_SMTP_PASSWORD__FILE"], "/run/secrets/smtp_password")
        second_text = ComposeArtifact().emit(inputs(SECOND))
        self.assertIn('  smtp_password:\n    file: "/etc/gideon/secrets/smtp_password"', second_text)
        compose = yaml.safe_load(text)
        services = compose["services"]
        self.assertEqual(services["dcgm-exporter"]["devices"], ["nvidia.com/gpu=all"])
        self.assertEqual(services["dcgm-exporter"]["cap_add"], ["SYS_ADMIN"])
        self.assertEqual(services["dcgm-exporter"]["environment"]["TZ"], site().office.timezone)
        self.assertEqual(services["dcgm-exporter"]["command"], ["-f", DCGM_COUNTERS_MOUNT])
        self.assertEqual(
            services["dcgm-exporter"]["volumes"],
            [f"/etc/gideon/rendered/{DCGM_COUNTERS_PATH}:{DCGM_COUNTERS_MOUNT}:ro"],
        )
        self.assertIn(ROWS_SECRET_NAME, services["grafana"]["secrets"])
        self.assertNotIn(METRICS_SECRET_NAME, services["grafana"]["secrets"])
        postgres_exporter = services["postgres-exporter"]
        self.assertEqual(
            postgres_exporter["environment"],
            {
                "DATA_SOURCE_URI": "postgres:5432/gideon?sslmode=disable",
                "DATA_SOURCE_USER": "gideon_ro_metrics",
                "DATA_SOURCE_PASS_FILE": "/run/secrets/postgres_gideon_ro_metrics_password",
                "TZ": site().office.timezone,
            },
        )
        self.assertEqual(postgres_exporter["group_add"], [str(FACTS.service_gid)])
        self.assertEqual(postgres_exporter["secrets"], ["postgres_gideon_ro_metrics_password"])
        self.assertEqual(
            postgres_exporter["depends_on"],
            {"postgres": {"condition": "service_healthy"}},
        )
        self.assertEqual(
            services["cadvisor"]["command"],
            [
                "--docker_only=true",
                "--housekeeping_interval=30s",
                "--disable_metrics=advtcp,app,cpu_topology,cpuset,hugetlb,memory_numa,perf_event,process,referenced_memory,resctrl,sched,tcp,udp",
            ],
        )
        self.assertTrue(services["cadvisor"]["privileged"])
        self.assertEqual(
            services["cadvisor"]["volumes"],
            [
                "/:/rootfs:ro",
                "/var/run:/var/run:rw",
                "/sys:/sys:ro",
                "/var/lib/docker:/var/lib/docker:ro",
                "/dev/disk:/dev/disk:ro",
            ],
        )
        self.assertEqual(
            services["blackbox-exporter"]["command"],
            ["--config.file=/etc/blackbox_exporter/config.yml"],
        )
        self.assertEqual(
            services["blackbox-exporter"]["volumes"],
            [
                "/etc/gideon/rendered/blackbox/blackbox.yml:/etc/blackbox_exporter/config.yml:ro",
                "/etc/gideon/ca.pem:/etc/gideon/ca.pem:ro",
            ],
        )
        self.assertEqual(text.splitlines()[1], 'name: "gideon"')

    def test_pgbackrest_configuration_uses_each_site_retention_policy(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                config = site(site_path)
                text = PgBackRestConfArtifact().emit(inputs(site_path))
                self.assertIn("[global]", text)
                self.assertIn(f"repo1-path={REPOSITORY_PATH}", text)
                self.assertIn(f"repo1-cipher-type={REPOSITORY_CIPHER}", text)
                for line in text.splitlines():
                    if line.startswith("log-level-"):
                        self.assertIn(line.split("=", 1)[1], {"off", "error", "warn", "info", "detail"})
                self.assertIn("repo1-retention-full-type=time", text)
                self.assertIn(f"repo1-retention-full={config.backup.local_days}", text)
                self.assertIn("start-fast=y", text)
                self.assertIn("log-level-file=off", text)
                self.assertIn("log-level-console=warn", text)
                self.assertIn(f"[{STANZA}]", text)
                self.assertIn(f"pg1-path={PGDATA}", text)

        artifact = PgBackRestConfArtifact()
        self.assertEqual(artifact.relative_path, "postgres/pgbackrest.conf")
        self.assertEqual(artifact.mode, 0o644)
        self.assertEqual(artifact.owners, ("postgres",))

    def test_pgbackrest_configuration_names_missing_template(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            PgBackRestConfArtifact().emit(inputs(templates={}))
        self.assertIn(PG_BACKREST_TEMPLATE, str(ctx.exception))

    def test_loopback_registry_reference(self) -> None:
        text = ComposeArtifact().emit(inputs(SECOND))
        self.assertIn('image: "127.0.0.1:5000/caddy@sha256:', text)

    def test_unusable_registry_key_names_the_fix(self) -> None:
        bad = replace(site(), registry="http://user:pw@ghcr.io")
        with self.assertRaises(ValueError) as ctx:
            ComposeArtifact().emit(inputs(site=bad))
        self.assertIn("registry in /etc/gideon/site.yaml", str(ctx.exception))

    def test_drill_and_ci_registry_refusals_name_the_document_and_fix(self) -> None:
        rendered_inputs = inputs(site=replace(site(), registry="fictitious invalid registry"))
        for document, build in (
            ("drill Compose", drill_compose_document),
            ("CI Compose", ci_compose_document),
        ):
            with self.subTest(document=document):
                with self.assertRaises(ValueError) as caught:
                    build(rendered_inputs)
                self.assertEqual(
                    str(caught.exception),
                    f"Cannot render {document}: the registry key is not usable. "
                    "Correct registry in /etc/gideon/site.yaml, then re-run render.",
                )

    def test_unbuilt_built_pin_refuses_naming_the_build_tool(self) -> None:
        """A built pin at its `unbuilt` sentinels cannot render a reference."""

        text = (
            "version: 1\n"
            "images:\n"
            "  caddy:\n"
            "    source: docker.io/library/example:1.0\n"
            "    digest: sha256:" + "1" * 64 + "\n"
            "  open-webui:\n"
            "    source: docker.io/library/example:2.0\n"
            "    digest: sha256:" + "2" * 64 + "\n"
            "  prometheus:\n"
            "    source: docker.io/library/example:3.0\n"
            "    digest: sha256:" + "4" * 64 + "\n"
            "  node-exporter:\n"
            "    source: docker.io/library/example:4.0\n"
            "    digest: sha256:" + "5" * 64 + "\n"
            "  grafana:\n"
            "    source: docker.io/library/example:5.0\n"
            "    digest: sha256:" + "6" * 64 + "\n"
            "  postgres:\n"
            "    build: images/postgres\n"
            "    base: docker.io/library/example:18\n"
            "    base_digest: sha256:" + "3" * 64 + "\n"
            "    inputs_digest: unbuilt\n"
            "    digest: unbuilt\n"
        )
        images = load_image_lock_text(text).lock
        assert images is not None
        with self.assertRaises(ValueError) as ctx:
            ComposeArtifact().emit(inputs(images=images))
        self.assertIn("python3 -m tools.imagebuild postgres", str(ctx.exception))

    def test_missing_caddy_pin_refuses(self) -> None:
        images = ImageLock(
            1,
            (
                MirroredImagePin(
                    "other", "sha256:" + "0" * 64, "docker.io/library/other:1"
                ),
            ),
        )
        with self.assertRaises(ValueError) as ctx:
            ComposeArtifact().emit(inputs(images=images))
        self.assertIn("caddy", str(ctx.exception))


class Caddyfile(unittest.TestCase):
    def test_opinions_take_precedence_over_all_cleaned_paths_only_with_the_api(self) -> None:
        prefix = OPINION_INGRESS_PREFIX
        matcher = opinion_ingress_matcher()
        expected = [
            f"@opinion {matcher}",
            "@invalid_opinion {",
            f"expression `{{http.request.orig_uri}}.startsWith('{prefix}') || path('{prefix}*')`",
            f"not {matcher}",
            "}",
            "log_skip @invalid_opinion",
            "handle_errors {",
            f"@opinion_unavailable {matcher}",
            "handle @opinion_unavailable {",
            "header {",
            *(f'{key} "{value}"' for key, value in OPINION_POLICY_HEADERS.items()),
            'Content-Type "text/plain; charset=utf-8"',
            "}",
            f'respond "{OPINION_UNAVAILABLE_TEXT}" 503',
            "}",
            "}",
            "route {",
            "handle @opinion {",
            f"reverse_proxy {opinion_upstream_address()} {{",
            "flush_interval -1",
            "}",
            "}",
            "handle @invalid_opinion {",
            "header {",
            *(f'{key} "{value}"' for key, value in OPINION_POLICY_HEADERS.items()),
            "}",
            "respond 404",
            "}",
            "redir /grafana /grafana/",
            "handle /grafana/* {",
        ]
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                text = CaddyfileArtifact().emit(inputs(site_path))
                site = text.split("\nhttps://", 1)[1].split("\n}\n", 1)[0]
                rules = [line for line in site.splitlines() if not line.lstrip().startswith("#")]
                start = rules.index("\tlog {")
                end = rules.index("\t}", start)
                self.assertEqual([line.strip() for line in rules[end + 1:end + 1 + len(expected)]], expected)
                route = rules.index("\troute {")
                self.assertTrue(all(line.startswith("\t\t") for line in rules[route + 1:-1]))
                self.assertEqual(rules[-1], "\t}")
                self.assertLess(rules.index("\t\thandle /grafana/* {"), rules.index("\t\thandle @caller_url_fetch {"))
                self.assertLess(rules.index("\t\thandle @caller_url_fetch {"), rules.index("\t\thandle {"))
                self.assertEqual(text.count("log_skip "), 1)
                self.assertEqual(text.count(f"reverse_proxy {opinion_upstream_address()} "), 1)

        no_gpu = CaddyfileArtifact().emit(inputs(no_gpu=True))
        for word in (prefix, "@opinion", "@invalid_opinion", "log_skip", opinion_upstream_address()):
            self.assertNotIn(word, no_gpu)
        self.assertIn("\troute {\n\t\tredir /grafana /grafana/\n", no_gpu)

    def test_only_plain_opinion_targets_can_reach_the_proxy_and_write_an_access_line(self) -> None:
        prefix = OPINION_INGRESS_PREFIX
        passage = "abcdef01" * 8
        entry = prefix + passage
        for site_path in (EXAMPLE, SECOND):
            text = CaddyfileArtifact().emit(inputs(site_path))
            match_line, = [line.split() for line in text.splitlines() if line.lstrip().startswith("@opinion ")]
            name, kind, source, pattern = match_line
            self.assertEqual((name, kind, source), ("@opinion", "vars_regexp", "{http.request.orig_uri}"))
            self.assertTrue(pattern.startswith("^") and pattern.endswith("$"))
            self.assertIn(f"not {kind} {source} {pattern}", text)
            for path in (entry, entry + "/text"):
                for query in ("", "?", "?fixture=private&other=/more?words"):
                    with self.subTest(site=site_path.name, target=path + query):
                        self.assertIsNotNone(re.search(pattern, path + query))
            for target in (
                prefix, prefix + "planted-private-value", prefix + "Fixture v. Sample/Opinion",
                entry[:-1], prefix + passage.upper(), entry + "/", entry + "/text/", entry + "/extra",
                entry + "/text/extra", entry + "extra", entry + "%3Fprivate", entry + "%2Ftext",
                prefix + "%61" + passage[1:], prefix + "planted/../" + passage,
                prefix + "planted/../../grafana", prefix + "planted/../../api/v1/retrieval/process/url",
            ):
                with self.subTest(site=site_path.name, refused=target):
                    self.assertTrue(target.startswith(prefix))
                    self.assertIsNone(re.search(pattern, target))

    def test_unset_address_serves_the_hostname_alone(self) -> None:
        base = inputs()
        off = replace(base, site=replace(base.site, web=replace(base.site.web, search="off")))
        text = CaddyfileArtifact().emit(off)
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("https://")],
            [f"https://{base.site.hostname} {{"],
        )
        self.assertNotIn("default_sni", text)
        self.assertNotIn("$", text.replace(opinion_ingress_matcher(), ""))
        self.assertIn("auto_https disable_certs", text)
        self.assertIn("tls /etc/gideon/tls/cert.pem /run/secrets/tls_key", text)
        self.assertIn("max_size 2GB", text)
        self.assertIn("reverse_proxy open-webui:8080", text)
        self.assertIn("redir /grafana /grafana/", text)
        self.assertIn("handle /grafana/*", text)
        self.assertIn("reverse_proxy grafana:3000", text)
        self.assertIn("handle {", text)
        self.assertIn("metrics", text)
        self.assertIn("http://:2020", text)
        self.assertIn("metrics\n}", text)
        self.assertIn("flush_interval -1", text)
        self.assertNotIn("not yet installed", text)
        self.assertNotIn(":80\n", text)

    def test_unset_address_keeps_the_committed_caddyfiles(self) -> None:
        for name, no_gpu, build_box in (("example", False, True), ("no-gpu", True, False)):
            with self.subTest(fixture=name):
                base = inputs(no_gpu=no_gpu, build_box=build_box)
                self.assertEqual(base.site.https_address, "")
                text = CaddyfileArtifact().emit(base)
                self.assertEqual(text.encode(), (FIXTURES / name / "caddy/Caddyfile").read_bytes())

    def test_https_address_adds_one_origin_and_one_default_sni(self) -> None:
        base = inputs(SECOND)
        self.assertTrue(base.site.https_address)
        hostname = base.site.hostname
        site_line = f"https://{hostname} {{"
        both_origins = f"https://{hostname}, https://{base.site.https_address} {{"
        default_sni = f"\tdefault_sni {hostname}\n"
        for search in ("on", "off"):
            with self.subTest(search=search):
                enabled = replace(base.site, web=replace(base.site.web, search=search))
                set_text = CaddyfileArtifact().emit(replace(base, site=enabled))
                unset_text = CaddyfileArtifact().emit(
                    replace(base, site=replace(enabled, https_address=""))
                )
                self.assertEqual(
                    [line for line in set_text.splitlines() if line.startswith("https://")],
                    [both_origins],
                )
                self.assertEqual(set_text.count("default_sni"), 1)
                self.assertIn(default_sni, set_text[:set_text.index("\n}\n")])
                self.assertEqual(
                    set_text.replace(default_sni, "", 1).replace(both_origins, site_line, 1),
                    unset_text,
                )

    def test_search_hop_follows_ingress_and_passes_only_successful_json(self) -> None:
        address = f"http://:{SEARCH_HOP_PORT} {{"
        expected_hop = f"""{address}
\tlog {{
\t\toutput stdout
\t\tformat filter {{
\t\t\twrap json
\t\t\tfields {{
\t\t\t\trequest>uri regexp \\?.* ?redacted
\t\t\t}}
\t\t}}
\t}}
\treverse_proxy {searxng_upstream_address()} {{
\t\t@pass {{
\t\t\tstatus 2xx
\t\t\theader Content-Type application/json*
\t\t}}
\t\thandle_response @pass {{
\t\t\tcopy_response
\t\t}}
\t\thandle_response {{
\t\t\tabort
\t\t}}
\t}}
\thandle_errors {{
\t\tabort
\t}}
}}
"""
        for name, site_path in (("example", EXAMPLE), ("second-office", SECOND)):
            with self.subTest(site=site_path.name):
                base = inputs(site_path)
                enabled = replace(base.site, web=replace(base.site.web, search="on"))
                text = CaddyfileArtifact().emit(replace(base, site=enabled))
                self.assertNotIn("$", text.replace(opinion_ingress_matcher(), ""))
                self.assertEqual(text.count(f"\n{address}\n"), 1)
                self.assertEqual(text.count(f"reverse_proxy {searxng_upstream_address()}"), 1)
                main, _, hop_body = text.partition(f"\n{address}\n")
                fixture = (FIXTURES / name / "caddy/Caddyfile").read_text()
                self.assertEqual(main, fixture.partition(f"\n{address}\n")[0])
                hop_lines = [line for line in hop_body.splitlines() if not line.lstrip().startswith("#")]
                self.assertEqual("\n".join([address, *hop_lines]) + "\n", expected_hop)

    def test_search_off_renders_the_main_template_alone(self) -> None:
        base = inputs(SECOND)
        text = CaddyfileArtifact().emit(base)
        enabled = replace(base.site, web=replace(base.site.web, search="on"))
        with_search = CaddyfileArtifact().emit(replace(base, site=enabled))
        self.assertEqual(text, with_search.partition(f"\nhttp://:{SEARCH_HOP_PORT} {{\n")[0])
        self.assertNotIn(f":{SEARCH_HOP_PORT}", text)
        self.assertNotIn(SEARXNG_SERVICE_NAME, text)

    def test_search_hop_port_is_not_published(self) -> None:
        services = service_blocks(inputs())
        caddy = services[CaddyService.name]
        assert isinstance(caddy, Mapping)
        self.assertEqual(caddy["ports"], ["0.0.0.0:443:443"])
        for service, block in services.items():
            assert isinstance(block, Mapping)
            for port in block.get("ports", ()):
                ports = port.split("/", 1)[0].split(":")[-2:]
                self.assertNotIn(str(SEARCH_HOP_PORT), ports, service)

    def test_filter_encoder_redacts_whole_queries_on_all_logged_url_fields(self) -> None:
        fields = ("request>uri", "request>headers>Referer", "resp_headers>Location")
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                base = inputs(site_path)
                text = CaddyfileArtifact().emit(base)
                origins = [f"https://{base.site.hostname}"]
                if base.site.https_address:
                    origins.append(f"https://{base.site.https_address}")
                self.assertIn(f"{', '.join(origins)} {{", text)
                self.assertNotIn("$", text.replace(opinion_ingress_matcher(), ""))
                block_start = text.index("\tlog {\n")
                block_end = text.index("\n\t}\n", block_start) + len("\n\t}\n")
                block = text[block_start:block_end]
                lines = block.splitlines()
                self.assertIn("\t\tformat filter {", lines)
                self.assertIn("\t\t\twrap json", lines)
                self.assertNotIn("format json", block)
                self.assertNotIn("delete", block)
                self.assertNotIn("hash", block)
                self.assertNotIn("log_credentials", block)
                self.assertNotIn(";", block)
                self.assertNotIn("query", block)
                self.assertNotIn("replace", block)
                self.assertEqual(block.count("regexp "), 3)
                start = lines.index("\t\t\tfields {")
                end = lines.index("\t\t\t}", start)
                self.assertEqual(
                    lines[start + 1 : end],
                    [f"\t\t\t\t{field} regexp \\?.* ?redacted" for field in fields],
                )

    def test_proxy_warnings_leave_the_default_log_for_a_redacting_one(self) -> None:
        expected = [
            "\tlog default {",
            "\t\texclude http.handlers.reverse_proxy http.log.error",
            "\t}",
            "\tlog proxy {",
            "\t\tinclude http.handlers.reverse_proxy http.log.error",
            "\t\toutput stderr",
            "\t\tformat filter {",
            "\t\t\twrap json",
            "\t\t\tfields {",
            "\t\t\t\trequest>uri regexp \\?.* ?redacted",
            "\t\t\t\trequest>headers>Referer regexp \\?.* ?redacted",
            "\t\t\t}",
            "\t\t}",
            "\t}",
        ]
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                text = CaddyfileArtifact().emit(inputs(site_path))
                global_block = text[: text.index("\n}\n") + len("\n}\n")]
                lines = [
                    line for line in global_block.splitlines() if not line.lstrip().startswith("#")
                ]
                self.assertEqual(lines[0], "{")
                self.assertEqual(lines[-1], "}")
                start = lines.index("\tlog default {")
                self.assertEqual(lines[start : start + len(expected)], expected)
                self.assertEqual(text.count("http.handlers.reverse_proxy"), 2)
                self.assertEqual(text.count("http.log.error"), 2)

    def test_whole_file_redacts_every_query(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            base = inputs(site_path)
            for search, count in (("on", 6), ("off", 5)):
                with self.subTest(site=site_path.name, search=search):
                    site = replace(base.site, web=replace(base.site.web, search=search))
                    text = CaddyfileArtifact().emit(replace(base, site=site))
                    lines = [
                        line.split() for line in text.splitlines()
                        if not line.lstrip().startswith("#")
                    ]
                    filters = [line for line in lines if "regexp" in line]
                    self.assertEqual(len(filters), count)
                    for line in filters:
                        self.assertEqual(line[1:], ["regexp", r"\?.*", "?redacted"])
                    self.assertFalse(any("query" in line or "replace" in line for line in lines))

    def test_only_grafana_redacts_the_upstream_referer(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            base = inputs(site_path)
            for search in ("on", "off"):
                with self.subTest(site=site_path.name, search=search):
                    site = replace(base.site, web=replace(base.site.web, search=search))
                    text = CaddyfileArtifact().emit(replace(base, site=site))
                    lines = [
                        line for line in text.splitlines() if not line.lstrip().startswith("#")
                    ]
                    start = lines.index("\t\thandle /grafana/* {")
                    end = lines.index("\t\t}", start)
                    self.assertEqual(
                        lines[start:end + 1],
                        [
                            "\t\thandle /grafana/* {",
                            "\t\t\treverse_proxy grafana:3000 {",
                            "\t\t\t\tflush_interval -1",
                            "\t\t\t\theader_up Referer \\?.* ?redacted",
                            "\t\t\t}",
                            "\t\t}",
                        ],
                    )
                    self.assertEqual(text.count("header_up"), 1)
                    uri_filter = next(
                        line for line in lines if line.lstrip().startswith("request>uri regexp ")
                    )
                    self.assertEqual(lines[start + 3].split()[2:], uri_filter.split()[2:])

    def test_query_redaction_pattern(self) -> None:
        """Python's engine stands in for RE2 on a pattern both read alike.

        The search-sentinel contract and the box prove Caddy's own engine.
        """
        text = CaddyfileArtifact().emit(inputs())
        _, _, pattern, replacement = next(
            line.split() for line in text.splitlines()
            if line.lstrip().startswith("request>uri regexp ")
        )
        for address, expected in (
            ("/search?text=imaginary+query&page=2", "/search?redacted"),
            ("/api/config", "/api/config"),
            ("https://example.test/explore?query=imaginary", "https://example.test/explore?redacted"),
            ("/chat?q=imaginary?other#fragment", "/chat?redacted"),
            ("/files/imaginary%3Fname", "/files/imaginary%3Fname"),
            ("/search?redacted", "/search?redacted"),
            ("/search?", "/search?redacted"),
            ("/chat#fragment", "/chat#fragment"),
        ):
            with self.subTest(address=address):
                self.assertEqual(re.sub(pattern, replacement, address), expected)

    def test_web_front_serves_http1_and_http2_alone(self) -> None:
        expected = ["\tservers :443 {", "\t\tprotocols h1 h2", "\t}"]
        for site_path in (EXAMPLE, SECOND):
            for search in ("on", "off"):
                with self.subTest(site=site_path.name, search=search):
                    base = inputs(site_path)
                    web = replace(base.site.web, search=search)
                    text = CaddyfileArtifact().emit(replace(base, site=replace(base.site, web=web)))
                    global_block = text[: text.index("\n}\n") + len("\n}\n")]
                    lines = [
                        line
                        for line in global_block.splitlines()
                        if not line.lstrip().startswith("#")
                    ]
                    start = lines.index("\tservers :443 {")
                    self.assertEqual(lines[start : start + len(expected)], expected)
                    self.assertEqual(text.count("servers "), 1)
                    self.assertEqual(text.count("protocols"), 1)
                    self.assertNotIn("h3", text)
                    self.assertEqual(text.count("\nhttp://:2020 {\n\tmetrics\n}\n"), 1)

    def test_refuses_only_caller_url_fetch_paths_before_the_frontend_proxy(self) -> None:
        paths = (
            "/api/v1/retrieval/process/url",
            "/api/v1/retrieval/process/web",
            "/api/v1/retrieval/process/youtube",
        )
        expected = [form for path in paths for form in (path, f"{path}/")]
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                text = CaddyfileArtifact().emit(inputs(site_path))
                lines = [line.strip() for line in text.splitlines()]
                matcher = lines.index("@caller_url_fetch {")
                matcher_end = lines.index("}", matcher + 1)
                [path_line] = lines[matcher + 1 : matcher_end]
                directive, *matched = path_line.split()
                self.assertEqual(directive, "path")
                self.assertCountEqual(matched, expected)
                self.assertFalse(any("*" in path for path in matched))
                for path in (
                    "/api/v1/retrieval/process/web/search",
                    "/api/v1/retrieval/process/file",
                    "/api/chat/completions",
                ):
                    self.assertNotIn(path, matched)

                refusal = lines.index("handle @caller_url_fetch {")
                refusal_end = lines.index("}", refusal + 1)
                [response] = lines[refusal + 1 : refusal_end]
                directive, body, status = response.split("`")
                self.assertEqual(directive.strip(), "respond")
                self.assertEqual(status.strip(), "403")
                self.assertEqual(
                    json.loads(body), {"detail": "Fetching a web address is turned off on this system."}
                )

                catch_all = lines.index("handle {")
                self.assertLess(refusal_end, catch_all)
                upstream = "reverse_proxy open-webui:8080"
                self.assertEqual(text.count(upstream), 1)
                proxy = lines.index(f"{upstream} {{")
                self.assertLess(catch_all, proxy)
                self.assertLess(proxy, lines.index("}", catch_all + 1))

    def test_rendered_indentation_uses_tabs_and_has_no_trailing_whitespace(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                text = CaddyfileArtifact().emit(inputs(site_path))
                for number, line in enumerate(text.splitlines(), start=1):
                    self.assertFalse(line.lstrip("\t").startswith(" "), f"line {number}")
                    self.assertEqual(line, line.rstrip(), f"line {number}")

    def test_missing_template_refuses_naming_it(self) -> None:
        base = inputs()
        for path in (TEMPLATE, HOP_TEMPLATE):
            with self.subTest(template=path):
                templates = dict(base.templates)
                del templates[path]
                with self.assertRaises(ValueError) as ctx:
                    CaddyfileArtifact().emit(replace(base, templates=templates))
                self.assertEqual(str(ctx.exception), f"Render template {path} is missing.")

    def test_unfilled_placeholder_is_named(self) -> None:
        base = inputs()
        for path in (TEMPLATE, HOP_TEMPLATE):
            with self.subTest(template=path):
                templates = {**base.templates, path: "$unexpected"}
                with self.assertRaises(ValueError) as ctx:
                    CaddyfileArtifact().emit(replace(base, templates=templates))
                self.assertEqual(
                    str(ctx.exception), f"Render template {path} has an unfilled placeholder: unexpected."
                )


class PrometheusConfig(unittest.TestCase):
    def test_dcgm_counters_template_has_unique_typed_rows(self) -> None:
        text = (ROOT / "compose" / DCGM_COUNTERS_TEMPLATE).read_text(encoding="utf-8")
        fields: set[str] = set()
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = [part.strip() for part in line.split(",")]
            self.assertEqual(len(parts), 3, line)
            field, kind, help_text = parts
            self.assertTrue(field)
            self.assertTrue(help_text)
            self.assertIn(kind, {"gauge", "counter", "label"})
            self.assertNotIn(field, fields)
            fields.add(field)
        self.assertTrue(fields)

    def test_initial_scrape_jobs_are_static_and_run_every_fifteen_seconds(self) -> None:
        text = PrometheusConfigArtifact().emit(inputs())
        self.assertIn("scrape_interval: 15s", text)
        self.assertIn("evaluation_interval: 15s", text)
        for job, target in (
            ("prometheus", "prometheus:9090"),
            ("node", "node-exporter:9100"),
            ("grafana", "grafana:3000"),
            ("caddy", "caddy:2020"),
            ("dcgm", "dcgm-exporter:9400"),
            (ENGINE_JOB_NAME, engine_metrics_target()),
            ("postgres", "postgres-exporter:9187"),
            ("cadvisor", "cadvisor:8080"),
        ):
            self.assertIn(f"job_name: {job}", text)
            self.assertIn(f"targets: [{target}]", text)
        for job, module, target in (
            ("ingress", "http_2xx_ca", "https://caddy/"),
            ("frontend", "http_2xx", "http://open-webui:8080/health"),
            (SEARXNG_JOB_NAME, "http_2xx", searxng_health_url()),
            (API_JOB_NAME, "http_2xx", api_health_url()),
            (
                OPENSEARCH_JOB_NAME,
                "http_2xx",
                opensearch_health_url(OPENSEARCH_SERVICE_NAME),
            ),
        ):
            self.assertIn(f"job_name: {job}", text)
            self.assertIn(f"module: [{module}]", text)
            self.assertIn(f"targets: [{target}]", text)
        self.assertEqual(text.count("target_label: __param_target"), 5)
        self.assertEqual(text.count("replacement: blackbox-exporter:9115"), 5)
        job_names = [job["job_name"] for job in yaml.safe_load(text)["scrape_configs"]]
        probe_index = job_names.index(API_JOB_NAME)
        self.assertEqual(
            job_names[probe_index:probe_index + 4],
            [API_JOB_NAME, API_METRICS_JOB_NAME, WORKER_JOB_NAME, "loki"],
        )

    def test_missing_template_is_named(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            PrometheusConfigArtifact().emit(inputs(templates={}))
        self.assertIn(PROMETHEUS_TEMPLATE, str(ctx.exception))

    def test_gpu_jobs_follow_the_gpu_mode(self) -> None:
        gpu_text = PrometheusConfigArtifact().emit(inputs())
        no_gpu_text = PrometheusConfigArtifact().emit(inputs(no_gpu=True))
        self.assertIn("job_name: dcgm", gpu_text)
        self.assertIn("dcgm-exporter:9400", gpu_text)
        self.assertIn(f"job_name: {ENGINE_JOB_NAME}", gpu_text)
        self.assertIn(engine_metrics_target(), gpu_text)
        self.assertNotIn("job_name: dcgm", no_gpu_text)
        self.assertNotIn("dcgm-exporter:9400", no_gpu_text)
        self.assertIn(f"job_name: {API_JOB_NAME}", gpu_text)
        self.assertIn(api_health_url(), gpu_text)
        self.assertNotIn(f"job_name: {API_JOB_NAME}", no_gpu_text)
        self.assertNotIn(f"job_name: {ENGINE_JOB_NAME}", no_gpu_text)
        self.assertNotIn(ENGINE_SERVICE_NAME, no_gpu_text)


class BlackboxConfig(unittest.TestCase):
    def test_modules_carry_each_fixture_hostname_and_the_ca(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                text = BlackboxConfigArtifact().emit(inputs(site_path))
                hostname = site(site_path).hostname
                self.assertIn(f'Host: "{hostname}"', text)
                self.assertIn(f'server_name: "{hostname}"', text)
                self.assertIn("ca_file: /etc/gideon/ca.pem", text)
                self.assertIn("fail_if_not_ssl: true", text)
                self.assertIn("http_2xx:", text)

    def test_missing_template_is_named(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            BlackboxConfigArtifact().emit(inputs(templates={}))
        self.assertIn(BLACKBOX_TEMPLATE, str(ctx.exception))


class Core(unittest.TestCase):
    def test_artifact_applicability_for_host_kinds_without_a_parent_proxy(self) -> None:
        gpu = inputs()
        no_gpu = inputs(no_gpu=True)
        self.assertEqual(
            [artifact.name for artifact in ARTIFACTS if not artifact.applies(gpu)],
            ["gideon-egress-env", "gideon-archive-push-service", "gideon-archive-push-timer"],
        )
        self.assertEqual(
            [artifact.name for artifact in ARTIFACTS if not artifact.applies(no_gpu)],
            [
                "grafana-gpu", "grafana-retrieval", "grafana-generation", "grafana-eval",
                "api-instruction", "api-courts", "model-servers-route-guard",
                "model-servers-score-template", "gideon-egress-env",
                "gideon-backup-drill-retry-service", "gideon-backup-drill-retry-timer", "gideon-eval-nightly-service",
                "gideon-eval-nightly-timer", "gideon-eval-weekly-service",
                "gideon-eval-weekly-timer", "gideon-archive-push-service",
                "gideon-archive-push-timer", "dcgm-counters",
            ],
        )
        build_box = inputs(build_box=True)
        self.assertEqual(
            [artifact.name for artifact in ARTIFACTS if not artifact.applies(build_box)],
            ["gideon-egress-env"],
        )

    def test_archive_units_are_build_box_only_zoned_persistent_and_bounded(self) -> None:
        service_artifact = systemd.ArchivePushServiceArtifact()
        timer_artifact = systemd.ArchivePushTimerArtifact()
        self.assertEqual(systemd.ARCHIVE_PUSH_CALENDAR, "Mon *-*-* 05:00:00")
        self.assertGreater(systemd.ARCHIVE_PUSH_TIMEOUT_START_SECONDS, 0)
        for site_path, no_gpu, build_box in (
            (EXAMPLE, False, True), (SECOND, False, True),
            (EXAMPLE, False, False), (SECOND, False, False), (EXAMPLE, True, False),
        ):
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                rendered_inputs = inputs(
                    site_path, no_gpu=no_gpu, build_box=build_box, checkout="/srv/fictitious-gideon",
                )
                rendered = render_all(rendered_inputs)
                for artifact in (service_artifact, timer_artifact):
                    self.assertEqual(artifact.applies(rendered_inputs), build_box)
                    self.assertEqual(artifact.relative_path in rendered.by_path, build_box)
                if not build_box:
                    continue
                service = rendered.by_path[service_artifact.relative_path].content
                timer = rendered.by_path[timer_artifact.relative_path].content
                self.assertIn("Type=oneshot", service)
                self.assertIn(f"WorkingDirectory={rendered_inputs.checkout}", service)
                self.assertIn("Requires=docker.service", service)
                self.assertIn("After=docker.service network-online.target", service)
                self.assertEqual(
                    [line for line in service.splitlines() if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -m gideon archive push"],
                )
                self.assertIn(f"TimeoutStartSec={systemd.ARCHIVE_PUSH_TIMEOUT_START_SECONDS}", service)
                self.assertIn(
                    f"OnCalendar={systemd.ARCHIVE_PUSH_CALENDAR} {rendered_inputs.site.office.timezone}",
                    timer,
                )
                self.assertIn("Persistent=true", timer)
                self.assertIn("WantedBy=timers.target", timer)
                for text in (service, timer):
                    self.assertNotRegex(text, r"\b(?:corpus|index)\b")
                    self.assertNotIn("password", text.lower())
                    self.assertNotIn("token", text.lower())
                    self.assertNotIn(str(secrets.current_directory()), text)
                    for value in rendered_inputs.secrets.values():
                        self.assertNotIn(value, text)

    def test_backup_services_carry_the_shared_timeout_on_every_host_kind(self) -> None:
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            rendered = render_all(inputs(site_path, no_gpu=no_gpu, build_box=build_box))
            for path in (
                "systemd/gideon-backup.service",
                "systemd/gideon-backup-verify.service",
            ):
                with self.subTest(host=name, service=path):
                    self.assertEqual(
                        [
                            line for line in rendered.by_path[path].content.splitlines()
                            if line.startswith("TimeoutStartSec=")
                        ],
                        [f"TimeoutStartSec={systemd.BACKUP_TIMEOUT_START_SECONDS}"],
                    )

    def test_drill_service_carries_its_timeout_on_every_host_kind(self) -> None:
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                inputs_for_host = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                service = systemd.DrillServiceArtifact().emit(inputs_for_host)
                self.assertEqual(
                    [line for line in service.splitlines() if line.startswith("TimeoutStartSec=")],
                    [f"TimeoutStartSec={systemd.DRILL_TIMEOUT_START_SECONDS}"],
                )

    def test_nightly_units_are_zoned_bounded_and_carry_no_secrets(self) -> None:
        self.assertEqual(systemd.NIGHTLY_CALENDAR, "*-*-* 22:00:00")
        expected_suites = (
            "general-smoke",
            "guardrails",
            "pipe-last-mile",
            "guardrails-legal",
            "planted-instructions",
            "research-qa-lookup",
            "research-qa-unanswerable",
            "research-qa-section-attribution",
            "research-qa-treatment",
            "research-qa-existence",
            "judgments",
        )
        self.assertEqual(systemd.NIGHTLY_SUITES, expected_suites)
        for site_path in (EXAMPLE, SECOND):
            for build_box in (False, True):
                with self.subTest(site=site_path, build_box=build_box):
                    rendered_inputs = inputs(site_path, build_box=build_box)
                    rendered = render_all(rendered_inputs)
                    service = rendered.by_path["systemd/gideon-eval-nightly.service"].content
                    timer = rendered.by_path["systemd/gideon-eval-nightly.timer"].content
                    exec_lines = [line for line in service.splitlines() if line.startswith("ExecStart=")]
                    self.assertEqual(
                        exec_lines,
                        [
                            "ExecStart=/usr/bin/python3 -m gideon eval run"
                            + "".join(f" --slice {name}" for name in systemd.NIGHTLY_SUITES)
                            + " --kind nightly",
                        ]
                        + (
                            [
                                "ExecStart=-/usr/bin/python3 -m gideon "
                                f"{systemd.NIGHTLY_CHALLENGER_COMMAND}"
                            ]
                            if build_box
                            else []
                        ),
                    )
                    self.assertEqual(
                        [
                            fragment.split(" ", 1)[0]
                            for fragment in exec_lines[0].split(" --slice ")[1:]
                        ],
                        list(expected_suites),
                    )
                    description, = (
                        line.removeprefix("Description=") for line in service.splitlines()
                        if line.startswith("Description=")
                    )
                    self.assertTrue(description)
                    for suite in expected_suites:
                        self.assertNotIn(suite, description.lower())
                    self.assertEqual(
                        [line.startswith("ExecStart=-") for line in exec_lines],
                        [False] + ([True] if build_box else []),
                    )
                    self.assertIn(
                        f"TimeoutStartSec={systemd.NIGHTLY_TIMEOUT_START_SECONDS}", service
                    )
                    self.assertNotIn("--force", service)
                    self.assertNotIn("password", service.lower())
                    self.assertNotIn(str(secrets.current_directory()), service)
                    for value in rendered_inputs.secrets.values():
                        self.assertNotIn(value, service)
                    self.assertIn(
                        f"OnCalendar={systemd.NIGHTLY_CALENDAR} {rendered_inputs.site.office.timezone}",
                        timer,
                    )
                    self.assertIn("Persistent=false", timer)

    def test_nightly_timeout_covers_the_night_plus_one_hour(self) -> None:
        start_hour = time.fromisoformat(systemd.NIGHTLY_CALENDAR.split()[-1]).hour
        night_hours = (window.QUIET_WINDOW_END_HOUR - start_hour) % 24
        self.assertEqual(systemd.NIGHTLY_TIMEOUT_START_SECONDS, (night_hours + 1) * 3600)

    def test_rendered_nightly_execstarts_pass_eval_run_flag_checks(self) -> None:
        service = systemd.NightlyServiceArtifact().emit(inputs(build_box=True))
        suites, challenger_run = (
            shlex.split(line.removeprefix("ExecStart="))[3:]
            for line in service.splitlines() if line.startswith("ExecStart=")
        )
        host = FakeHost(files={
            os.fspath(nogpu.BUILD_BOX_PATH): "",
            str(ROOT / challenger.CHALLENGER_PATH): f"version: {challenger.SCHEMA_VERSION}\nchallenger: null\n",
        })
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            mock.patch.object(command, "RealHost", return_value=host),
            mock.patch.object(command, "load_set_with_courts", return_value=EvalSetLoadResult()) as load,
        ):
            suites_exit = main(suites)
            challenger_exit = main(challenger_run, host=host_without_units())
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual((suites_exit, challenger_exit), (1, 0), stdout.getvalue())
        self.assertEqual(load.call_count, len(systemd.NIGHTLY_SUITES), stdout.getvalue())
        self.assertIn("challenger: ok", stdout.getvalue())
        self.assertEqual(host.calls, [])

    def test_drill_retry_units_are_gpu_only_zoned_and_skip_missed_firings(self) -> None:
        service_path = systemd.DrillRetryServiceArtifact.relative_path
        timer_path = systemd.DrillRetryTimerArtifact.relative_path
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box, checkout="/tmp/fictitious-checkout")
                files = render_all(rendered_inputs).by_path
                if no_gpu:
                    self.assertNotIn(service_path, files)
                    self.assertNotIn(timer_path, files)
                    continue
                service = files[service_path].content.splitlines()
                timer = files[timer_path].content.splitlines()
                for line in (
                    "Requires=docker.service", "After=docker.service", "Type=oneshot",
                    f"WorkingDirectory={rendered_inputs.checkout}",
                    "ExecStart=/usr/bin/python3 -m gideon backup drill --retry",
                    f"TimeoutStartSec={systemd.DRILL_RETRY_TIMEOUT_START_SECONDS}",
                ):
                    self.assertIn(line, service)
                self.assertIn(f"OnCalendar={systemd.DRILL_RETRY_CALENDAR} {rendered_inputs.site.office.timezone}", timer)
                self.assertIn("WantedBy=timers.target", timer)
                self.assertFalse(any(line.startswith("Persistent=") for line in timer))

    def test_weekly_units_are_gpu_only_zoned_bounded_and_carry_no_secrets(self) -> None:
        self.assertEqual(systemd.WEEKLY_CALENDAR, "Sat *-*-* 07:00:00")
        self.assertEqual(systemd.WEEKLY_TIMEOUT_START_SECONDS, 16 * 60 * 60)
        service_path = "systemd/gideon-eval-weekly.service"
        timer_path = "systemd/gideon-eval-weekly.timer"
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box, checkout="/tmp/fictitious-checkout")
                files = render_all(rendered_inputs).by_path
                if no_gpu:
                    self.assertNotIn(service_path, files)
                    self.assertNotIn(timer_path, files)
                    continue
                service, timer = files[service_path], files[timer_path]
                for unit in (service, timer):
                    self.assertEqual((unit.owners, unit.mode, unit.secret), ((), 0o644, False))
                self.assertEqual(service.content.split("[Service]\n", 1)[1].splitlines(), [
                    "Type=oneshot",
                    f"WorkingDirectory={rendered_inputs.checkout}",
                    "ExecStart=/usr/bin/python3 -m gideon eval run --kind weekly-off",
                    f"TimeoutStartSec={systemd.WEEKLY_TIMEOUT_START_SECONDS}",
                    "StandardOutput=journal",
                    "StandardError=journal",
                ])
                for dependency in ("Requires=docker.service", "After=docker.service network-online.target", "Wants=network-online.target"):
                    self.assertIn(dependency, service.content.splitlines())
                self.assertNotIn(str(secrets.current_directory()), service.content)
                for secret in rendered_inputs.secrets.values():
                    self.assertNotIn(secret, service.content)
                self.assertEqual(timer.content.split("[Timer]\n", 1)[1].splitlines(), [
                    f"OnCalendar={systemd.WEEKLY_CALENDAR} {rendered_inputs.site.office.timezone}",
                    "Persistent=false",
                    "",
                    "[Install]",
                    "WantedBy=timers.target",
                ])

    def test_weekly_timeout_covers_the_weekly_run_plus_one_hour(self) -> None:
        weekly_start = time.fromisoformat(systemd.WEEKLY_CALENDAR.split()[-1]).hour
        nightly_start = time.fromisoformat(systemd.NIGHTLY_CALENDAR.split()[-1]).hour
        weekly_hours = nightly_start - weekly_start
        self.assertEqual(systemd.WEEKLY_TIMEOUT_START_SECONDS, (weekly_hours + 1) * 3600)

    def test_rendered_weekly_execstart_passes_eval_run_flag_checks(self) -> None:
        rendered_inputs = inputs(build_box=True)
        service = systemd.WeeklyServiceArtifact().emit(rendered_inputs)
        (exec_line,) = (line for line in service.splitlines() if line.startswith("ExecStart="))
        argv = shlex.split(exec_line.removeprefix("ExecStart="))[3:]
        args = build_parser().parse_args(argv)
        self.assertEqual(args.kind, command.WEEKLY_KIND)
        self.assertIsNone(args.slice)
        host = FakeHost(files={str(EXAMPLE): EXAMPLE.read_text()})
        firing_time = time.fromisoformat(systemd.WEEKLY_CALENDAR.split()[-1])
        started = datetime.combine(date(2099, 1, 10), firing_time, ZoneInfo(rendered_inputs.site.office.timezone))
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            mock.patch.object(command, "_run_body", return_value=command._RunBodyOutcome(0, skipped=True)) as run_pass,
        ):
            code = command.run_eval(args, host=host, checkout_root=ROOT, site_path=EXAMPLE, clock=lambda: started)
        self.assertEqual((code, stderr.getvalue()), (0, ""), stdout.getvalue())
        self.assertIn("admission: ok", stdout.getvalue())
        passes = runlists.weekly_passes(())
        assert isinstance(passes, tuple)
        self.assertEqual([(call.args[0].slice_name, call.args[0].baseline) for call in run_pass.call_args_list], [
            (entry.slice, entry.arm) for entry in passes
        ])
        self.assertEqual(host.calls, [])

    def test_nightly_unit_and_rules_use_the_same_shipped_suites(self) -> None:
        shipped = frozenset(systemd.NIGHTLY_SUITES) - {"judgments"}
        rendered = render_all(inputs(shipped_slices=shipped))
        service = rendered.by_path[systemd.NightlyServiceArtifact.relative_path].content
        exec_line, = (line for line in service.splitlines() if line.startswith("ExecStart="))
        argv = shlex.split(exec_line.removeprefix("ExecStart="))
        suites = [value for flag, value in zip(argv, argv[1:], strict=False) if flag == "--slice"]
        self.assertEqual(suites, list(systemd.NIGHTLY_SUITES[:-1]))
        self.assertEqual(len(suites), 10)
        self.assertEqual(suites[3], "guardrails-legal")
        self.assertEqual(suites[4], "planted-instructions")
        self.assertEqual(argv[-3:], ["research-qa-existence", "--kind", "nightly"])

        rules = yaml.safe_load(rendered.by_path[GrafanaRulesArtifact.relative_path].content)
        nightly = {
            rule["uid"]: rule["data"][0]["model"]["rawSql"]
            for group in rules["groups"] for rule in group["rules"]
            if rule["uid"].startswith("gideon-nightly-run-")
        }
        self.assertEqual(set(nightly), {f"gideon-nightly-run-{name}" for name in ("failed", "aborted", "overdue")})
        marks = [(suite, "true" if suite in systemd.NIGHTLY_GENERATION_SUITES else "false") for suite in suites]
        self.assertIn(("guardrails-legal", "true"), marks)
        self.assertIn(("planted-instructions", "false"), marks)
        for uid, sql in nightly.items():
            with self.subTest(rule=uid):
                self.assertEqual(re.findall(r"\('([^']+)', (true|false)\)", sql), marks)

    def test_shipped_slices_read_only_the_nightly_directories(self) -> None:
        root = Path("/fictitious-checkout")
        directory = root / systemd.NIGHTLY_SET_SLICES
        present = ("guardrails", "research-qa-lookup")
        host = DirHost({str(directory / name / "example.ids"): "" for name in (*present, "fictitious-suite")})
        with mock.patch.object(host, "exists", wraps=host.exists) as exists:
            self.assertEqual(load_shipped_slices(host, root), frozenset(present))
        self.assertEqual(exists.call_args_list, [mock.call(directory / name) for name in systemd.NIGHTLY_SUITES])

    def test_nightly_set_directories_follow_the_eval_set_and_export_boundary(self) -> None:
        self.assertEqual(systemd.NIGHTLY_SET_SLICES, SET_ROOT / "slices")
        paths = {suite: systemd.NIGHTLY_SET_SLICES / suite for suite in systemd.NIGHTLY_SUITES}
        present = load_shipped_slices(RealHost(), ROOT)
        self.assertEqual(present, frozenset(suite for suite, path in paths.items() if not absent_from_export(path, ROOT)))
        public = frozenset(suite for suite in present if not is_excluded(paths[suite].as_posix()))
        self.assertEqual(public, frozenset(systemd.NIGHTLY_SUITES) - {"judgments"})

    def test_proposals_tally_units_run_daily_on_every_host_kind(self) -> None:
        self.assertEqual(systemd.PROPOSALS_TALLY_CALENDAR, "*-*-* 07:00:00")
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                rendered = render_all(rendered_inputs)
                service = rendered.by_path["systemd/gideon-proposals-tally.service"].content
                timer = rendered.by_path["systemd/gideon-proposals-tally.timer"].content
                self.assertIn("Requires=docker.service", service)
                self.assertIn("Type=oneshot", service)
                self.assertIn(f"WorkingDirectory={rendered_inputs.checkout}", service)
                self.assertEqual(
                    [line for line in service.splitlines() if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -m gideon proposals --record"],
                )
                self.assertIn("TimeoutStartSec=900", service)
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertIn(
                    f"OnCalendar={systemd.PROPOSALS_TALLY_CALENDAR} "
                    f"{rendered_inputs.site.office.timezone}",
                    timer,
                )
                self.assertIn("Persistent=true", timer)

    def test_upstream_watch_units_run_weekly_on_every_host_kind(self) -> None:
        self.assertEqual(systemd.UPSTREAM_WATCH_CALENDAR, "Mon *-*-* 06:30:00")
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                rendered = render_all(rendered_inputs)
                service = rendered.by_path["systemd/gideon-upstream-watch.service"].content
                timer = rendered.by_path["systemd/gideon-upstream-watch.timer"].content
                self.assertIn("Requires=docker.service", service)
                self.assertIn("After=docker.service network-online.target", service)
                self.assertIn("Type=oneshot", service)
                self.assertIn(f"WorkingDirectory={rendered_inputs.checkout}", service)
                self.assertEqual(
                    [line for line in service.splitlines() if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -m gideon corpus watch"],
                )
                self.assertIn("TimeoutStartSec=900", service)
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertIn(
                    f"OnCalendar={systemd.UPSTREAM_WATCH_CALENDAR} "
                    f"{rendered_inputs.site.office.timezone}", timer,
                )
                self.assertIn("Persistent=true", timer)
                self.assertIn("WantedBy=timers.target", timer)

    def test_retention_sweep_units_are_zoned_bounded_and_persistent_on_every_host_kind(self) -> None:
        self.assertEqual(systemd.RETENTION_SWEEP_CALENDAR, "*-*-* 02:00:00")
        self.assertGreater(systemd.RETENTION_SWEEP_TIMEOUT_START_SECONDS, 0)
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(
                    site_path, no_gpu=no_gpu, build_box=build_box, checkout="/srv/gideon"
                )
                rendered = render_all(rendered_inputs)
                service_file = rendered.by_path["systemd/gideon-retention-sweep.service"]
                timer_file = rendered.by_path["systemd/gideon-retention-sweep.timer"]
                service, timer = service_file.content, timer_file.content
                self.assertIn("Requires=docker.service", service)
                self.assertIn("After=docker.service network-online.target", service)
                self.assertIn("Wants=network-online.target", service)
                self.assertIn("Type=oneshot", service)
                self.assertIn("WorkingDirectory=/srv/gideon", service)
                self.assertEqual(
                    [line for line in service.splitlines() if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -m gideon retention sweep"],
                )
                self.assertIn(
                    f"TimeoutStartSec={systemd.RETENTION_SWEEP_TIMEOUT_START_SECONDS}", service
                )
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertIn(
                    f"OnCalendar={systemd.RETENTION_SWEEP_CALENDAR} "
                    f"{rendered_inputs.site.office.timezone}", timer,
                )
                self.assertIn("Persistent=true", timer)
                self.assertIn("WantedBy=timers.target", timer)
                for unit in (service_file, timer_file):
                    self.assertEqual(unit.owners, ())
                    self.assertEqual(unit.mode, 0o644)
                    self.assertFalse(unit.secret)
                    self.assertNotIn("--force", unit.content)
                    self.assertNotIn("password", unit.content.lower())
                    self.assertNotIn(str(secrets.current_directory()), unit.content)
                    for value in rendered_inputs.secrets.values():
                        self.assertNotIn(value, unit.content)

    def test_announcements_sync_units_are_zoned_bounded_and_nonpersistent_on_every_host_kind(self) -> None:
        self.assertEqual(systemd.ANNOUNCEMENTS_SYNC_CALENDAR, "*-*-* *:*:00")
        self.assertGreater(systemd.ANNOUNCEMENTS_SYNC_TIMEOUT_START_SECONDS, 0)
        self.assertLess(systemd.ANNOUNCEMENTS_SYNC_TIMEOUT_START_SECONDS, 60)
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(
                    site_path, no_gpu=no_gpu, build_box=build_box, checkout="/srv/gideon",
                )
                rendered = render_all(rendered_inputs)
                service_file = rendered.by_path["systemd/gideon-announcements-sync.service"]
                timer_file = rendered.by_path["systemd/gideon-announcements-sync.timer"]
                service = service_file.content.splitlines()
                timer = timer_file.content.splitlines()
                for line in (
                    "Requires=docker.service", "After=docker.service network-online.target",
                    "Wants=network-online.target", "Type=oneshot", "WorkingDirectory=/srv/gideon",
                    f"TimeoutStartSec={systemd.ANNOUNCEMENTS_SYNC_TIMEOUT_START_SECONDS}",
                    "StandardOutput=journal", "StandardError=journal",
                ):
                    self.assertIn(line, service)
                self.assertEqual(
                    [line for line in service if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -B -m gideon announcements sync"],
                )
                self.assertTrue(any(line.startswith("#") and "root-owned __pycache__" in line for line in service))
                self.assertEqual(
                    [line for line in timer if line.startswith(("OnCalendar=", "AccuracySec=", "Persistent="))],
                    [
                        f"OnCalendar={systemd.ANNOUNCEMENTS_SYNC_CALENDAR} {rendered_inputs.site.office.timezone}",
                        "AccuracySec=1s", "Persistent=false",
                    ],
                )
                self.assertIn("WantedBy=timers.target", timer)
                for unit in (service_file, timer_file):
                    self.assertEqual(unit.owners, ())
                    self.assertEqual(unit.mode, 0o644)
                    self.assertFalse(unit.secret)

    def test_attention_count_records_status_every_minute_on_every_host_kind(self) -> None:
        self.assertEqual(systemd.ATTENTION_COUNT_CALENDAR, "*-*-* *:*:00")
        self.assertGreater(systemd.ATTENTION_COUNT_TIMEOUT_START_SECONDS, 0)
        self.assertLess(systemd.ATTENTION_COUNT_TIMEOUT_START_SECONDS, 60)
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered_inputs = inputs(
                    site_path, no_gpu=no_gpu, build_box=build_box, checkout="/srv/gideon",
                )
                rendered = render_all(rendered_inputs)
                service_file = rendered.by_path["systemd/gideon-attention-count.service"]
                timer_file = rendered.by_path["systemd/gideon-attention-count.timer"]
                service = service_file.content.splitlines()
                timer = timer_file.content.splitlines()
                for line in (
                    "Requires=docker.service", "After=docker.service network-online.target",
                    "Wants=network-online.target", "Type=oneshot", "WorkingDirectory=/srv/gideon",
                    f"TimeoutStartSec={systemd.ATTENTION_COUNT_TIMEOUT_START_SECONDS}",
                    "StandardOutput=journal", "StandardError=journal",
                ):
                    self.assertIn(line, service)
                self.assertEqual(
                    [line for line in service if line.startswith("ExecStart=")],
                    ["ExecStart=/usr/bin/python3 -B -m gideon status --record"],
                )
                self.assertTrue(any(line.startswith("#") and "root-owned __pycache__" in line for line in service))
                self.assertEqual(
                    [line for line in timer if line.startswith(("OnCalendar=", "AccuracySec=", "Persistent="))],
                    [
                        f"OnCalendar={systemd.ATTENTION_COUNT_CALENDAR} {rendered_inputs.site.office.timezone}",
                        "AccuracySec=1s", "Persistent=false",
                    ],
                )
                self.assertIn("WantedBy=timers.target", timer)
                for unit in (service_file, timer_file):
                    self.assertEqual(unit.owners, ())
                    self.assertEqual(unit.mode, 0o644)
                    self.assertFalse(unit.secret)

    def test_matters_switch_runs_unattended_for_the_release_space_on_each_host_kind(self) -> None:
        self.assertEqual(systemd.MATTERS_SWITCH_CALENDAR, "*-*-* *:*:00")
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                source = inputs(site_path, no_gpu=no_gpu, build_box=build_box, checkout="/srv/gideon")
                units = render_all(source).by_path
                space = source.profile.embedding_space
                assert space is not None
                generation = matters.generation_name(space.id)
                service = units["systemd/gideon-matters-switch.service"].content.splitlines()
                timer = units["systemd/gideon-matters-switch.timer"].content.splitlines()
                commands = [line.removeprefix("ExecStart=") for line in service if line.startswith("ExecStart=")]
                self.assertEqual(commands, [f"/usr/bin/python3 -B -m gideon index promote {generation} --unattended"])
                args = build_parser().parse_args(shlex.split(commands[0])[4:])
                self.assertEqual(args.gen, generation)
                self.assertTrue(args.unattended)
                self.assertIn(f"TimeoutStartSec={systemd.MATTERS_SWITCH_TIMEOUT_START_SECONDS}", service)
                self.assertGreater(systemd.MATTERS_LOCK_WAIT_SECONDS, systemd.MATTERS_SWITCH_TIMEOUT_START_SECONDS)
                self.assertIn(f"OnCalendar={systemd.MATTERS_SWITCH_CALENDAR} {source.site.office.timezone}", timer)
                self.assertIn("AccuracySec=1s", timer)
                self.assertIn("Persistent=false", timer)

    def test_profile_without_an_embedding_space_omits_both_matters_units(self) -> None:
        source = inputs()
        profile = replace(source.profile, embedding_space=None)
        without_space = replace(source, profile=profile)
        units = {artifact.relative_path for artifact in ARTIFACTS if artifact.applies(without_space)}
        self.assertNotIn("systemd/gideon-matters-switch.service", units)
        self.assertNotIn("systemd/gideon-matters-switch.timer", units)

    def test_no_rendered_unit_starts_a_corpus_act(self) -> None:
        forbidden = ("corpus cut", "corpus install", "index build", "index promote")
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host=name):
                rendered = render_all(inputs(site_path, no_gpu=no_gpu, build_box=build_box))
                for path, unit in rendered.by_path.items():
                    if not path.startswith("systemd/"):
                        continue
                    for line in unit.content.splitlines():
                        if line.startswith("ExecStart="):
                            if path == "systemd/gideon-matters-switch.service" and re.fullmatch(
                                rf"ExecStart=/usr/bin/python3 -B -m gideon index promote {MATTERS_GENERATION_PATTERN} --unattended",
                                line,
                            ):
                                continue
                            for command in forbidden:
                                self.assertNotIn(command, line, path)

    def test_manifest_records_the_host_modes(self) -> None:
        for no_gpu, build_box in ((False, False), (False, True), (True, False)):
            with self.subTest(no_gpu=no_gpu, build_box=build_box):
                rendered_inputs = inputs(no_gpu=no_gpu, build_box=build_box)
                document = yaml.safe_load(
                    manifest_document(
                        render_all(rendered_inputs),
                        rendered_inputs,
                        site_text=EXAMPLE.read_text(),
                        lock_text=(ROOT / "host.lock").read_text(),
                        models_lock_text=(ROOT / "models.lock").read_text(),
                        egress_text=EGRESS.read_text(),
                    )
                )
                self.assertEqual(document["inputs"]["no_gpu"], no_gpu)
                self.assertEqual(document["inputs"]["build_box"], build_box)
                if no_gpu:
                    self.assertNotIn(ROUTE_GUARD_RENDERED_PATH, document["files"])
                else:
                    self.assertEqual(
                        document["files"][ROUTE_GUARD_RENDERED_PATH]["owners"],
                        [member.service_name for member in MODEL_SERVERS],
                    )
                self.assertEqual(
                    document["inputs"]["models_lock_sha256"],
                    hashlib.sha256((ROOT / "models.lock").read_bytes()).hexdigest(),
                )
                self.assertEqual(
                    document["inputs"]["egress_sha256"],
                    hashlib.sha256(EGRESS.read_bytes()).hexdigest(),
                )
                self.assertEqual(
                    document["inputs"]["hardware_profile"],
                    rendered_inputs.profile.name,
                )

    def test_render_all_is_deterministic_and_indexed(self) -> None:
        first = render_all(inputs())
        second = render_all(inputs())
        self.assertEqual(first, second)
        self.assertEqual(
            set(first.by_path),
            {
                "compose.yaml",
                "prometheus/prometheus.yml",
                "blackbox/blackbox.yml",
                "grafana/ldap.toml",
                "grafana/provisioning/datasources/datasources.yaml",
                "grafana/provisioning/dashboards/provider.yaml",
                "grafana/provisioning/alerting/contact-points.yaml",
                "grafana/provisioning/alerting/policies.yaml",
                "grafana/provisioning/alerting/time-intervals.yaml",
                "grafana/provisioning/alerting/rules.yaml",
                "grafana/provisioning/plugins/plugins.yaml",
                "grafana/dashboards/overview.json",
                "grafana/dashboards/backup.json",
                "grafana/dashboards/gpu.json",
                "grafana/dashboards/retrieval.json",
                "grafana/dashboards/generation.json",
                "grafana/dashboards/gideon-evaluation.json",
                "grafana/dashboards/corpus.json",
                "grafana/dashboards/retention.json",
                "loki/config.yaml",
                "postgres/pgbackrest.conf",
                "postgres/env",
                "caddy/Caddyfile",
                "open-webui/env",
                "open-webui/manifest.yaml",
                "gideon-api/instruction.txt",
                API_COURTS_PATH,
                "model-servers/gideon_route_guard.py",
                SCORE_TEMPLATE_PATH,
                "searxng/settings.yml",
                "searxng/env",
                "searxng/logging.json",
                "opensearch/opensearch.yml",
                "opensearch/security/config.yml",
                "opensearch/security/internal_users.yml",
                "opensearch/security/roles_mapping.yml",
                "opensearch/security/roles.yml",
                "opensearch/security/action_groups.yml",
                "opensearch/security/tenants.yml",
                "systemd/gideon-users-reconcile.service",
                "systemd/gideon-users-reconcile.timer",
                "systemd/gideon-backup.service",
                "systemd/gideon-backup.timer",
                "systemd/gideon-backup-drill.service",
                "systemd/gideon-backup-drill.timer",
                "systemd/gideon-backup-drill-retry.service",
                "systemd/gideon-backup-drill-retry.timer",
                "systemd/gideon-backup-verify.service",
                "systemd/gideon-backup-verify.timer",
                "systemd/gideon-eval-nightly.service",
                "systemd/gideon-eval-nightly.timer",
                "systemd/gideon-eval-weekly.service",
                "systemd/gideon-eval-weekly.timer",
                "systemd/gideon-proposals-tally.service",
                "systemd/gideon-proposals-tally.timer",
                "systemd/gideon-upstream-watch.service",
                "systemd/gideon-upstream-watch.timer",
                "systemd/gideon-retention-sweep.service",
                "systemd/gideon-retention-sweep.timer",
                "systemd/gideon-announcements-sync.service",
                "systemd/gideon-announcements-sync.timer",
                "systemd/gideon-attention-count.service",
                "systemd/gideon-attention-count.timer",
                "systemd/gideon-matters-switch.service",
                "systemd/gideon-matters-switch.timer",
                DCGM_COUNTERS_PATH,
            },
        )
        self.assertEqual(first.by_path["caddy/Caddyfile"].owners, ("caddy",))
        self.assertEqual(first.by_path["prometheus/prometheus.yml"].owners, ("prometheus",))
        self.assertEqual(first.by_path["blackbox/blackbox.yml"].owners, ("blackbox-exporter",))
        self.assertEqual(first.by_path["grafana/ldap.toml"].owners, ("grafana",))
        self.assertEqual(first.by_path["grafana/dashboards/overview.json"].owners, ("grafana",))
        self.assertEqual(first.by_path["gideon-api/instruction.txt"].owners, (API_SERVICE_NAME,))
        self.assertEqual(
            first.by_path[ROUTE_GUARD_RENDERED_PATH].owners,
            tuple(member.service_name for member in MODEL_SERVERS),
        )
        self.assertEqual(
            first.by_path["postgres/pgbackrest.conf"].owners, ("postgres",)
        )
        self.assertEqual(first.by_path["searxng/settings.yml"].owners, ("searxng",))
        self.assertEqual(first.by_path["searxng/env"].owners, ("searxng",))
        self.assertEqual(first.by_path["searxng/logging.json"].owners, ("searxng",))

    def test_release_string_enters_page_email_links_then_overview_card_link(self) -> None:
        marker = "9.9.9-marker"
        occurrences = []
        for rendered in render_all(inputs(release=marker)).files:
            count = rendered.content.count(marker)
            if count:
                occurrences.append((rendered.relative_path, count))
                self.assertEqual(rendered.content.count(f"blob/v{marker}/"), count)
        self.assertEqual(
            occurrences,
            [
                (GrafanaContactPointsArtifact.relative_path, 3),
                (GrafanaOverviewArtifact.relative_path, 1),
            ],
        )

    def test_facts_do_not_leak_into_non_compose_release_files(self) -> None:
        for rendered in render_all(inputs()).files:
            if rendered.relative_path != "compose.yaml":
                self.assertNotIn("GPU-1111", rendered.content)


# --- The render command over an in-memory rendered directory ---------------

RENDERED = "/etc/gideon/rendered"
SITE = "/etc/gideon/site.yaml"
FIXTURES = ROOT / "tests/fixtures/render"
FIXTURE_CASES = (
    ("example", EXAMPLE, False, True),
    ("second-office", SECOND, False, False),
    ("no-gpu", EXAMPLE, True, False),
)


class DirHost(FakeHost):
    """A Host whose filesystem is a dict of path → text; directories are implied."""

    def __init__(self, files: Mapping[str, str], *, euid: int = 0) -> None:
        group = ("getent", "group", "gideon")
        super().__init__(
            commands={
                Facts.SMI: subprocess.CompletedProcess(list(Facts.SMI), 0, NVIDIA_SMI_L, ""),
                group: subprocess.CompletedProcess(list(group), 0, "gideon:x:4242:\n", ""),
            }
        )
        self.files = dict(files)
        self.modes: dict[str, int] = {}
        self.euid = euid
        self.writes: list[str] = []
        self.reads: list[str] = []
        self.chmods: list[tuple[str, int]] = []

    def _is_dir(self, key: str) -> bool:
        return any(name.startswith(key.rstrip("/") + "/") for name in self.files)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        self.reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode("utf-8")

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        key = os.fspath(path)
        self.files[key] = text
        self.modes[key] = mode
        self.writes.append(key)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or self._is_dir(key)

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path).rstrip("/") + "/"
        if not self._is_dir(key):
            raise FileNotFoundError(key)
        return sorted({name[len(key):].split("/", 1)[0] for name in self.files if name.startswith(key)})

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        key = os.fspath(path)
        if key not in self.files and not missing_ok:
            raise FileNotFoundError(key)
        self.files.pop(key, None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.files:
            mode = stat_module.S_IFREG | 0o644
        elif self._is_dir(key):
            mode = stat_module.S_IFDIR | 0o755
        else:
            raise FileNotFoundError(key)
        return os.stat_result((mode, 0, 0, 1, 0, 0, len(self.files.get(key, "")), 0, 0, 0))

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def chmod(self, path: PathLike, mode: int) -> None:
        self.chmods.append((os.fspath(path), mode))

    def geteuid(self) -> int:
        return self.euid


def checkout_files() -> dict[str, str]:
    return {
        str(ROOT / "host.lock"): (ROOT / "host.lock").read_text(),
        str(ROOT / "images.lock"): (ROOT / "images.lock").read_text(),
        str(ROOT / "models.lock"): (ROOT / "models.lock").read_text(),
        str(ROOT / "config/egress.yaml"): (ROOT / "config/egress.yaml").read_text(),
        str(ROOT / "courts.yaml"): (ROOT / "courts.yaml").read_text(),
        **{
            str(ROOT / "compose" / path): (ROOT / "compose" / path).read_text()
            for path in TEMPLATE_PATHS
        },
        **artifact_source_files(),
        SITE: EXAMPLE.read_text(),
        **declared_source_files(),
        "/etc/gideon/secrets/ldap_bind_password": "bind-$-'\"#password",
        "/etc/gideon/secrets/postgres_openwebui_password": "postgres-openwebui-password",
        "/etc/gideon/secrets/gideon_admin_password": "gideon-admin-password",
        "/etc/gideon/secrets/engine_api_key": "engine-api-key",
        "/etc/gideon/secrets/embed_api_key": "embed-api-key",
        "/etc/gideon/secrets/gideon_api_key": "gideon-api-key",
        str(secrets.secret_path(EXTRACTION_SECRET_NAME)): FIXED_SECRETS[EXTRACTION_SECRET_NAME],
        str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)): FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
        "/etc/gideon/secrets/searxng_secret_key": "searxng-secret-key",
        "/etc/gideon/secrets/qdrant_api_key": "qdrant-api-key",
        "/etc/gideon/secrets/qdrant_read_only_api_key": "qdrant-read-only-api-key",
    }


def declared_source_files() -> dict[str, str]:
    """Seed one real checkout entry per declared source for fake host walks."""

    files: dict[str, str] = {}
    for sources in declared_sources().values():
        for source in sources:
            path = ROOT / source
            entry = path if path.is_file() else path / "__init__.py"
            files[str(entry)] = entry.read_text()
    return files


def render(host: DirHost, *, diff: bool = False) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_render(argparse.Namespace(diff=diff), host=host, root=ROOT)
    return code, out.getvalue(), err.getvalue()


class RenderCommand(unittest.TestCase):
    def test_repository_passphrase_is_carried_by_postgres_env_alone(self) -> None:
        path = str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))
        env_path = f"{RENDERED}/postgres/env"
        for _, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                files = checkout_files()
                files[SITE] = site_path.read_text()
                if no_gpu:
                    files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
                if build_box:
                    files[os.fspath(nogpu.BUILD_BOX_PATH)] = "declared\n"
                if site(site_path).alerts.smtp.user:
                    files[str(secrets.secret_path("smtp_password"))] = "fixture-smtp"
                host = DirHost(files)
                code, out, err = render(host)
                self.assertEqual((code, err), (0, ""))
                value = files[path]
                self.assertIn(path, host.reads)
                self.assertEqual(host.files[env_path], f"{REPOSITORY_PASSPHRASE_ENV}={value}\n")
                self.assertEqual(host.modes[env_path], 0o600)
                postgres = yaml.safe_load(host.files[f"{RENDERED}/compose.yaml"])["services"]["postgres"]
                self.assertEqual(postgres["env_file"], [{"path": env_path, "format": "raw"}])
                self.assertEqual(
                    [name for name, content in host.files.items() if name.startswith(RENDERED + "/") and value in content],
                    [env_path],
                )
                self.assertNotIn(value, out + err)
                updated = "fictitious-replacement-passphrase"
                host.files[path] = updated
                code, out, err = render(host, diff=True)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("postgres/env: changed (secret; contents not shown)", out)
                self.assertNotIn(value, out + err)
                self.assertNotIn(updated, out + err)
                self.assertEqual(host.files[env_path], f"{REPOSITORY_PASSPHRASE_ENV}={value}\n")

    def test_empty_or_whitespace_repository_passphrase_refuses_render(self) -> None:
        path = str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))
        for value in ("", " \t", "fictitious passphrase"):
            with self.subTest(value=value):
                host = DirHost({**checkout_files(), path: value})
                code, out, err = render(host)
                self.assertEqual(code, 1, out)
                self.assertIn("empty or holds whitespace", err)
                self.assertIn(path, err)
                self.assertIn("docs/runbooks/backup-restore.md §5", err)
                self.assertIn("re-run apply", err)
                self.assertNotIn(f"{RENDERED}/postgres/env", host.files)

    def test_production_render_loads_the_extraction_key_on_every_host_kind(self) -> None:
        path = str(secrets.secret_path(EXTRACTION_SECRET_NAME))
        for _, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                files = checkout_files()
                files[SITE] = site_path.read_text()
                if no_gpu:
                    files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
                if build_box:
                    files[os.fspath(nogpu.BUILD_BOX_PATH)] = "declared\n"
                if site(site_path).alerts.smtp.user:
                    files[str(secrets.secret_path("smtp_password"))] = "fixture-smtp"
                host = DirHost(files)
                code, out, err = render(host)
                self.assertEqual((code, err), (0, ""))
                key = files[path]
                self.assertIn(path, host.reads)
                self.assertIn(f"EXTERNAL_DOCUMENT_LOADER_API_KEY={key}\n", host.files[f"{RENDERED}/open-webui/env"])
                self.assertNotIn(key, out + err)

                del host.files[path]
                before = dict(host.files)
                host.writes.clear()
                code, _, err = render(host)
                self.assertEqual(code, 1)
                self.assertIn(path, err)
                self.assertIn(report.command("apply"), err)
                self.assertEqual(host.files, before)
                self.assertEqual(host.writes, [])

    def test_fixes_follow_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                root_prefix = "gideon" if installed else "python3 -m gideon"

                code, _, err = render(DirHost(checkout_files(), euid=1000))
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Fix: Run {root_prefix} render as root, for example with sudo.",
                    err,
                )

                files = checkout_files()
                del files["/etc/gideon/secrets/searxng_secret_key"]
                code, _, err = render(DirHost(files))
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Fix: Run {prefix} apply (it generates missing secrets), then retry.",
                    err,
                )

                host = DirHost(checkout_files())
                group = ("getent", "group", "gideon")
                del host.commands[group]
                code, _, err = render(host)
                self.assertEqual(code, 1)
                self.assertIn(
                    f"Fix: Run {prefix} host provision --only service-user, then re-run render.",
                    err,
                )

    def test_root_is_required(self) -> None:
        code, _, err = render(DirHost(checkout_files(), euid=1000))
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)

    def test_missing_or_invalid_court_map_refuses_before_writing(self) -> None:
        path = str(ROOT / "courts.yaml")
        for content in (None, "[]"):
            with self.subTest(content=content):
                files = checkout_files()
                if content is None:
                    del files[path]
                else:
                    files[path] = content
                host = DirHost(files)
                code, _, error = render(host)
                self.assertEqual(code, 1)
                self.assertIn("Fix: Restore courts.yaml from the release checkout", error)
                self.assertEqual(host.writes, [])

    def test_court_file_uses_the_checkout_lockfiles_and_requires_their_companions(self) -> None:
        directory = ROOT / "corpus/lockfiles"
        loaded = read_lockfile_directory(directory)
        self.assertFalse(loaded.errors)
        self.assertTrue(loaded.lockfiles)
        expected = {
            item.label: {"courts": list(item.courts), "case_law_date": item.sources["caselaw"].snapshot_date}
            for item in loaded.lockfiles
        }
        files = checkout_files()
        artifact_path = f"{RENDERED}/{API_COURTS_PATH}"
        host = DirHost(files)
        code, _, error = render(host)
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(host.files[artifact_path])["lockfiles"], {})

        committed = {str(path): path.read_bytes().decode("utf-8") for path in directory.rglob("*") if path.is_file()}
        host = DirHost({**files, **committed})
        code, _, error = render(host)
        self.assertEqual(code, 0, error)
        document = json.loads(host.files[artifact_path])
        self.assertEqual(document["format"], 2)
        self.assertEqual(document["lockfiles"], expected)

        missing = next(path for path in committed if path.endswith(".sha256"))
        del committed[missing]
        host = DirHost({**files, **committed})
        code, _, error = render(host)
        self.assertEqual(code, 1)
        self.assertIn(missing, error)
        self.assertIn("Fix: Restore the lockfile and its companion files", error)
        self.assertEqual(host.writes, [])

    def test_registry_gather_matches_each_service_source_digest(self) -> None:
        host = DirHost(checkout_files())
        gathered = gather_source_digests(host, ROOT)
        self.assertEqual(tuple(gathered), tuple(declared_sources()))
        for name, sources in declared_sources().items():
            with self.subTest(service=name):
                self.assertEqual(gathered[name], gather_sources_digest(host, ROOT, sources))

    def test_missing_declared_source_refuses_before_writing(self) -> None:
        service, sources = next(iter(declared_sources().items()))
        source = sources[0]
        path = ROOT / source
        entry = path if path.is_file() else path / "__init__.py"
        files = checkout_files()
        del files[str(entry)]
        host = DirHost(files)
        code, _, err = render(host)
        self.assertEqual(code, 1)
        self.assertIn(service, err)
        self.assertIn(source, err)
        self.assertIn("Fix:", err)
        self.assertEqual(host.writes, [])

    def test_written_manifest_records_source_digests_on_gpu_and_no_gpu(self) -> None:
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                files = checkout_files()
                if no_gpu:
                    files[os.fspath(nogpu.NO_GPU_PATH)] = "declared\n"
                host = DirHost(files)
                code, _, err = render(host)
                self.assertEqual((code, err), (0, ""))
                manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
                recorded = manifest["inputs"]
                self.assertEqual(recorded["source_digests"], gather_source_digests(host, ROOT))
                self.assertEqual(tuple(recorded["source_digests"]), tuple(declared_sources()))
                self.assertNotIn("api_sources_digest", recorded)

    def test_missing_site_file_refuses_with_fix(self) -> None:
        files = checkout_files()
        del files[SITE]
        code, _, err = render(DirHost(files))
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)

    def test_unknown_hardware_profile_refuses_without_writing(self) -> None:
        files = checkout_files()
        files[SITE] = files[SITE].replace(
            "# hardware_profile: 2x96v-256d",
            "hardware_profile: 4x48v-512d",
        )
        host = DirHost(files)
        code, out, err = render(host)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(host.writes, [])
        self.assertIn("2x96v-256d", err)
        self.assertIn("hardware_profile", err)
        self.assertIn("Fix:", err)

    def test_search_on_needs_the_searxng_secret_and_search_off_does_not(self) -> None:
        files = checkout_files()
        del files["/etc/gideon/secrets/searxng_secret_key"]
        code, _, err = render(DirHost(files))
        self.assertEqual(code, 1)
        self.assertIn("searxng_secret_key", err)
        self.assertIn("apply", err)
        files[SITE] = files[SITE].replace("# web:", "web:\n  search: off\n#", 1)
        code, out, err = render(DirHost(files))
        self.assertEqual(code, 0, err)
        self.assertNotIn("searxng", out)

    def test_smtp_password_is_required_only_when_smtp_user_is_set(self) -> None:
        files = checkout_files()
        files[SITE] = SECOND.read_text()
        host = DirHost(files)
        code, _, err = render(host)
        self.assertEqual(code, 1)
        self.assertIn("/etc/gideon/secrets/smtp_password", err)
        self.assertIn("alerts.smtp.user", err)

        files["/etc/gideon/secrets/smtp_password"] = "relay-password"
        host = DirHost(files)
        code, _, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(
            "/etc/gideon/secrets/smtp_password",
            host.reads,
        )

        host = DirHost(checkout_files())
        code, _, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("/etc/gideon/secrets/smtp_password", host.reads)

    def test_first_render_writes_files_and_manifest_then_is_a_no_op(self) -> None:
        host = DirHost(checkout_files())
        code, out, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("compose.yaml: new", out)
        self.assertIn("caddy/Caddyfile: new", out)
        self.assertIn("open-webui/env: new", out)
        self.assertEqual(host.modes[f"{RENDERED}/caddy/Caddyfile"], 0o644)
        self.assertEqual(host.modes[f"{RENDERED}/open-webui/env"], 0o600)
        self.assertIn(f"{RENDERED}/manifest.yaml", host.files)
        self.assertIn('mode: "0600"', host.files[f"{RENDERED}/manifest.yaml"])
        host.writes.clear()
        code, out, _ = render(host)
        self.assertEqual(code, 0)
        self.assertIn("compose.yaml: unchanged", out)
        self.assertIn("caddy/Caddyfile: unchanged", out)
        self.assertEqual(host.writes, [f"{RENDERED}/manifest.yaml"])

    def test_rendered_directory_mode_agrees_with_provision(self) -> None:
        self.assertEqual(RENDERED_DIRECTORY_MODE, _DIR_MODES[Path(RENDERED)])

    def test_unchanged_render_sets_directory_modes_parents_first(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        root = Path(RENDERED)
        directories = sorted({root / parent for relative in manifest["files"] for parent in Path(relative).parents})
        host.mkdirs.clear()
        host.chmods.clear()
        host.writes.clear()

        code, out, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Summary: {len(manifest['files'])} unchanged.", out)
        self.assertEqual(host.writes, [f"{RENDERED}/manifest.yaml"])
        self.assertEqual(host.mkdirs, [
            (str(path), RENDERED_DIRECTORY_MODE, path == root, True) for path in directories
        ])
        self.assertEqual(host.chmods, [(str(path), RENDERED_DIRECTORY_MODE) for path in directories])

    def test_real_rendered_directories_are_readable_under_restrictive_umask(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "etc" / "rendered"

            class RealDirectoryHost(DirHost):
                def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
                    super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
                    if Path(path).is_relative_to(output):
                        Path(path).mkdir(mode=mode, parents=parents, exist_ok=exist_ok)

                def chmod(self, path: PathLike, mode: int) -> None:
                    assert Path(path).is_relative_to(output)
                    Path(path).chmod(mode)

            host = RealDirectoryHost(checkout_files())
            previous_umask = os.umask(0o077)
            try:
                for change in (FileChange.NEW, FileChange.UNCHANGED):
                    with self.subTest(change=change):
                        if change is FileChange.UNCHANGED:
                            for path in (output, output / "caddy", output / "grafana/dashboards"):
                                path.chmod(0o700)
                        outcome = render_to_disk(
                            host, rendered_dir=output, site_path=SITE, lock_path=ROOT / "host.lock",
                            images_path=ROOT / "images.lock", models_path=ROOT / "models.lock",
                            root=ROOT, diff=False, command="apply",
                        )
                        self.assertEqual(outcome.exit_code, 0)
                        self.assertIsNotNone(outcome.rendered)
                        assert outcome.rendered is not None
                        self.assertEqual({kind for _, kind, _ in outcome.classifications}, {change})
                        directories = {
                            output / parent for rendered_file in outcome.rendered.files
                            for parent in Path(rendered_file.relative_path).parents
                        }
                        self.assertEqual({output, *output.rglob("*")}, directories)
                        for path in sorted(directories):
                            self.assertEqual(stat_module.S_IMODE(path.stat().st_mode), RENDERED_DIRECTORY_MODE, str(path))
            finally:
                os.umask(previous_umask)

    def test_render_check_receives_the_same_loaded_inputs_once_before_writing(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        host.writes.clear()
        address = site(SECOND).https_address
        self.assertTrue(address)
        host.files[SITE] += f"\nhttps_address: {address}\n"
        checked_text = host.files[SITE]

        def check(candidate: RenderInputs) -> None:
            self.assertEqual(host.writes, [])
            self.assertEqual(candidate.site.https_address, address)
            host.files[SITE] = checked_text.replace(address, "203.0.113.27")

        checked = mock.Mock(side_effect=check)
        with mock.patch("gideon.host.render.command.render_all", wraps=render_all) as renderer:
            outcome = render_to_disk(
                host, rendered_dir=RENDERED, site_path=SITE, lock_path=ROOT / "host.lock",
                images_path=ROOT / "images.lock", models_path=ROOT / "models.lock",
                root=ROOT, diff=False, command="apply", check=checked,
            )
        self.assertEqual(outcome.exit_code, 0)
        self.assertIsNone(outcome.problem)
        checked.assert_called_once_with(outcome.inputs)
        renderer.assert_called_once_with(outcome.inputs)
        self.assertIs(checked.call_args.args[0], renderer.call_args.args[0])
        self.assertIn(f"https://{address} {{", host.files[f"{RENDERED}/caddy/Caddyfile"])
        manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        self.assertEqual(manifest["inputs"]["site_sha256"], hashlib.sha256(checked_text.encode()).hexdigest())

    def test_render_check_problem_leaves_every_file_and_manifest_untouched(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        host.files[f"{RENDERED}/applied.yaml"] = host.files[f"{RENDERED}/manifest.yaml"]
        host.files[SITE] += "\nweb:\n  search: off\n"
        before = dict(host.files)
        modes = dict(host.modes)
        host.writes.clear()
        problem = report.Problem("fictitious render refusal", "Correct the fictitious input.")
        check = mock.Mock(return_value=problem)
        outcome = render_to_disk(
            host, rendered_dir=RENDERED, site_path=SITE, lock_path=ROOT / "host.lock",
            images_path=ROOT / "images.lock", models_path=ROOT / "models.lock",
            root=ROOT, diff=False, command="apply", check=check,
        )
        self.assertEqual(outcome.exit_code, 1)
        self.assertIs(outcome.problem, problem)
        check.assert_called_once_with(outcome.inputs)
        self.assertEqual((host.files, host.modes, host.writes), (before, modes, []))

    def test_build_box_marker_reaches_render_inputs(self) -> None:
        files = checkout_files()
        files[os.fspath(nogpu.BUILD_BOX_PATH)] = "declared\n"
        host = DirHost(files)
        code, _, err = render(host)
        self.assertEqual((code, err), (0, ""))
        manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        self.assertTrue(manifest["inputs"]["build_box"])

    def test_site_edit_marks_changed_files_only(self) -> None:
        host = DirHost(checkout_files())
        render(host)
        host.files[SITE] = host.files[SITE].replace("gideon.example.org", "gideon2.example.org")
        code, out, _ = render(host)
        self.assertEqual(code, 0)
        self.assertIn("caddy/Caddyfile: changed", out)
        self.assertIn("compose.yaml: changed", out)

    def test_stale_file_from_a_previous_manifest_is_removed(self) -> None:
        host = DirHost(checkout_files())
        render(host)
        manifest = host.files[f"{RENDERED}/manifest.yaml"]
        host.files[f"{RENDERED}/old/thing.conf"] = "gone\n"
        host.files[f"{RENDERED}/manifest.yaml"] = manifest.replace(
            "services:\n",
            '  "old/thing.conf":\n'
            '    sha256: "x"\n'
            '    mode: "0644"\n'
            '    owners: []\n'
            "services:\n",
        )
        code, out, _ = render(host)
        self.assertEqual(code, 0)
        self.assertIn("old/thing.conf: stale", out)
        self.assertNotIn(f"{RENDERED}/old/thing.conf", host.files)

    def test_no_gpu_mode_removes_gpu_board_and_leaving_mode_adds_it(self) -> None:
        host = DirHost(checkout_files())
        code, _, err = render(host)
        self.assertEqual((code, err), (0, ""))
        host.calls.clear()
        host.files["/etc/gideon/no-gpu"] = "declared\n"

        code, out, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("grafana/dashboards/gpu.json: stale", out)
        self.assertIn(f"{ROUTE_GUARD_RENDERED_PATH}: stale", out)
        self.assertIn(f"{DCGM_COUNTERS_PATH}: stale", out)
        self.assertIn("compose.yaml: changed", out)
        self.assertIn("prometheus/prometheus.yml: changed", out)
        self.assertNotIn(f"{RENDERED}/grafana/dashboards/gpu.json", host.files)
        self.assertNotIn(f"{RENDERED}/{ROUTE_GUARD_RENDERED_PATH}", host.files)
        self.assertNotIn(f"{RENDERED}/{DCGM_COUNTERS_PATH}", host.files)
        self.assertNotIn(Facts.SMI, host.calls)
        no_gpu_manifest = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        self.assertNotIn("grafana/dashboards/gpu.json", no_gpu_manifest["files"])
        self.assertNotIn(ROUTE_GUARD_RENDERED_PATH, no_gpu_manifest["files"])
        self.assertNotIn(DCGM_COUNTERS_PATH, no_gpu_manifest["files"])

        del host.files["/etc/gideon/no-gpu"]
        code, out, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("grafana/dashboards/gpu.json: new", out)
        self.assertIn(f"{ROUTE_GUARD_RENDERED_PATH}: new", out)
        self.assertIn(f"{DCGM_COUNTERS_PATH}: new", out)
        self.assertIn(f"{RENDERED}/grafana/dashboards/gpu.json", host.files)
        self.assertIn(f"{RENDERED}/{ROUTE_GUARD_RENDERED_PATH}", host.files)
        self.assertIn(f"{RENDERED}/{DCGM_COUNTERS_PATH}", host.files)

    def test_a_registered_artifact_left_behind_is_stale_never_foreign(self) -> None:
        """The GPU board on disk with no manifest naming it (a mode change
        under an older release, a hand-copied file) is removed through the
        stale path; only a file no artifact ever renders is foreign."""

        host = DirHost(checkout_files())
        host.files["/etc/gideon/no-gpu"] = "declared\n"
        host.files[f"{RENDERED}/grafana/dashboards/gpu.json"] = "{}\n"
        code, out, err = render(host)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("grafana/dashboards/gpu.json: stale", out)
        self.assertNotIn(f"{RENDERED}/grafana/dashboards/gpu.json", host.files)

    def test_foreign_file_refuses_even_under_diff(self) -> None:
        host = DirHost(checkout_files())
        render(host)
        host.files[f"{RENDERED}/notes.txt"] = "hand-written\n"
        for diff in (False, True):
            with self.subTest(diff=diff):
                code, _, err = render(host, diff=diff)
                self.assertEqual(code, 1)
                self.assertIn("notes.txt", err)
                self.assertIn("Fix:", err)

    def test_diff_writes_only_the_gpu_record_and_names_services(self) -> None:
        host = DirHost(checkout_files())
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("+++ ", out)
        self.assertIn("open-webui/env: changed (secret; contents not shown)", out)
        self.assertIn(
            "Services apply would recreate: " + ", ".join(service_names(inputs())),
            out,
        )
        self.assertEqual(host.writes, [os.fspath(gpus.GPU_RECORD_PATH)])
        render(host)
        host.mkdirs.clear()
        host.chmods.clear()
        code, out, _ = render(host, diff=True)
        self.assertEqual(code, 0)
        self.assertNotIn("+++ ", out)
        self.assertIn(f"Summary: {len(render_all(inputs()).files)} unchanged.", out)
        self.assertEqual(host.mkdirs, [])
        self.assertEqual(host.chmods, [])

    def test_diff_previews_a_missing_carried_generated_secret(self) -> None:
        """An absent generated secret previews its carrier, the placeholder nowhere."""

        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        host.files[f"{RENDERED}/applied.yaml"] = host.files[f"{RENDERED}/manifest.yaml"]
        del host.files["/etc/gideon/secrets/qdrant_api_key"]
        before = dict(host.files)
        host.writes.clear()

        code, out, err = render(host, diff=True)

        self.assertEqual((code, err), (0, ""))
        self.assertIn("open-webui/env: changed (secret; contents not shown)", out)
        lines = out.splitlines()
        row = "Services apply would recreate: open-webui"
        self.assertIn(row, lines)
        self.assertEqual(lines[lines.index(row) + 1], "  changed rendered files: open-webui")
        self.assertEqual(
            lines[-2],
            f"  {GENERATED_SECRETS_LABEL}: qdrant_api_key",
        )
        self.assertTrue(lines[-1].startswith("Summary:"))
        self.assertTrue(all(path == os.fspath(gpus.GPU_RECORD_PATH) for path in host.writes))
        self.assertEqual(
            {path: value for path, value in host.files.items() if path != os.fspath(gpus.GPU_RECORD_PATH)},
            {path: value for path, value in before.items() if path != os.fspath(gpus.GPU_RECORD_PATH)},
        )
        self.assertNotIn(_GENERATED_SECRET_PLACEHOLDER, out + err)
        placeholder_token = qdrant_read_token(_GENERATED_SECRET_PLACEHOLDER, OWUI_COLLECTION_NAMES)
        self.assertNotIn(placeholder_token, out + err)
        for value in host.files.values():
            self.assertNotIn(_GENERATED_SECRET_PLACEHOLDER, value)
            self.assertNotIn(placeholder_token, value)

    def test_diff_previews_a_new_compose_secret_entry(self) -> None:
        """A new secret entry names its mounters beside the changed carrier."""

        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        applied["top_level_parts"]["secrets"].pop("qdrant_api_key")
        applied["top_level"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        del host.files["/etc/gideon/secrets/qdrant_api_key"]

        code, out, err = render(host, diff=True)

        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        row = "Services apply would recreate: qdrant, open-webui, gideon-worker"
        self.assertIn(row, lines)
        self.assertEqual(lines[lines.index(row) + 1], "  changed rendered files: open-webui")
        self.assertEqual(
            lines[lines.index(row) + 2],
            "  changed compose secrets (qdrant_api_key): qdrant, gideon-worker",
        )
        self.assertEqual(
            lines[-2],
            f"  {GENERATED_SECRETS_LABEL}: qdrant_api_key",
        )
        self.assertTrue(lines[-1].startswith("Summary:"))

    def test_diff_keeps_supplied_and_malformed_secret_refusals(self) -> None:
        """A diff still names the repair for an absent supplied or malformed file."""

        cases = (
            ("ldap_bind_password", None, "Place the secret in /etc/gideon/secrets/ldap_bind_password"),
            ("qdrant_api_key", "broken\nvalue\n", "Correct the secret file, then retry."),
        )
        for name, value, fix in cases:
            with self.subTest(name=name):
                files = checkout_files()
                path = f"/etc/gideon/secrets/{name}"
                if value is None:
                    del files[path]
                else:
                    files[path] = value
                host = DirHost(files)

                code, out, err = render(host, diff=True)

                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(f"Fix: {fix}", err)
                self.assertNotIn("Services apply would recreate:", out + err)
                self.assertEqual(host.writes, [])

    def test_diff_names_two_missing_generated_secrets_in_declared_order(self) -> None:
        """One final line lists every substituted name in declared order."""

        files = checkout_files()
        del files["/etc/gideon/secrets/qdrant_api_key"]
        del files["/etc/gideon/secrets/searxng_secret_key"]

        code, out, err = render(DirHost(files), diff=True)

        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(
            lines[-2],
            f"  {GENERATED_SECRETS_LABEL}: qdrant_api_key, searxng_secret_key",
        )
        self.assertEqual(sum(GENERATED_SECRETS_LABEL in line for line in lines), 1)
        self.assertTrue(lines[-1].startswith("Summary:"))

    def test_corrupt_applied_manifest_refuses_under_diff(self) -> None:
        host = DirHost(checkout_files())
        render(host)
        host.files[f"{RENDERED}/applied.yaml"] = "files: [not, a, mapping]\n"
        code, _, err = render(host, diff=True)
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)

    def test_diff_with_a_mapless_applied_manifest_names_every_service(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        del applied["services"]
        del applied["top_level"]
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(
            applied, sort_keys=False
        )
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(
            "Services apply would recreate: " + ", ".join(service_names(inputs())),
            out,
        )

    def test_diff_names_the_store_blocks_and_settings_file(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        applied["services"]["qdrant"] = "0" * 64
        applied["services"]["opensearch"] = "0" * 64
        applied["files"]["opensearch/opensearch.yml"]["sha256"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        host.files[f"{RENDERED}/opensearch/opensearch.yml"] += "# stale\n"

        code, out, err = render(host, diff=True)

        self.assertEqual((code, err), (0, ""))
        self.assertIn("Services apply would recreate: qdrant, opensearch", out)
        self.assertIn("opensearch/opensearch.yml", out)

    def test_diff_reason_lines_for_first_apply_mapless_record_and_clean_record(self) -> None:
        """The unchanged recreate row is followed only by reasons that name services."""

        host = DirHost(checkout_files())
        names = ", ".join(service_names(inputs()))
        row = f"Services apply would recreate: {names}"
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[lines.index(row) + 1], f"  first apply: {names}")
        self.assertTrue(lines[lines.index(row) + 2].startswith("Summary:"))

        self.assertEqual(render(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        del applied["services"]
        del applied["top_level"]
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[lines.index(row) + 1], f"  changed compose block: {names}")
        self.assertTrue(lines[lines.index(row) + 2].startswith("Summary:"))

        host.files[f"{RENDERED}/applied.yaml"] = host.files[f"{RENDERED}/manifest.yaml"]
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn("Services apply would recreate: none", lines)
        self.assertTrue(
            lines[lines.index("Services apply would recreate: none") + 1].startswith("Summary:")
        )

    def test_diff_names_changed_secret_entry_and_only_its_mounters(self) -> None:
        """A changed entry prints its name and mounters beneath the recreate row."""

        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        applied = yaml.safe_load(host.files[f"{RENDERED}/manifest.yaml"])
        applied["top_level"] = "0" * 64
        applied["top_level_parts"]["secrets"][ENGINE_SECRET_NAME]["sha256"] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        names = f"{ENGINE_SERVICE_NAME}, {API_SERVICE_NAME}"
        lines = out.splitlines()
        row = f"Services apply would recreate: {names}"
        self.assertIn(row, lines)
        self.assertEqual(
            lines[lines.index(row) + 1],
            f"  changed compose secrets ({ENGINE_SECRET_NAME}): {names}",
        )
        self.assertTrue(lines[lines.index(row) + 2].startswith("Summary:"))

    def test_diff_names_moved_network_after_service_reasons_only_when_moved(self) -> None:
        host = DirHost(checkout_files())
        self.assertEqual(render(host)[0], 0)
        candidate = host.files[f"{RENDERED}/manifest.yaml"]
        host.files[f"{RENDERED}/applied.yaml"] = candidate
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("  networks recreated, their members stopped first:", out)

        applied = yaml.safe_load(candidate)
        applied["top_level"] = "0" * 64
        applied["top_level_parts"]["static"] = "0" * 64
        applied["top_level_parts"]["networks"][INTEGRATION_NETWORK_NAME] = "0" * 64
        host.files[f"{RENDERED}/applied.yaml"] = yaml.safe_dump(applied, sort_keys=False)
        code, out, err = render(host, diff=True)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        reason = f"  changed compose top-level: {', '.join(service_names(inputs()))}"
        self.assertEqual(
            lines[lines.index(reason) + 1],
            "  networks recreated, their members stopped first: "
            f"{INTEGRATION_NETWORK_NAME} ({network_name(INTEGRATION_NETWORK_NAME)})",
        )
        self.assertTrue(lines[lines.index(reason) + 2].startswith("Summary:"))

    def test_emitter_failure_is_a_refusal_not_a_traceback(self) -> None:
        files = checkout_files()
        files[SITE] += "\nregistry: http://user:pw@ghcr.io\n"
        code, _, err = render(DirHost(files))
        self.assertEqual(code, 1)
        self.assertIn("registry", err)
        self.assertNotIn("Traceback", err)


class RecreateRule(unittest.TestCase):
    def rendered(self):
        return render_all(inputs())

    def applied(self, **overrides: str) -> AppliedManifest:
        rendered_inputs = inputs()
        rendered_set = render_all(rendered_inputs)
        files: dict[str, Mapping[str, object]] = {}
        for rendered in rendered_set.files:
            digest = overrides.get(rendered.relative_path)
            if digest is None:
                digest = hashlib.sha256(rendered.content.encode()).hexdigest()
            files[rendered.relative_path] = {"sha256": digest, "owners": list(rendered.owners)}
        digests = compose_digests(rendered_inputs)
        return AppliedManifest(files, digests.services, digests.top_level)

    def applied_with_parts(self) -> AppliedManifest:
        """A verified record carrying the candidate's top-level parts."""

        return replace(
            self.applied(), top_level_parts=compose_digests(inputs()).top_level_parts
        )

    def judgment(
        self,
        applied: AppliedManifest | None,
        current: tuple[str, ...] | None = None,
    ) -> RecreateJudgment:
        rendered_inputs = inputs()
        return recreate_judgment(
            self.rendered(),
            applied,
            service_names(rendered_inputs) if current is None else current,
            compose_digests(rendered_inputs),
        )

    def test_no_applied_manifest_recreates_every_current_service(self) -> None:
        self.assertEqual(self.judgment(None).networks, ())
        self.assertEqual(
            recreate_services(
                self.rendered(), None, ("caddy", "later"), compose_digests(inputs())
            ),
            ("caddy", "later"),
        )

    def test_equal_hashes_recreate_nothing(self) -> None:
        self.assertEqual(
            recreate_services(
                self.rendered(), self.applied(), ("caddy",), compose_digests(inputs())
            ),
            (),
        )

    def test_changed_owned_file_recreates_its_owner(self) -> None:
        applied = self.applied(**{"caddy/Caddyfile": "0" * 64})
        self.assertEqual(
            recreate_services(
                self.rendered(), applied, ("caddy",), compose_digests(inputs())
            ),
            ("caddy",),
        )

        applied = self.applied(**{"postgres/pgbackrest.conf": "0" * 64})
        self.assertEqual(
            recreate_services(
                self.rendered(), applied, ("postgres",), compose_digests(inputs())
            ),
            ("postgres",),
        )

    def test_changed_compose_block_names_that_service_alone(self) -> None:
        applied = self.applied()
        services = dict(applied.services or {})
        services["grafana"] = "0" * 64
        judgment = self.judgment(replace(applied, services=services))
        self.assertEqual(judgment.services, ("grafana",))
        self.assertEqual(judgment.block, ("grafana",))
        self.assertEqual(judgment.files, ())
        self.assertEqual(judgment.top_level, ())

    def test_changed_owned_file_with_equal_blocks_names_its_owner(self) -> None:
        judgment = self.judgment(self.applied(**{"caddy/Caddyfile": "0" * 64}))
        self.assertEqual(judgment.services, ("caddy",))
        self.assertEqual(judgment.files, ("caddy",))
        self.assertEqual(judgment.block, ())
        self.assertEqual(judgment.top_level, ())

    def test_https_address_changes_two_files_and_recreates_only_the_web_front(self) -> None:
        set_inputs = inputs(SECOND)
        self.assertTrue(set_inputs.site.https_address)
        site_text = "".join(
            line for line in SECOND.read_text().splitlines(keepends=True)
            if not line.startswith("https_address:")
        )
        unset_site = load_site_text(site_text).config
        assert unset_site is not None
        self.assertEqual(unset_site, replace(set_inputs.site, https_address=""))
        unset_inputs = replace(set_inputs, site=unset_site)
        before = render_all(unset_inputs)
        after = render_all(set_inputs)
        self.assertEqual(before.by_path.keys(), after.by_path.keys())
        self.assertEqual(
            {path for path, rendered in after.by_path.items() if rendered != before.by_path[path]},
            {"caddy/Caddyfile", "compose.yaml"},
        )
        for rendered in (before, after):
            document = yaml.safe_load(rendered.by_path["compose.yaml"].content)
            self.assertEqual(
                document["services"]["grafana"]["environment"]["GF_SERVER_ROOT_URL"],
                f"https://{set_inputs.site.hostname}{GRAFANA_SUB_PATH}",
            )

        manifest = manifest_document(
            before,
            unset_inputs,
            site_text=site_text,
            lock_text=(ROOT / "host.lock").read_text(),
            models_lock_text=(ROOT / "models.lock").read_text(),
            egress_text=EGRESS.read_text(),
        )
        path = Path(f"{RENDERED}/applied.yaml")
        applied = read_applied_manifest(DirHost({str(path): manifest}), path)
        assert applied is not None
        judgment = recreate_judgment(after, applied, service_names(set_inputs), compose_digests(set_inputs))
        self.assertEqual(judgment.services, ("caddy", "open-webui"))
        self.assertEqual(judgment.files, ("caddy",))
        self.assertEqual(judgment.block, ("open-webui",))
        self.assertEqual(judgment.top_level, ())
        self.assertEqual(judgment.secrets, ())
        self.assertEqual(judgment.networks, ())

    def test_service_without_a_record_entry_is_named(self) -> None:
        applied = self.applied()
        services = dict(applied.services or {})
        del services["grafana"]
        judgment = self.judgment(replace(applied, services=services))
        self.assertEqual(judgment.services, ("grafana",))
        self.assertEqual(judgment.block, ("grafana",))

    def test_mapless_record_names_every_service_and_judges_only_blocks(self) -> None:
        current = service_names(inputs())
        judgment = self.judgment(replace(self.applied(), services=None, top_level=None))
        self.assertEqual(judgment.services, current)
        self.assertEqual(judgment.block, current)
        self.assertEqual(judgment.files, ())
        self.assertEqual(judgment.top_level, ())

    def test_changed_or_absent_top_level_digest_names_every_service(self) -> None:
        current = service_names(inputs())
        applied = self.applied()
        for top_level in ("0" * 64, None):
            with self.subTest(top_level=top_level is not None):
                judgment = self.judgment(replace(applied, top_level=top_level))
                self.assertEqual(judgment.services, current)
                self.assertEqual(judgment.top_level, current)
                self.assertEqual(judgment.files, ())
                self.assertEqual(judgment.block, ())

    def test_union_preserves_service_order_and_intersects_current_services(self) -> None:
        applied = self.applied(**{"caddy/Caddyfile": "0" * 64})
        services = dict(applied.services or {})
        services["postgres"] = "0" * 64
        judgment = self.judgment(
            replace(applied, services=services),
            current=("postgres", "later", "caddy"),
        )
        self.assertEqual(judgment.files, ("caddy",))
        self.assertEqual(judgment.block, ("postgres",))
        self.assertEqual(judgment.services, ("postgres", "caddy"))

    def test_changed_compose_header_recreates_every_current_service(self) -> None:
        applied = self.applied(**{"compose.yaml": "0" * 64})
        current = service_names(inputs())
        self.assertEqual(
            recreate_services(
                self.rendered(), applied, current, compose_digests(inputs())
            ),
            current,
        )

    def test_removed_file_uses_applied_owners_within_current_services(self) -> None:
        applied = self.applied()
        files = dict(applied.files)
        files["removed/thing.conf"] = {
            "sha256": "0" * 64,
            "owners": ["searxng", "caddy"],
        }
        applied = replace(applied, files=files)
        self.assertEqual(
            recreate_services(
                self.rendered(), applied, ("caddy",), compose_digests(inputs())
            ),
            ("caddy",),
        )
        self.assertEqual(
            recreate_services(
                self.rendered(),
                applied,
                ("caddy", "searxng"),
                compose_digests(inputs()),
            ),
            ("caddy", "searxng"),
        )

    def test_changed_secret_entry_names_both_engine_key_mounters(self) -> None:
        """An entry change selects its mounts even when blocks are equal."""

        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        recorded = dict(parts.secrets)
        recorded[ENGINE_SECRET_NAME] = replace(recorded[ENGINE_SECRET_NAME], sha256="0" * 64)
        applied = replace(
            applied,
            top_level="0" * 64,
            top_level_parts=replace(parts, secrets=recorded),
        )
        judgment = self.judgment(applied)
        self.assertEqual(
            judgment.secrets, (ENGINE_SERVICE_NAME, API_SERVICE_NAME)
        )
        self.assertEqual(judgment.services, judgment.secrets)
        self.assertEqual(judgment.changed_entries, (ENGINE_SECRET_NAME,))
        self.assertEqual(judgment.block, ())
        self.assertEqual(judgment.top_level, ())

    def test_secret_reorder_does_not_trigger_whole_file_fallback(self) -> None:
        """A reordered declaration with equal entries selects no service."""

        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        self.assertGreater(len(parts.secrets), 1)
        reordered = dict(reversed(tuple(parts.secrets.items())))
        files = dict(applied.files)
        files["compose.yaml"] = {"sha256": "0" * 64, "owners": []}
        judgment = self.judgment(
            replace(
                applied,
                files=files,
                top_level="0" * 64,
                top_level_parts=replace(parts, secrets=reordered),
            )
        )
        self.assertEqual(judgment.services, ())
        self.assertEqual(judgment.secrets, ())
        self.assertEqual(judgment.top_level, ())
        self.assertEqual(judgment.changed_entries, ())

    def test_changed_static_part_names_every_service_even_with_secret_change(self) -> None:
        """A static move takes precedence over a changed secret entry."""

        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        name = next(iter(parts.secrets))
        changed_secrets = dict(parts.secrets)
        changed_secrets[name] = replace(changed_secrets[name], sha256="0" * 64)
        for recorded_entries in (parts.secrets, changed_secrets):
            with self.subTest(secret_changed=recorded_entries is changed_secrets):
                judgment = self.judgment(
                    replace(
                        applied,
                        top_level="0" * 64,
                        top_level_parts=replace(
                            parts, static="0" * 64, secrets=recorded_entries
                        ),
                    )
                )
                self.assertEqual(judgment.services, service_names(inputs()))
                self.assertEqual(judgment.top_level, judgment.services)
                self.assertEqual(judgment.secrets, ())
                self.assertEqual(judgment.changed_entries, ())

    def test_moved_network_names_every_service_and_preserves_network_order(self) -> None:
        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        assert parts.networks is not None
        recorded = dict(parts.networks)
        for key in (NETWORK_NAME, INTEGRATION_NETWORK_NAME):
            recorded[key] = "0" * 64
        judgment = self.judgment(
            replace(
                applied,
                top_level="0" * 64,
                top_level_parts=replace(parts, static="0" * 64, networks=recorded),
            )
        )
        self.assertEqual(judgment.networks, (NETWORK_NAME, INTEGRATION_NETWORK_NAME))
        self.assertEqual(judgment.top_level, service_names(inputs()))
        self.assertEqual(judgment.services, judgment.top_level)
        self.assertEqual(
            judgment.reasons(), (("changed compose top-level", judgment.services),)
        )

    def test_network_judgment_requires_digests_on_both_sides(self) -> None:
        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        assert parts.networks is not None
        self.assertEqual(self.judgment(applied).networks, ())
        self.assertEqual(
            self.judgment(replace(applied, top_level_parts=replace(parts, networks=None))).networks,
            (),
        )
        self.assertEqual(self.judgment(replace(applied, top_level_parts=None)).networks, ())

        recorded = dict(parts.networks)
        del recorded[INTEGRATION_NETWORK_NAME]
        self.assertEqual(
            self.judgment(
                replace(applied, top_level_parts=replace(parts, networks=recorded))
            ).networks,
            (),
        )
        candidate = compose_digests(inputs())
        candidate_parts = candidate.top_level_parts
        assert candidate_parts.networks is not None
        candidate_networks = dict(candidate_parts.networks)
        del candidate_networks[INTEGRATION_NETWORK_NAME]
        recorded_with_change = dict(parts.networks)
        recorded_with_change[INTEGRATION_NETWORK_NAME] = "0" * 64
        self.assertEqual(
            recreate_judgment(
                self.rendered(),
                replace(applied, top_level_parts=replace(parts, networks=recorded_with_change)),
                service_names(inputs()),
                replace(
                    candidate,
                    top_level_parts=replace(candidate_parts, networks=candidate_networks),
                ),
            ).networks,
            (),
        )

    def test_unattributed_top_level_move_names_every_service(self) -> None:
        """Old or unexplained records retain the shared top-level rule."""

        with_parts = self.applied_with_parts()
        for applied in (replace(with_parts, top_level_parts=None), with_parts):
            with self.subTest(parts_present=applied.top_level_parts is not None):
                judgment = self.judgment(replace(applied, top_level="0" * 64))
                self.assertEqual(judgment.services, service_names(inputs()))
                self.assertEqual(judgment.top_level, judgment.services)
                self.assertEqual(judgment.secrets, ())
                self.assertEqual(judgment.changed_entries, ())

    def test_removed_secret_with_departed_mounter_names_no_current_service(self) -> None:
        """A former mount outside the current service set is dropped."""

        applied = self.applied_with_parts()
        assert applied.top_level_parts is not None
        parts = applied.top_level_parts
        recorded = dict(parts.secrets)
        recorded["example_departed_key"] = SecretPart("0" * 64, ("retired-service",))
        judgment = self.judgment(
            replace(
                applied,
                top_level="0" * 64,
                top_level_parts=replace(parts, secrets=recorded),
            )
        )
        self.assertEqual(judgment.changed_entries, ("example_departed_key",))
        self.assertEqual(judgment.services, ())
        self.assertEqual(judgment.secrets, ())
        self.assertEqual(judgment.top_level, ())

    def test_manifest_records_ordered_secret_parts_and_mounters(self) -> None:
        """The serialized record preserves entry order and mount order."""

        rendered_inputs = inputs()
        document = yaml.safe_load(
            manifest_document(
                self.rendered(),
                rendered_inputs,
                site_text=EXAMPLE.read_text(),
                lock_text=(ROOT / "host.lock").read_text(),
                models_lock_text=(ROOT / "models.lock").read_text(),
                egress_text=EGRESS.read_text(),
            )
        )
        top_level = compose_top_level(rendered_inputs)
        entries = top_level["secrets"]
        assert isinstance(entries, Mapping)
        parts = document["top_level_parts"]
        keys = tuple(document)
        self.assertEqual(keys[keys.index("top_level") + 1], "top_level_parts")
        self.assertEqual(tuple(parts), ("static", "secrets", "networks"))
        self.assertEqual(tuple(parts["secrets"]), tuple(entries))
        static = {name: value for name, value in top_level.items() if name != "secrets"}
        self.assertEqual(
            parts["static"], hashlib.sha256(dump_fragment(static).encode()).hexdigest()
        )
        consumers = secret_consumers(rendered_inputs)
        for name, entry in entries.items():
            with self.subTest(secret=name):
                part = parts["secrets"][name]
                assert isinstance(entry, Mapping)
                self.assertEqual(tuple(part), ("sha256", "mounts"))
                self.assertEqual(
                    part["sha256"], hashlib.sha256(dump_fragment(entry).encode()).hexdigest()
                )
                self.assertEqual(part["mounts"], list(consumers[name].mounts))
        networks = top_level["networks"]
        assert isinstance(networks, Mapping)
        self.assertEqual(tuple(parts["networks"]), tuple(networks))
        for name, entry in networks.items():
            with self.subTest(network=name):
                self.assertIsInstance(entry, Mapping)
                self.assertEqual(
                    parts["networks"][name],
                    hashlib.sha256(dump_fragment(entry).encode()).hexdigest(),
                )

    def test_written_manifest_read_back_judges_empty(self) -> None:
        """A persisted candidate record attributes no pending change."""

        rendered_inputs = inputs()
        document = manifest_document(
            self.rendered(),
            rendered_inputs,
            site_text=EXAMPLE.read_text(),
            lock_text=(ROOT / "host.lock").read_text(),
            models_lock_text=(ROOT / "models.lock").read_text(),
            egress_text=EGRESS.read_text(),
        )
        path = Path(f"{RENDERED}/applied.yaml")
        applied = read_applied_manifest(DirHost({str(path): document}), path)
        self.assertIsNotNone(applied)
        assert applied is not None
        self.assertIsNotNone(applied.top_level_parts)
        assert applied.top_level_parts is not None
        self.assertEqual(
            applied.top_level_parts.networks, compose_digests(rendered_inputs).top_level_parts.networks
        )
        judgment = self.judgment(applied)
        self.assertEqual(judgment.services, ())
        self.assertEqual(judgment.changed_entries, ())
        self.assertEqual(judgment.networks, ())

        old_document = yaml.safe_load(document)
        del old_document["top_level_parts"]["networks"]
        older = read_applied_manifest(
            DirHost({str(path): yaml.safe_dump(old_document)}), path
        )
        assert older is not None and older.top_level_parts is not None
        self.assertIsNone(older.top_level_parts.networks)
        self.assertEqual(self.judgment(older).networks, ())

    def test_applied_manifest_absent_vs_corrupt(self) -> None:
        host = DirHost({})
        self.assertIsNone(read_applied_manifest(host, Path(f"{RENDERED}/applied.yaml")))
        host.files[f"{RENDERED}/applied.yaml"] = "not: [a manifest"
        with self.assertRaises(ValueError):
            read_applied_manifest(host, Path(f"{RENDERED}/applied.yaml"))

    def test_applied_manifest_rejects_malformed_compose_digest_fields(self) -> None:
        for text in (
            "files: {}\nservices: []\ntop_level: fake\n",
            "files: {}\nservices:\n  caddy: 1\ntop_level: fake\n",
            "files: {}\nservices: {}\ntop_level: []\n",
        ):
            with self.subTest(text=text):
                host = DirHost({f"{RENDERED}/applied.yaml": text})
                with self.assertRaises((TypeError, ValueError)):
                    read_applied_manifest(host, Path(f"{RENDERED}/applied.yaml"))
        invalid_parts: tuple[object, ...] = (
            None,
            [],
            {"secrets": {}},
            {"static": 1, "secrets": {}},
            {"static": "digest"},
            {"static": "digest", "secrets": []},
            {"static": "digest", "secrets": {"example_key": []}},
            {"static": "digest", "secrets": {1: {"sha256": "digest", "mounts": []}}},
            {"static": "digest", "secrets": {"example_key": {"mounts": []}}},
            {"static": "digest", "secrets": {"example_key": {"sha256": 1, "mounts": []}}},
            {"static": "digest", "secrets": {"example_key": {"sha256": "digest"}}},
            {"static": "digest", "secrets": {"example_key": {"sha256": "digest", "mounts": "service"}}},
            {"static": "digest", "secrets": {"example_key": {"sha256": "digest", "mounts": [1]}}},
            {"static": "digest", "secrets": {}, "networks": None},
            {"static": "digest", "secrets": {}, "networks": []},
            {"static": "digest", "secrets": {}, "networks": {1: "digest"}},
            {"static": "digest", "secrets": {}, "networks": {"integration": 1}},
        )
        for parts in invalid_parts:
            with self.subTest(parts=parts):
                text = yaml.safe_dump({"files": {}, "top_level_parts": parts})
                host = DirHost({f"{RENDERED}/applied.yaml": text})
                with self.assertRaisesRegex(TypeError, "top_level_parts"):
                    read_applied_manifest(host, Path(f"{RENDERED}/applied.yaml"))


class ByteStableFixtures(unittest.TestCase):
    """Both site files render byte-stably against committed fixtures."""

    REGENERATE = "python3 tests/regenerate_render_fixtures.py"

    def test_every_fixture_matches_committed_bytes(self) -> None:
        lock_text = (ROOT / "host.lock").read_text()
        lockfile_courts, lockfile_case_law_dates = fixture_lockfile_inputs()
        for name, site_path, no_gpu, build_box in FIXTURE_CASES:
            rendered_inputs = inputs(
                site_path, no_gpu=no_gpu, build_box=build_box,
                lockfile_courts=lockfile_courts, lockfile_case_law_dates=lockfile_case_law_dates,
            )
            rendered = render_all(rendered_inputs)
            expected_dir = FIXTURES / name
            with self.subTest(fixture=name):
                fixture_paths = {
                    path.relative_to(expected_dir).as_posix()
                    for path in expected_dir.rglob("*")
                    if path.is_file()
                }
                self.assertEqual(fixture_paths, set(rendered.by_path) | {"manifest.yaml"})
                for eval_kind in ("nightly", "weekly"):
                    for suffix in ("service", "timer"):
                        self.assertEqual(f"systemd/gideon-eval-{eval_kind}.{suffix}" in fixture_paths, not no_gpu)
                for rendered_file in rendered.files:
                    expected = (expected_dir / rendered_file.relative_path).read_text()
                    self.assertEqual(rendered_file.content, expected, f"{name}/{rendered_file.relative_path} drifted; run {self.REGENERATE}")
                manifest = manifest_document(
                    rendered,
                    rendered_inputs,
                    site_text=site_path.read_text(),
                    lock_text=lock_text,
                    models_lock_text=(ROOT / "models.lock").read_text(),
                    egress_text=EGRESS.read_text(),
                )
                self.assertEqual(manifest, (expected_dir / "manifest.yaml").read_text(), f"{name}/manifest.yaml drifted; run {self.REGENERATE}")
