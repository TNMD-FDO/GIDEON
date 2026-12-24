"""Prove the search sentinel does not enter the stack's retained logs.

This self-hosted contract builds a throwaway Postgres, Open WebUI, Caddy,
SearXNG, and standard-library stub stack from the image mirror. It checks the
frontend's image policy, the loaded engines, and the absence of plugins and
rule-list fetches, with controls for the engine and plugin checks. Nine ordered managed
turns exercise search through the hop and a direct failure control with fresh
sentinels. The contract counts matches in the Caddy, frontend, both SearXNG,
Postgres, and stub logs and the frontend audit file. For a hand run from the checkout, use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B tests/contract/search_sentinel.py``
for the runner's daemon, or ``sudo python3 -B tests/contract/search_sentinel.py``
for the system daemon. The two daemons do not see each other's projects.
The contract redirects the product secret directory into the temporary stack.
The run takes the shared contract lock (bounded by ``GIDEON_CONTRACT_LOCK_WAIT``),
clears both throwaway projects before startup, and holds the lock through teardown.
"""

import http.client
import json
import os
import secrets as token_secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import stackguard

import gideon.host.secrets as secret_files
from gideon.host import owui, owuiturn, stores
from gideon.host.courts import load_court_map
from gideon.host.images import load_image_lock, parse_registry, reference
from gideon.host.lock import load_host_lock
from gideon.host.models import HardwareProfile, load_models_lock, select_profile
from gideon.host.render import ARTIFACTS, RenderInputs
from gideon.host.render.api import EXTRACTION_SECRET_NAME
from gideon.host.render.caddy import render_search_hop
from gideon.host.render.facts import HostFacts
from gideon.host.render.owui import (
    ALLOWED_ENDPOINTS,
    AUDIT_LOG_FILE,
    EVAL_IDENTITY,
    EVAL_PASSWORD_SECRET,
    GENERAL_MODEL_ID,
    owui_environment,
)
from gideon.host.render.searxng import (
    SEARXNG_ENGINE_LOGGER_PREFIX,
    SEARXNG_NETWORK_LOGGER,
    SearxngLoggingArtifact,
    SearxngSettingsArtifact,
    searxng_logging_document,
    searxng_query_url,
    searxng_secret_environment,
    searxng_settings_document,
    searxng_upstream_address,
)
from gideon.host.render.services import declared_sources
from gideon.host.render.services.open_webui import OWUI_COMMAND
from gideon.host.render.yamlout import dump
from gideon.host.report import Problem
from gideon.host.site import WEB_ENGINE_VALUES, load_site
from gideon.host.sysio import RealHost

MANIFEST = ROOT / "tests/fixtures/render/example/open-webui/manifest.yaml"
COMPOSE_TEMPLATE = ROOT / "tests/contract/sentinel/compose.yaml"
STUB_TEMPLATE = ROOT / "tests/contract/sentinel/stub.py"
EXAMPLE_SITE = ROOT / "config/site.example.yaml"
REGISTRY = os.environ.get("GIDEON_CONTRACT_REGISTRY", "127.0.0.1:5000")
PORT = int(os.environ.get("GIDEON_CONTRACT_PORT", "18081"))
BASE_URL = f"http://127.0.0.1:{PORT}"
HEALTHY_ATTEMPTS = 60
READY_ATTEMPTS = 90
STUB_ADDRESS = "stub:8000"
FRONTEND_STANDIN_URL = f"http://{STUB_ADDRESS}/searxng/search"
SEARCH_ERROR = "[ERROR: Something went wrong while searching the web.]"
CONTROL_LOG_LEVEL = "WARNING"
RULE_LIST_MARKER = "TRACKER_PATTERNS"
REMOVER_PLUGIN_ID = "tracker_url_remover"

# These are the interpolation keys supplied by the rendered frontend posture
# in the sentinel Compose file.  The frontend command rides the same derivation
# below, so a CI-only override cannot be mistaken for a render key.  Stack-only
# values are written separately.
FRONTEND_ENV_KEYS: tuple[str, ...] = (
    "ALLOWED_ENDPOINTS",
    "DEFAULT_MODELS",
    "ENABLE_FORWARD_USER_INFO_HEADERS",
    "BYPASS_EMBEDDING_AND_RETRIEVAL",
    "RAG_EMBEDDING_MODEL",
    "HF_HUB_OFFLINE",
    "CONTENT_EXTRACTION_ENGINE",
    "EXTERNAL_DOCUMENT_LOADER_URL",
    "AUDIO_STT_SUPPORTED_CONTENT_TYPES",
    "RAG_FILE_MAX_SIZE",
    "ENABLE_VERSION_UPDATE_CHECK",
    "GLOBAL_LOG_LEVEL",
    "AUDIT_LOG_LEVEL",
    "AUDIT_LOGS_FILE_PATH",
    "ENABLE_AUDIT_STDOUT",
    "AUDIT_EXCLUDED_PATHS",
    "ENABLE_AUDIT_GET_REQUESTS",
    "AUDIT_UVICORN_LOGGER_NAMES",
    "ENABLE_OTEL",
    "ENABLE_OTEL_TRACES",
    "ENABLE_OTEL_METRICS",
    "ENABLE_OTEL_LOGS",
    "ENABLE_QUERIES_CACHE",
    "LOGURU_DIAGNOSE",
    "CONTENT_SECURITY_POLICY",
    "ENABLE_SEARCH_QUERY_GENERATION",
    "ENABLE_RETRIEVAL_QUERY_GENERATION",
    "ENABLE_WEB_SEARCH",
    "WEB_SEARCH_ENGINE",
    "SEARXNG_QUERY_URL",
    "WEB_SEARCH_RESULT_COUNT",
    "WEB_LOADER_ENGINE",
    "BYPASS_WEB_SEARCH_WEB_LOADER",
    "WEB_SEARCH_TRUST_ENV",
    "ENABLE_WEB_LOADER_SSL_VERIFICATION",
    "BYPASS_WEB_SEARCH_EMBEDDING_AND_RETRIEVAL",
    "WEB_SEARCH_DOMAIN_FILTER_LIST",
    "TASK_MODEL_EXTERNAL",
)

