"""The rendered stack's secret consumers."""

import unittest
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

from regenerate_render_fixtures import FIXED_SECRETS
from test_render import render_templates

from gideon.host.courts import load_court_map
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import load_image_lock
from gideon.host.lock import load_host_lock
from gideon.host.models import HardwareProfile, load_models_lock, select_profile
from gideon.host.render import RenderInputs
from gideon.host.render.api import (
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    TURN_READER_SECRET_NAME,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.consumers import SecretConsumers, consumers_of, secret_consumers
from gideon.host.render.egress import EGRESS_SERVICE_NAME
from gideon.host.render.facts import HostFacts
from gideon.host.render.grafana import ROWS_SECRET_NAME
from gideon.host.render.opensearch import (
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.render.owui import OwuiEnvArtifact
from gideon.host.render.pgbackrest import (
    REPOSITORY_PASSPHRASE_NAME,
    PgBackRestEnvArtifact,
)
from gideon.host.render.searxng import SearxngEnvArtifact
from gideon.host.render.services import declared_sources
from gideon.host.render.worker import (
    METRICS_SECRET_NAME,
    READER_SECRET_NAME,
    WORKER_SECRET_NAME,
    WORKER_SERVICE_NAME,
)
from gideon.host.site import load_site

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
SECRETS = {
    REPOSITORY_PASSPHRASE_NAME: FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
    "ldap_bind_password": "bind-password",
    "postgres_openwebui_password": "postgres-password",
    "gideon_admin_password": "admin-password",
    "engine_api_key": "engine-api-key",
    "embed_api_key": "embed-api-key",
    "gideon_api_key": "gideon-api-key",
    EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
    "searxng_secret_key": "searxng-secret-key",
    "qdrant_api_key": "qdrant-api-key",
    "qdrant_read_only_api_key": "qdrant-read-only-api-key",
}


class RecordingSecrets(Mapping[str, str]):
    """A mapping that records value reads while leaving membership side-effect free."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)
        self.reads: list[str] = []

    def __getitem__(self, name: str) -> str:
        self.reads.append(name)
        return self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, name: object) -> bool:
        return name in self._values


def inputs(site_path: Path = EXAMPLE, **overrides: object) -> RenderInputs:
    egress = load_egress_allowlist(ROOT / "config/egress.yaml").allowlist
    courts = load_court_map(ROOT / "courts.yaml").court_map
    assert courts is not None
    site = load_site(site_path).config
    lock = load_host_lock(ROOT / "host.lock").lock
    images = load_image_lock(ROOT / "images.lock").lock
    models = load_models_lock(ROOT / "models.lock").lock
    assert site is not None and lock is not None and images is not None and models is not None and egress is not None
    profile = select_profile(models, site.hardware_profile)
    assert isinstance(profile, HardwareProfile)
    base = RenderInputs(
        site=site,
        lock=lock,
        images=images,
        facts=HostFacts(("GPU-a", "GPU-b"), service_gid=4242),
        profile=profile,
        unserved=models.unserved,
        templates=render_templates(),
        release="fixture",
        secrets={
            **SECRETS,
            **({"proxy_auth": "proxy-user:proxy-password"} if site_path == SECOND else {}),
        },
        checkout="/opt/gideon",
        source_digests=dict.fromkeys(declared_sources(), "sha256:" + "0" * 64),
        egress=egress,
        courts=courts,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class ConsumerMap(unittest.TestCase):
    def test_the_map_follows_mounts_and_secret_env_artifacts(self) -> None:
        gpu = secret_consumers(inputs())
        second = secret_consumers(inputs(SECOND))
        no_gpu = secret_consumers(inputs(no_gpu=True))

        self.assertEqual(gpu["engine_api_key"], SecretConsumers(("gideon-generator", "gideon-api"), ()))
        self.assertEqual(gpu["gideon_api_key"], SecretConsumers(("gideon-api",), ("open-webui",)))
        for consumers in (gpu, second, no_gpu):
            self.assertEqual(consumers[REPOSITORY_PASSPHRASE_NAME], SecretConsumers((), ("postgres",)))
            self.assertEqual(
                consumers[READER_SECRET_NAME],
                SecretConsumers((WORKER_SERVICE_NAME,), ()),
            )
            self.assertEqual(
                consumers[WORKER_SECRET_NAME],
                SecretConsumers((WORKER_SERVICE_NAME,), ()),
            )
        self.assertEqual(no_gpu.get("engine_api_key"), None)
        self.assertEqual(no_gpu["embed_api_key"], SecretConsumers((WORKER_SERVICE_NAME,), ()))
        self.assertEqual(no_gpu.get("gideon_api_key"), None)
        self.assertEqual(gpu["webui_secret_key"], SecretConsumers(("open-webui",), ()))
        self.assertEqual(
            gpu["postgres_gideon_audit_password"],
            SecretConsumers(("gideon-api",), ()),
        )
        for consumers in (gpu, second):
            self.assertEqual(
                consumers[OPENSEARCH_TURN_SECRET_NAME],
                SecretConsumers((OPENSEARCH_SERVICE_NAME, API_SERVICE_NAME), ()),
            )
            self.assertEqual(consumers[TURN_READER_SECRET_NAME], SecretConsumers((API_SERVICE_NAME,), ()))
            self.assertEqual(
                consumers["embed_api_key"],
                SecretConsumers(("gideon-embed", API_SERVICE_NAME, WORKER_SERVICE_NAME), ()),
            )
            self.assertEqual(
                consumers["qdrant_read_only_api_key"],
                SecretConsumers(("qdrant", API_SERVICE_NAME), ()),
            )
        for consumers in (gpu, second):
            self.assertEqual(consumers[UPLOAD_SECRET_NAME], SecretConsumers((API_SERVICE_NAME,), ()))
        self.assertNotIn(UPLOAD_SECRET_NAME, no_gpu)
        self.assertNotIn(TURN_READER_SECRET_NAME, no_gpu)
        self.assertEqual(
            no_gpu[OPENSEARCH_TURN_SECRET_NAME], SecretConsumers((OPENSEARCH_SERVICE_NAME,), ()),
        )
        for consumers in (gpu, second, no_gpu):
            self.assertEqual(consumers[ROWS_SECRET_NAME], SecretConsumers(("grafana",), ()))
            self.assertEqual(consumers[METRICS_SECRET_NAME], SecretConsumers(("postgres-exporter",), ()))
        self.assertEqual(consumers_of(inputs(), "postgres_gideon_eval_password"), SecretConsumers((), ()))
        self.assertEqual(consumers_of(inputs(), "postgres_gideon_keeper_password"), SecretConsumers((), ()))
        self.assertEqual(gpu["tls_key"], SecretConsumers(("caddy",), ()))
        self.assertEqual(gpu["ldap_bind_password"], SecretConsumers(("grafana",), ("open-webui",)))
        self.assertEqual(gpu["searxng_secret_key"], SecretConsumers((), ("searxng",)))
        for consumers in (gpu, second, no_gpu):
            self.assertEqual(consumers["qdrant_api_key"], SecretConsumers(("qdrant", WORKER_SERVICE_NAME), ("open-webui",)))
        self.assertEqual(no_gpu["qdrant_read_only_api_key"], SecretConsumers(("qdrant",), ()))
        self.assertEqual(consumers_of(inputs(), "gideon_admin_api_key"), SecretConsumers((), ()))
        self.assertEqual(consumers_of(inputs(), "gideon_eval_api_key"), SecretConsumers((), ()))

        self.assertEqual(second["smtp_password"], SecretConsumers(("grafana",), ()))
        self.assertEqual(second["proxy_auth"], SecretConsumers((), ("open-webui", EGRESS_SERVICE_NAME)))
        self.assertEqual(consumers_of(inputs(SECOND), "searxng_secret_key"), SecretConsumers((), ()))

        # A leftover credential file with the proxy off is carried by nothing:
        # the helper reads it only under a configured proxy.
        leftover = inputs(secrets={**SECRETS, "proxy_auth": "proxy-user:proxy-password"})
        self.assertFalse(leftover.site.egress_proxy)
        self.assertEqual(consumers_of(leftover, "proxy_auth"), SecretConsumers((), ()))

    def test_extraction_key_is_carried_by_the_frontend_even_without_an_api_mounter(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                self.assertEqual(
                    consumers_of(inputs(site_path, no_gpu=no_gpu), EXTRACTION_SECRET_NAME),
                    SecretConsumers(() if no_gpu else (API_SERVICE_NAME,), ("open-webui",)),
                )

    def test_secret_declarations_equal_the_names_read_by_each_env_emitter(self) -> None:
        leftover = inputs(secrets={**SECRETS, "proxy_auth": "proxy-user:proxy-password"})
        cases = (
            (inputs(), PgBackRestEnvArtifact()),
            (inputs(SECOND), PgBackRestEnvArtifact()),
            (inputs(no_gpu=True), PgBackRestEnvArtifact()),
            (inputs(), OwuiEnvArtifact()),
            (inputs(SECOND), OwuiEnvArtifact()),
            (inputs(no_gpu=True), OwuiEnvArtifact()),
            (leftover, OwuiEnvArtifact()),
            (inputs(), SearxngEnvArtifact()),
            (inputs(SECOND), SearxngEnvArtifact()),
            (inputs(no_gpu=True), SearxngEnvArtifact()),
            (leftover, SearxngEnvArtifact()),
        )
        for base, artifact in cases:
            with self.subTest(artifact=artifact.name, site=base.site.hostname, no_gpu=base.no_gpu):
                recorder = RecordingSecrets(cast(Mapping[str, str], base.secrets))
                rendered = replace(base, secrets=recorder)
                declared = artifact.secret_names(base)
                artifact.emit(rendered)
                self.assertEqual(set(recorder.reads), set(declared))