# A source is (display name, Compose service, audit path).  The audit source
# deliberately names its owning frontend service as well as its container
# path, so the enumeration has one representation for every retained source.
LOG_SOURCES: tuple[tuple[str, str, str | None], ...] = (
    ("open-webui", "open-webui", None),
    ("caddy", "caddy", None),
    ("searxng", "searxng", None),
    ("searxng-rendered", "searxng-rendered", None),
    ("postgres", "postgres", None),
    ("stub", "stub", None),
    ("audit", "open-webui", AUDIT_LOG_FILE),
)


def image_references() -> dict[str, str]:
    """Resolve every stack image through the configured mirror registry."""

    lock = load_image_lock(ROOT / "images.lock").lock
    target = parse_registry(REGISTRY)
    assert lock is not None and target is not None
    return {pin.name: reference(target, pin) for pin in lock.images}


def render_inputs() -> RenderInputs:
    """Build the example render inputs used to derive the contract stack."""

    site = load_site(EXAMPLE_SITE).config
    lock = load_host_lock(ROOT / "host.lock").lock
    images = load_image_lock(ROOT / "images.lock").lock
    models = load_models_lock(ROOT / "models.lock").lock
    courts = load_court_map(ROOT / "courts.yaml").court_map
    assert courts is not None
    assert site is not None and lock is not None and images is not None and models is not None
    profile = select_profile(models, site.hardware_profile)
    assert isinstance(profile, HardwareProfile)
    template_paths = tuple(
        dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
    )
    templates = {
        path: (ROOT / "compose" / path).read_text() for path in template_paths
    }
    return RenderInputs(
        site=site,
        lock=lock,
        images=images,
        facts=HostFacts(("GPU-a", "GPU-b"), service_gid=4242),
        profile=profile,
        templates=templates,
        release="fixture",
        secrets={
            "ldap_bind_password": "bind-$-'\"#password",
            "postgres_openwebui_password": "p@ss/word",
            "gideon_admin_password": "admin-password",
            "engine_api_key": "engine-api-key",
            "embed_api_key": "embed-api-key",
            "gideon_api_key": "gideon-api-key",
            EXTRACTION_SECRET_NAME: "fictitious-extraction-key",
            "searxng_secret_key": "searxng-secret-key",
            "qdrant_api_key": "qdrant-api-key",
            "qdrant_read_only_api_key": "qdrant-read-only-api-key",
        },
        checkout="/opt/gideon",
        source_digests=dict.fromkeys(declared_sources(), "sha256:" + "0" * 64),
        courts=courts,
    )


def _manifest_model_id(manifest: Mapping[str, object]) -> str:
    models = manifest.get("models")
    assert isinstance(models, list)
    general, = (
        model for model in models
        if isinstance(model, Mapping) and model.get("id") == GENERAL_MODEL_ID
    )
    assert general.get("base_model_id") is None
    identifier = general["id"]
    assert isinstance(identifier, str)
    return identifier


def _control_logging_text() -> str:
    document = dict(searxng_logging_document())
    raw_loggers = document.get("loggers")
    assert isinstance(raw_loggers, Mapping)
    loggers = {name: dict(value) for name, value in raw_loggers.items()}
    loggers[SEARXNG_NETWORK_LOGGER] = {"level": CONTROL_LOG_LEVEL}
    document["loggers"] = loggers
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _control_settings_text(inputs: RenderInputs) -> str:
    """The rendered settings with the last site engine marked inactive."""

    document = dict(searxng_settings_document(inputs))
    raw_engines = document.get("engines")
    assert isinstance(raw_engines, list) and raw_engines
    engines = [dict(entry) for entry in raw_engines]
    engines[-1]["inactive"] = True
    document["engines"] = engines
    return dump(document)


def _plugin_control_settings_text(inputs: RenderInputs) -> str:
    """Remove the explicit plugin mapping so the image uses its shipped plugins."""

    document = dict(searxng_settings_document(inputs))
    assert "plugins" in document, "rendered SearXNG settings must include plugins"
    del document["plugins"]
    return dump(document)


def _stub_settings_document(inputs: RenderInputs) -> dict[str, object]:
    """The rendered defaults with the JSON and Bing engines repointed at the stub."""

    document = dict(searxng_settings_document(inputs))
    document["use_default_settings"] = {"engines": {"keep_only": []}}
    # enable_http: SearXNG's engine default refuses a plain-HTTP engine URL
    # (curl_cffi's InvalidSchema before any request leaves), and the stub
    # serves plain HTTP on the Compose network.
    document["engines"] = [
        {
            "name": "stub-json",
            "engine": "json_engine",
            "shortcut": "sj",
            "enable_http": True,
            "search_url": f"http://{STUB_ADDRESS}/json?q={{query}}",
            "url_query": "url",
            "title_query": "title",
            "content_query": "content",
        },
        {
            "name": "bing",
            "engine": "bing",
            "shortcut": "bi",
            "enable_http": True,
            "base_url": f"http://{STUB_ADDRESS}",
        },
    ]
    return document


def _brave_settings_text(inputs: RenderInputs) -> str:
    """The stub settings plus the shipped Brave engine at its own stub route."""

    document = _stub_settings_document(inputs)
    raw_engines = document["engines"]
    assert isinstance(raw_engines, list)
    document["engines"] = [
        *(dict(entry) for entry in raw_engines),
        {
            "name": "brave",
            "engine": "brave",
            "shortcut": "br",
            "time_range_support": True,
            "paging": True,
            "categories": ["general", "web"],
            "brave_category": "search",
            "enable_http": True,
            "base_url": f"http://{STUB_ADDRESS}/brave/",
        },
    ]
    return dump(document)


def _engine_control_logging_text() -> str:
    """The rendered logging document without the allowed engines' logger levels."""

    document = dict(searxng_logging_document())
    raw_loggers = document.get("loggers")
    assert isinstance(raw_loggers, Mapping)
    engine_loggers = {f"{SEARXNG_ENGINE_LOGGER_PREFIX}{name}" for name in WEB_ENGINE_VALUES}
    document["loggers"] = {
        name: dict(value) for name, value in raw_loggers.items() if name not in engine_loggers
    }
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


class ContractHost(RealHost):
    """The real host with ownership changes suppressed for temp files."""

    def chown(self, path: object, uid: int, gid: int) -> None:
        del path, uid, gid


class SentinelStack:
    """The temporary Compose project and its generated configuration files."""

    def __init__(self, guard: stackguard.LockHandle) -> None:
        self.guard = guard
        self.directory = Path(tempfile.mkdtemp(prefix="gideon-ci-sentinel-"))
        self.secrets = self.directory / "secrets"
        self.secrets.mkdir(mode=0o700)
        self.searxng = self.directory / "searxng"
        self.searxng.mkdir(mode=0o700)
        self.compose_file = self.directory / "compose.yaml"
        self.logging_file = self.searxng / "logging.json"
        self.control_logging_file = self.searxng / "logging-control.json"
        self.engine_control_logging_file = self.searxng / "logging-engine-control.json"
        self.settings_file = self.searxng / "settings.yml"
        self.brave_settings_file = self.searxng / "settings-brave.yml"
        self.rendered_settings_file = self.searxng / "settings-rendered.yml"
        self.control_settings_file = self.searxng / "settings-rendered-control.yml"
        self.plugin_control_settings_file = self.searxng / "settings-rendered-plugin-control.yml"
        self.inputs = render_inputs()
        self.manifest = dict(owui.load_manifest(ContractHost(), MANIFEST))
        self.passwords = {
            "postgres_superuser_password": token_secrets.token_urlsafe(24),
            **{
                spec.secret_name: token_secrets.token_urlsafe(24)
                for spec in stores.ROLE_SPECS
                if spec.secret_name is not None
            },
            "webui_secret_key": token_secrets.token_urlsafe(24),
            "gideon_admin_password": token_secrets.token_urlsafe(24),
            "gideon_eval_password": token_secrets.token_urlsafe(24),
        }
        self._write_secrets()
        self._write_frontend_env_file()
        self._write_searxng_files()
        self.write_caddyfile(searxng_upstream_address())
        self._write_environment()
        shutil.copy2(COMPOSE_TEMPLATE, self.compose_file)
        shutil.copy2(STUB_TEMPLATE, self.directory / "stub.py")

    def _write_secrets(self) -> None:
        for name, value in self.passwords.items():
            path = self.secrets / name
            path.write_text(value + "\n")
            path.chmod(0o440)

    def _write_frontend_env_file(self) -> None:
        password = self.passwords["postgres_openwebui_password"]
        database_url = (
            f"postgresql://openwebui:{quote(password, safe='')}"
            "@postgres:5432/openwebui"
        )
        path = self.directory / "open-webui.env"
        path.write_text(
            f"DATABASE_URL={database_url}\n"
            f"WEBUI_ADMIN_PASSWORD={self.passwords['gideon_admin_password']}\n"
            f"EXTERNAL_DOCUMENT_LOADER_API_KEY={self.inputs.secrets[EXTRACTION_SECRET_NAME]}\n"
        )
        path.chmod(0o600)

    def _write_searxng_files(self) -> None:
        self.rendered_settings_file.write_text(SearxngSettingsArtifact().emit(self.inputs))
        self.control_settings_file.write_text(_control_settings_text(self.inputs))
        self.plugin_control_settings_file.write_text(_plugin_control_settings_text(self.inputs))
        self.settings_file.write_text(dump(_stub_settings_document(self.inputs)))
        self.brave_settings_file.write_text(_brave_settings_text(self.inputs))
        env = searxng_secret_environment(self.inputs)
        (self.searxng / "env").write_text(
            "".join(f"{name}={value}\n" for name, value in env.items())
        )
        self.logging_file.write_text(SearxngLoggingArtifact().emit(self.inputs))
        self.control_logging_file.write_text(_control_logging_text())
        self.engine_control_logging_file.write_text(_engine_control_logging_text())

    def write_caddyfile(self, upstream: str) -> None:
        (self.directory / "Caddyfile").write_text(render_search_hop(self.inputs, upstream))

    def _write_environment(self) -> None:
        frontend = dict(owui_environment(self.inputs))
        self.rendered = frontend
        images = image_references()
        values = {
            "CADDY_IMAGE": images["caddy"],
            "POSTGRES_IMAGE": images["postgres"],
            "OPEN_WEBUI_IMAGE": images["open-webui"],
            "SEARXNG_IMAGE": images["searxng"],
            "CONTRACT_PORT": str(PORT),
            "ALLOWED_ENDPOINTS": ",".join(ALLOWED_ENDPOINTS),
            "CONTRACT_EXTRACTION_KEY": self.inputs.secrets[EXTRACTION_SECRET_NAME],
            "STUB_MODE": "ok",
            "STUB_SENTINEL": "",
            "STUB_MODEL_ID": _manifest_model_id(self.manifest),
            "OPEN_WEBUI_COMMAND": shlex.join(OWUI_COMMAND),
        }
        for name in FRONTEND_ENV_KEYS:
            if name == "ALLOWED_ENDPOINTS":
                continue
            value = frontend.get(name)
            if value is None:
                raise ValueError(f"Rendered frontend environment is missing: {name}.")
            values[name] = value
        values["SEARXNG_QUERY_URL"] = searxng_query_url()
        values["EXTERNAL_DOCUMENT_LOADER_URL"] = f"http://{STUB_ADDRESS}"
        (self.directory / ".env").write_text(
            "".join(f"{name}={value}\n" for name, value in values.items())
        )

    def compose(self, *args: str) -> subprocess.CompletedProcess[str]:
        argv = [
            "docker",
            "compose",
            "--project-directory",
            str(self.directory),
            "-f",
            str(self.compose_file),
            *args,
        ]
        return subprocess.run(argv, capture_output=True, text=True, check=False, pass_fds=(self.guard.fd,))

    def require_success(
        self, result: subprocess.CompletedProcess[str], action: str
    ) -> None:
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise AssertionError(f"{action} failed: {detail}")

    def wait_healthy(self, service: str) -> None:
        for attempt in range(HEALTHY_ATTEMPTS):
            result = self.compose("ps", "--all", "--format", "json")
            self.require_success(result, "docker compose ps")
            rows = []
            for line in result.stdout.splitlines():
                if line.strip():
                    value = json.loads(line)
                    if isinstance(value, Mapping):
                        rows.append(value)
            if any(
                row.get("Service") == service and row.get("Health") == "healthy"
                for row in rows
            ):
                return
            if attempt + 1 < HEALTHY_ATTEMPTS:
                time.sleep(5)
        logs = self.compose("logs", "--no-color", service)
        detail = logs.stdout[-2000:] if logs.returncode == 0 else logs.stderr[-2000:]
        raise AssertionError(f"{service} did not become healthy: {detail}")

    def logs(self, service: str) -> str:
        result = self.compose("logs", "--no-color", service)
        self.require_success(result, f"read logs for {service}")
        return f"{result.stdout}\n{result.stderr}"

    def json_logs(self, service: str) -> list[Mapping[str, object]]:
        result = self.compose("logs", "--no-color", "--no-log-prefix", service)
        if result.returncode != 0:
            raise AssertionError(
                f"{service}: could not read JSON logs (exit {result.returncode}). "
                "Fix: check the throwaway Compose stack's log access."
            )
        records: list[Mapping[str, object]] = []
        for line in f"{result.stdout}\n{result.stderr}".splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, Mapping):
                records.append(record)
        return records

    def audit(self, path: str) -> str:
        result = self.compose("exec", "-T", "open-webui", "cat", path)
        if result.returncode == 0:
            return result.stdout
        detail = f"{result.stdout}\n{result.stderr}".lower()
        if "no such file or directory" in detail:
            return ""
        self.require_success(result, "docker compose exec open-webui cat audit")
        return ""

    def replace_env(self, name: str, value: str) -> None:
        path = self.directory / ".env"
        lines = path.read_text().splitlines()
        replacement = f"{name}={value}"
        found = False
        updated: list[str] = []
        for line in lines:
            if line.startswith(f"{name}="):
                updated.append(replacement)
                found = True
            else:
                updated.append(line)
        if not found:
            raise AssertionError(f".env key is missing: {name}")
        path.write_text("\n".join(updated) + "\n")

    def down(self) -> None:
        try:
            result = self.compose("down", "-v", "--remove-orphans")
            self.require_success(result, "docker compose down")
        finally:
            shutil.rmtree(self.directory, ignore_errors=True)


def enumerate_logs(
    stack: SentinelStack, sentinel: str
) -> dict[str, tuple[int, tuple[str, ...]]]:
    """Count a sentinel in each container journal and the audit file."""

    observed: dict[str, tuple[int, tuple[str, ...]]] = {}
    for source, service, audit_path in LOG_SOURCES:
        text = stack.audit(audit_path) if audit_path is not None else stack.logs(service)
        lines = tuple(line for line in text.splitlines() if sentinel in line)
        observed[source] = (len(lines), lines)
    return observed


def engine_config_findings(rendered_names: Sequence[str], body: object) -> list[str]:
    """Compare rendered engine names with the loaded names and enabled flags."""

    if not isinstance(body, Mapping) or not isinstance(body.get("engines"), list):
        return ["SearXNG /config has no readable engine list"]
    listed: dict[str, object] = {}
    for entry in body["engines"]:
        if not isinstance(entry, Mapping):
            return ["SearXNG /config has an unreadable engine entry"]
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            return ["SearXNG /config has an unreadable engine entry"]
        listed[name] = entry.get("enabled")
    findings = [
        f"rendered engine {name!r} is omitted from /config"
        for name in rendered_names
        if name not in listed
    ]
    rendered = set(rendered_names)
    for name, enabled in listed.items():
        if name not in rendered:
            findings.append(f"/config lists engine {name!r} that the site does not render")
        if enabled is not True:
            findings.append(f"/config engine {name!r} is not enabled")
    return findings


def plugin_config_findings(body: object) -> list[str]:
    """Report listed plugins or an unreadable plugin list or entry."""

    if not isinstance(body, Mapping) or not isinstance(body.get("plugins"), list):
        return ["SearXNG /config has no readable plugin list"]
    findings: list[str] = []
    for entry in body["plugins"]:
        if not isinstance(entry, Mapping):
            return ["SearXNG /config has an unreadable plugin entry"]
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            return ["SearXNG /config has an unreadable plugin entry"]
        findings.append(f"/config lists plugin {name!r}")
    return findings


def rule_list_lines(text: str) -> tuple[str, ...]:
    """Return the journal lines carrying the rule-list marker."""

    return tuple(line for line in text.splitlines() if RULE_LIST_MARKER in line)


def is_frontend_residual(line: str) -> bool:
    """Recognize only aiohttp's URL-bearing SearXNG failure shape."""

    return (
        "ClientResponseError" in line
        and "url=" in line
        and FRONTEND_STANDIN_URL in line
    )


def is_frontend_disconnect(line: str) -> bool:
    """Recognize aiohttp's URL-free traceback line when the hop closes."""

    return "aiohttp.client_exceptions.ServerDisconnectedError:" in line and "url=" not in line


def mint_sentinel() -> str:
    """Mint the twelve-hex-character marker used by one run."""

    return f"gideon-sentinel-{token_secrets.token_hex(6)}"


def client_factory(
    *, api_key: str | None = None, token: str | None = None
) -> owui.Client:
    """Build an HTTP client for the temporary frontend's loopback port."""

    return owui.Client(BASE_URL, api_key=api_key, token=token)


class SearchSentinelContract(unittest.TestCase):
    """Check the image policy, engines, and plugin absence before nine ordered log runs.

    The engine and plugin checks each have a control on the rendered service.
    """

    guard: stackguard.LockHandle
    stack: SentinelStack
    original_secrets_dir: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.guard = stackguard.guard()
        try:
            cls.original_secrets_dir = secret_files.SECRETS_DIR
            cls.stack = SentinelStack(cls.guard)
            setattr(secret_files, "SECRETS_DIR", cls.stack.secrets)  # noqa: B010
            postgres = cls.stack.compose("up", "-d", "postgres")
            cls.stack.require_success(postgres, "docker compose up postgres")
            cls.stack.wait_healthy("postgres")
            converged = stores.converge(ContractHost(), cls.stack.directory, root=ROOT)
            if not converged.ok:
                raise AssertionError(converged.problem)
            expected_roles = tuple(spec.name for spec in stores.ROLE_SPECS)
            if converged.created_roles != expected_roles:
                raise AssertionError("store convergence created an unexpected role set")
            expected_migrations = tuple(
                sorted(path.stem for path in (ROOT / "migrations").glob("*.sql"))
            )
            if converged.applied_migrations != expected_migrations:
                raise AssertionError("store convergence applied an unexpected migration set")

            # The search services and stub start before the frontend: the frontend
            # discovers General from the stub's listing, and bootstrap's
            # live-listing step holds its attachment list on that row.
            search_services = ("searxng", "searxng-rendered", "stub", "caddy")
            search = cls.stack.compose("up", "-d", *search_services)
            cls.stack.require_success(search, f"docker compose up {' '.join(search_services)}")
            for service in search_services:
                cls.stack.wait_healthy(service)

            frontend = cls.stack.compose("up", "-d", "open-webui")
            cls.stack.require_success(frontend, "docker compose up open-webui")
            ready = owui.wait_ready(
                client_factory(), attempts=READY_ATTEMPTS, sleep=time.sleep
            )
            if not ready.ok:
                raise AssertionError(ready.problem)
            bootstrapped = owui.bootstrap(
                ContractHost(),
                client_factory,
                cls.stack.manifest,
                rendered_dir=cls.stack.directory,
            )
            if not bootstrapped.ok:
                raise AssertionError(bootstrapped.problem)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            # Absent when the stack's construction itself raised.
            if hasattr(cls, "stack"):
                setattr(secret_files, "SECRETS_DIR", cls.original_secrets_dir)  # noqa: B010
                cls.stack.down()
        finally:
            cls.guard.release()

    def test_0_frontend_page_carries_the_rendered_image_policy(self) -> None:
        self.assertTrue(self.stack.rendered["CONTENT_SECURITY_POLICY"])
        parsed = urlsplit(BASE_URL)
        assert parsed.hostname is not None and parsed.port is not None
        connection = http.client.HTTPConnection(
            parsed.hostname, parsed.port, timeout=15
        )
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            response.read()
            self.assertEqual(
                response.getheader("Content-Security-Policy"),
                self.stack.rendered["CONTENT_SECURITY_POLICY"],
            )
        finally:
            connection.close()

    def rendered_config(self) -> object:
        result = self.stack.compose(
            "exec", "-T", "searxng-rendered", "wget", "-q", "-O", "-",
            "http://127.0.0.1:8080/config",
        )
        self.stack.require_success(result, "docker compose exec searxng-rendered wget /config")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError:
            return None

    def rendered_engine_findings(self) -> list[str]:
        return engine_config_findings(self.stack.inputs.site.web.engines, self.rendered_config())

    def recreate_rendered_searxng(self) -> None:
        result = self.stack.compose("up", "-d", "--force-recreate", "searxng-rendered")
        self.stack.require_success(result, "docker compose up searxng-rendered")
        self.stack.wait_healthy("searxng-rendered")

    def test_0a_rendered_engines_are_loaded_and_enabled(self) -> None:
        findings = self.rendered_engine_findings()
        self.assertEqual(
            findings,
            [],
            "\n".join([
                *findings,
                "Fix: read the pinned image's searx/settings.yml and the engine's module "
                "for an unanswered flag or setup rule, then extend searxng_settings_document().",
            ]),
        )

    def test_0b_inactive_engine_control_reports_the_omission(self) -> None:
        omitted = self.stack.inputs.site.web.engines[-1]
        try:
            shutil.copy2(self.stack.control_settings_file, self.stack.rendered_settings_file)
            self.recreate_rendered_searxng()
            self.assertEqual(
                self.rendered_engine_findings(),
                [f"rendered engine {omitted!r} is omitted from /config"],
            )
        finally:
            self.stack.rendered_settings_file.write_text(
                SearxngSettingsArtifact().emit(self.stack.inputs)
            )
            self.recreate_rendered_searxng()

    def test_0c_rendered_settings_register_no_plugin(self) -> None:
        findings = plugin_config_findings(self.rendered_config())
        lines = rule_list_lines(self.stack.logs("searxng-rendered"))
        self.assertTrue(
            not findings and not lines,
            "\n".join([
                *findings,
                f"searxng-rendered: expected 0 {RULE_LIST_MARKER} lines, got {len(lines)}",
                "Fix: read the pinned image's searx/settings_loader.py for how a rendered "
                "plugins: mapping meets the shipped one, and searx/plugins/ for plugins "
                "registered outside the settings. Then change searxng_settings_document().",
            ]),
        )

    def test_0d_plugin_control_finds_the_remover_and_its_fetch(self) -> None:
        try:
            shutil.copy2(self.stack.plugin_control_settings_file, self.stack.rendered_settings_file)
            self.recreate_rendered_searxng()
            findings = plugin_config_findings(self.rendered_config())
            lines = rule_list_lines(self.stack.logs("searxng-rendered"))
            remover_found = f"/config lists plugin {REMOVER_PLUGIN_ID!r}" in findings
            self.assertTrue(
                remover_found and bool(lines),
                "\n".join([
                    *findings,
                    f"searxng-rendered control: expected {REMOVER_PLUGIN_ID!r} in /config "
                    f"and at least one {RULE_LIST_MARKER} line, got {len(lines)} lines",
                    "The pinned image no longer registers the shipped plugins from settings "
                    "without the plugins key, or no longer logs a failed fetch. The assertion's "
                    "zero proves nothing until the control is revised.",
                    "Fix: revise the control using searx/settings_loader.py and "
                    "searx/data/tracker_patterns.py from the pinned image.",
                ]),
            )
        finally:
            self.stack.rendered_settings_file.write_text(
                SearxngSettingsArtifact().emit(self.stack.inputs)
            )
            self.recreate_rendered_searxng()

    def prepare_run(self, *, mode: str) -> str:
        sentinel = mint_sentinel()
        self.stack.replace_env("STUB_MODE", mode)
        self.stack.replace_env("STUB_SENTINEL", sentinel)
        stub = self.stack.compose("up", "-d", "--force-recreate", "stub")
        self.stack.require_success(stub, "docker compose up stub")
        self.stack.wait_healthy("stub")
        return sentinel

    def recreate_frontend(self) -> None:
        frontend = self.stack.compose(
            "up", "-d", "--force-recreate", "open-webui"
        )
        self.stack.require_success(frontend, "docker compose up open-webui")
        ready = owui.wait_ready(
            client_factory(), attempts=READY_ATTEMPTS, sleep=time.sleep
        )
        if not ready.ok:
            raise AssertionError(ready.problem)

    def recreate_searxng(self) -> None:
        searxng = self.stack.compose(
            "up", "-d", "--force-recreate", "searxng"
        )
        self.stack.require_success(searxng, "docker compose up searxng")
        self.stack.wait_healthy("searxng")

    def recreate_caddy(self, upstream: str) -> None:
        self.stack.write_caddyfile(upstream)
        result = self.stack.compose("up", "-d", "--force-recreate", "caddy")
        self.stack.require_success(result, "docker compose up caddy")
        self.stack.wait_healthy("caddy")

    def searxng_errors(self) -> Mapping[str, object]:
        result = self.stack.compose(
            "exec", "-T", "searxng", "wget", "-q", "-O", "-",
            "http://127.0.0.1:8080/stats/errors",
        )
        self.stack.require_success(result, "docker compose exec searxng wget /stats/errors")
        try:
            body = json.loads(result.stdout)
        except json.JSONDecodeError:
            body = None
        if not isinstance(body, Mapping):
            raise AssertionError(
                "searxng: /stats/errors is not an engine mapping. "
                "Fix: read the pinned image's error-statistics response shape."
            )
        return body

    def managed_turn(self, sentinel: str) -> owuiturn.StoredTurn:
        password = (self.stack.secrets / EVAL_PASSWORD_SECRET).read_text().rstrip(
            "\r\n"
        )
        token = owuiturn.signin(
            client_factory, EVAL_IDENTITY.email, password
        )
        client = client_factory(token=token)
        listed_model = owuiturn.require_listed_model(
            client, GENERAL_MODEL_ID, rendered_dir=self.stack.directory
        )
        if isinstance(listed_model, Problem):
            raise AssertionError(listed_model.problem)
        before = owuiturn.chat_ids(client)
        user_id = str(uuid.uuid4())
        assistant_id = str(uuid.uuid4())
        problem = owuiturn.managed_turn(
            client,
            listed_model=listed_model,
            prompt=f"Search the web for {sentinel} and summarize the result.",
            user_id=user_id,
            assistant_id=assistant_id,
            timestamp=int(time.time()),
            features={"web_search": True},
        )
        if problem is not None:
            raise AssertionError("managed turn refused")
        found = owuiturn.find_turn_chat(
            client,
            ids_before=before,
            user_id=user_id,
            assistant_id=assistant_id,
        )
        try:
            stored = found.stored
            if stored is None:
                raise AssertionError(found.refusal().problem)
            if stored.assistant is None:
                raise AssertionError("managed turn did not store an assistant message")
            return stored
        finally:
            if found.chat_id is not None:
                deleted = owuiturn.delete_chat(client, found.chat_id)
                if deleted is not None:
                    raise AssertionError("managed turn chat cleanup failed")

    def assert_zero_counts(
        self, observed: Mapping[str, tuple[int, tuple[str, ...]]]
    ) -> None:
        for source, (count, _lines) in observed.items():
            self.assertEqual(
                count,
                0,
                f"{source}: expected sentinel count 0, got {count}",
            )

    def assert_only_source(
        self,
        observed: Mapping[str, tuple[int, tuple[str, ...]]],
        source_name: str,
    ) -> None:
        for source, (count, _lines) in observed.items():
            if source == source_name:
                self.assertGreater(
                    count, 0, f"{source}: expected sentinel count greater than 0"
                )
            else:
                self.assertEqual(
                    count,
                    0,
                    f"{source}: expected sentinel count 0, got {count}",
                )

    def test_1_happy_path(self) -> None:
        sentinel = self.prepare_run(mode="ok")
        self.managed_turn(sentinel)
        observed = enumerate_logs(self.stack, sentinel)
        self.assert_zero_counts(observed)
        hop = urlsplit(searxng_query_url())
        hop_uris = []
        for record in self.stack.json_logs("caddy"):
            logger = record.get("logger")
            request = record.get("request")
            if (
                isinstance(logger, str)
                and (logger == "http.log.access" or logger.startswith("http.log.access."))
                and isinstance(request, Mapping)
                and request.get("host") == hop.netloc
            ):
                hop_uris.append(request.get("uri"))
        redacted_access = hop_uris.count(f"{hop.path}?redacted")
        self.assertGreater(
            redacted_access, 0,
            f"caddy: expected a redacted search hop access line, got {redacted_access}",
        )
        unredacted_access = sum(
            not isinstance(uri, str) or ("?" in uri and uri.partition("?")[2] != "redacted")
            for uri in hop_uris
        )
        self.assertEqual(
            unredacted_access, 0,
            f"caddy: expected no unredacted search hop access lines, got {unredacted_access}",
        )
        evidence = self.stack.logs("stub")
        for marker in (
            "POST /v1/chat/completions status=200",
            "GET /json status=200 sentinel=yes",
            "GET /search status=200",
            "GET /page/",
        ):
            evidence_count = evidence.count(marker)
            self.assertGreater(
                evidence_count,
                0,
                f"stub: expected request evidence count > 0, got {evidence_count}",
            )

    def test_2_searxng_engine_error(self) -> None:
        sentinel = self.prepare_run(mode="engine-error")
        self.managed_turn(sentinel)
        observed = enumerate_logs(self.stack, sentinel)
        self.assert_zero_counts(observed)
        # The path is proven to have run by the stub's own log (the Bing-shaped
        # request reached it and was answered 500, the JSON engine still
        # served results) and by SearXNG's error statistics, since the engine
        # logger's level drops its ErrorContext warning.
        stub_evidence = self.stack.logs("stub")
        for marker in ("GET /search status=500", "GET /json status=200 sentinel=yes"):
            evidence_count = stub_evidence.count(marker)
            self.assertGreater(
                evidence_count,
                0,
                f"stub: expected request evidence count > 0, got {evidence_count}",
            )
        evidence = self.stack.logs("searxng")
        error_context_count = sum(
            "ErrorContext" in line
            for line in evidence.splitlines()
        )
        self.assertEqual(
            error_context_count,
            0,
            f"searxng: expected ErrorContext count 0, got {error_context_count}",
        )
        self.assertTrue(
            "bing" in self.searxng_errors(),
            "searxng: expected an error-statistics entry for bing",
        )

    def test_2a_brave_parser_error_is_silenced(self) -> None:
        shutil.copy2(self.stack.brave_settings_file, self.stack.settings_file)
        self.recreate_searxng()
        sentinel = self.prepare_run(mode="brave-error")
        self.managed_turn(sentinel)
        self.assert_zero_counts(enumerate_logs(self.stack, sentinel))
        evidence_count = self.stack.logs("stub").count(
            "GET /brave/search status=200 sentinel=yes"
        )
        self.assertGreater(
            evidence_count, 0,
            f"stub: expected Brave request evidence count > 0, got {evidence_count}",
        )
        self.assertTrue(
            "brave" in self.searxng_errors(),
            "searxng: expected an error-statistics entry for brave. Fix: re-read the "
            "pinned module's parser and reshape the fixture so it raises.",
        )

    def test_2b_brave_parser_error_control_finds_the_sentinel(self) -> None:
        try:
            shutil.copy2(self.stack.brave_settings_file, self.stack.settings_file)
            shutil.copy2(self.stack.engine_control_logging_file, self.stack.logging_file)
            self.recreate_searxng()
            sentinel = self.prepare_run(mode="brave-error")
            self.managed_turn(sentinel)
            observed = enumerate_logs(self.stack, sentinel)
            self.assert_zero_counts({
                source: counts for source, counts in observed.items() if source != "searxng"
            })
            count, lines = observed["searxng"]
            self.assertGreater(
                count, 0,
                f"searxng: expected Brave control sentinel count > 0, got {count}. "
                "Fix: if the pinned image stopped printing the parser exception, "
                "update the record explaining the silence.",
            )
            mismatches = sum("unexpected token in data array" not in line for line in lines)
            self.assertEqual(
                mismatches, 0,
                f"searxng: Brave parser-exception shape mismatch count {mismatches}",
            )
        finally:
            self.stack.settings_file.write_text(dump(_stub_settings_document(self.stack.inputs)))
            self.stack.logging_file.write_text(SearxngLoggingArtifact().emit(self.stack.inputs))
            self.recreate_searxng()

    def assert_search_hop_closes(self, *, mode: str, path: str, status: int) -> None:
        sentinel = self.prepare_run(mode=mode)
        self.recreate_caddy(STUB_ADDRESS)
        self.stack.replace_env("SEARXNG_QUERY_URL", urljoin(searxng_query_url(), path))
        self.recreate_frontend()
        stored = self.managed_turn(sentinel)
        self.assert_zero_counts(enumerate_logs(self.stack, sentinel))

        requests = self.stack.logs("stub").count(f"GET {path} status={status} sentinel=yes")
        self.assertGreater(requests, 0, f"stub: expected a marked request answered with {status}")
        frontend = self.stack.logs("open-webui")
        self.assertTrue(
            "Web search failed" in frontend, "open-webui: expected a web search failure line",
        )
        self.assertFalse("ClientResponseError" in frontend, "open-webui: found a response error")
        self.assertTrue(
            any(is_frontend_disconnect(line) for line in frontend.splitlines()),
            "open-webui: expected a ServerDisconnectedError traceback line without a URL",
        )

        assistant = stored.assistant
        assert assistant is not None  # managed_turn requires a stored assistant message
        history = assistant.get("statusHistory")
        self.assertTrue(
            isinstance(history, list) and any(
                isinstance(row, Mapping)
                and row.get("action") == "web_search"
                and row.get("done") is True
                and row.get("error") is True
                and row.get("description") == SEARCH_ERROR
                for row in history
            ),
            "stored assistant message: expected a finished web search with the fixed error",
        )
        self.assertFalse(
            bool(assistant.get("sources")), "stored assistant message: found search sources",
        )

    def test_3_frontend_searxng_error(self) -> None:
        self.assert_search_hop_closes(
            mode="engine-error", path=urlsplit(FRONTEND_STANDIN_URL).path, status=500,
        )

    def test_3a_frontend_searxng_non_json(self) -> None:
        self.assert_search_hop_closes(mode="ok", path="/search", status=200)

    def test_3b_frontend_searxng_direct_control(self) -> None:
        sentinel = self.prepare_run(mode="engine-error")
        self.stack.replace_env("SEARXNG_QUERY_URL", FRONTEND_STANDIN_URL)
        self.recreate_frontend()
        self.managed_turn(sentinel)
        observed = enumerate_logs(self.stack, sentinel)
        # The residual is real on the pinned frontend, so the frontend's count
        # is required to be positive: a zero here means the frontend stopped
        # printing the URL, and the residual's record is what changes then.
        self.assert_only_source(observed, "open-webui")
        residual_mismatches = sum(
            not is_frontend_residual(line) for line in observed["open-webui"][1]
        )
        self.assertEqual(
            residual_mismatches,
            0,
            f"open-webui: residual-shape mismatch count {residual_mismatches}",
        )

    def test_4_searxng_control(self) -> None:
        sentinel = self.prepare_run(mode="engine-error")
        self.recreate_caddy(searxng_upstream_address())
        self.stack.replace_env("SEARXNG_QUERY_URL", searxng_query_url())
        self.stack.replace_env("GLOBAL_LOG_LEVEL", self.stack.rendered["GLOBAL_LOG_LEVEL"])
        self.recreate_frontend()
        shutil.copy2(self.stack.control_logging_file, self.stack.logging_file)
        self.recreate_searxng()
        self.managed_turn(sentinel)
        observed = enumerate_logs(self.stack, sentinel)
        self.assert_only_source(observed, "searxng")
        request_failure_mismatches = sum(
            "HTTP Request failed" not in line for line in observed["searxng"][1]
        )
        self.assertEqual(
            request_failure_mismatches,
            0,
            f"searxng: request-failure shape mismatch count {request_failure_mismatches}",
        )
        self.assertEqual(
            observed["audit"][0],
            0,
            f"audit: expected sentinel count 0, got {observed['audit'][0]}",
        )

    def test_5_frontend_control(self) -> None:
        sentinel = self.prepare_run(mode="engine-error")
        self.stack.replace_env("GLOBAL_LOG_LEVEL", "DEBUG")
        self.recreate_frontend()
        self.managed_turn(sentinel)
        observed = enumerate_logs(self.stack, sentinel)
        self.assertGreater(
            observed["open-webui"][0],
            0,
            f"open-webui: expected sentinel count greater than 0, got {observed['open-webui'][0]}",
        )
        self.assertEqual(
            observed["audit"][0],
            0,
            f"audit: expected sentinel count 0, got {observed['audit'][0]}",
        )


if __name__ == "__main__":
    unittest.main()
