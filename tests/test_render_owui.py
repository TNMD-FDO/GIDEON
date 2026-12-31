"""The frontend's rendered artifacts: env, env_file, manifest, and reconcile units."""

import json
import unittest
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from string import Template
from typing import cast
from unittest import mock

import yaml  # type: ignore[import-untyped]
from regenerate_render_fixtures import FIXED_SECRETS
from test_render import artifact_source_files, declared_source_files, render_templates
from test_render_qdrant import assert_read_token

from gideon.host import querytemplate, report, secrets
from gideon.host.courts import load_court_map
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import NO_PROXY_LOCAL, load_image_lock, parse_registry
from gideon.host.lock import load_host_lock
from gideon.host.models import (
    GIGABYTE,
    HardwareProfile,
    load_models_lock,
    select_profile,
)
from gideon.host.owuifeedbackshapes import FEEDBACK_LIST_ROUTE
from gideon.host.render import ARTIFACTS, RenderInputs, render_all
from gideon.host.render.api import (
    API_INSTRUCTION_PATH,
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    EXTRACTION_SIZE_LIMIT_MB,
    TURN_READER_SECRET_NAME,
    UPLOAD_SECRET_NAME,
    api_base_url,
    extraction_base_url,
)
from gideon.host.render.ci import CI_BASE_URL, ci_compose_document
from gideon.host.render.compose import NETWORK_NAME, service_names
from gideon.host.render.drill import (
    DRILL_PORT,
    DRILL_PROJECT,
    DRILL_ROOT,
    drill_compose_document,
)
from gideon.host.render.engine import ENGINE_SERVICE_NAME
from gideon.host.render.facts import HostFacts
from gideon.host.render.opensearch import (
    OPENSEARCH_METRICS_SECRET_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.render.owui import (
    ALLOWED_ENDPOINTS,
    AUDIO_STT_PLACEHOLDER_CONTENT_TYPE,
    AUDIT_EXCLUDED_PATHS,
    AUDIT_LOG_FILE,
    BANNERS_ROUTE,
    BREAK_GLASS,
    CONTENT_EXTRACTION_ENGINE,
    CONTENT_SECURITY_POLICY,
    EVAL_IDENTITY,
    GENERAL_CAPABILITIES,
    GENERAL_FUNCTION_CALLING,
    GENERAL_MODEL_ID,
    GENERAL_TEMPLATE,
    LEGAL_COPY_DESCRIPTION,
    LEGAL_COPY_ID,
    LEGAL_COPY_NAME,
    LEGAL_COPY_TEMPLATE,
    LEGAL_PIPE_DESCRIPTION,
    LEGAL_PIPE_ID,
    LEGAL_PIPE_NAME,
    LEGAL_PIPE_TEMPLATE,
    LEGAL_STARTERS_TEMPLATE,
    LEGAL_TEMPLATE,
    MODEL_GRANT_CREATED_AT,
    MODEL_GRANT_ID,
    MODEL_GRANT_RESOURCE_TYPE,
    OWUI_COLLECTION_NAMES,
    OWUI_COLLECTION_PREFIX,
    OWUI_DATA_DIR,
    OWUI_SECRET_NAMES,
    PERMISSIONS_TEMPLATE,
    SERVICE_GROUP,
    SYNC_ROW_CREATED_AT,
    SYNC_ROW_UPDATED_AT,
    SYNC_ROW_USER_ID,
    WEB_LOADER_TIMEOUT_SECONDS,
    WEB_LOADER_USER_AGENT,
    WEB_SEARCH_CONFIRMATION_TEXT,
    WEB_SEARCH_RESULT_COUNT,
    ApiInstructionArtifact,
    ApplyManifestArtifact,
    OwuiEnvArtifact,
    general_instruction_text,
    general_preset_record,
    general_texts,
    legal_starters,
    legal_texts,
    model_record_ids,
    owui_environment,
    owui_secret_environment,
    owui_secret_names,
    permission_tree,
    webui_origin,
)
from gideon.host.render.pgbackrest import PG_BACKREST_CONF_PATH, REPOSITORY_PATH
from gideon.host.render.qdrant import (
    QDRANT_READ_ONLY_SECRET_NAME,
    QDRANT_SECRET_NAME,
    QDRANT_SERVICE_NAME,
    qdrant_rest_url,
)
from gideon.host.render.searxng import searxng_query_url
from gideon.host.render.services import declared_sources
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.postgres import (
    POSTGRES_LOG_SETTINGS,
    POSTGRES_SERVER_SETTINGS,
    POSTGRES_SHM_SIZE_BYTES,
    PostgresService,
)
from gideon.host.render.systemd import (
    BACKUP_CALENDAR,
    DRILL_CALENDAR,
    RECONCILE_CALENDAR,
    VERIFY_ALL_CALENDAR,
    BackupServiceArtifact,
    BackupTimerArtifact,
    DrillServiceArtifact,
    DrillTimerArtifact,
    ReconcileServiceArtifact,
    ReconcileTimerArtifact,
    VerifyServiceArtifact,
    VerifyTimerArtifact,
)
from gideon.host.site import group_name, load_site
from gideon.turn.answer import LEGAL_BRANCH

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
DN_GROUPS = ROOT / "tests/fixtures/site/dn-groups.yaml"
TEMPLATE_PATHS = tuple(
    dict.fromkeys(path for artifact in ARTIFACTS for path in artifact.template_paths)
)
SECRETS = {
    "ldap_bind_password": "bind-$-'\"#password",
    "postgres_openwebui_password": "p@ss/word",
    "gideon_admin_password": "admin-password",
    "engine_api_key": "engine-api-key",
    "embed_api_key": "embed-api-key",
    "gideon_api_key": "gideon-api-key",
    EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
    "searxng_secret_key": "searxng-secret-key",
    "qdrant_api_key": "qdrant-api-key",
    "qdrant_read_only_api_key": "qdrant-read-only-api-key",
    "pgbackrest_repository_passphrase": FIXED_SECRETS["pgbackrest_repository_passphrase"],
}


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
        secrets=dict(SECRETS),
        checkout="/opt/gideon",
        source_digests=dict.fromkeys(declared_sources(), "sha256:" + "0" * 64),
        egress=egress,
        courts=courts,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _frontend_environments(site_path: Path = EXAMPLE) -> dict[str, Mapping[str, str]]:
    rendered_inputs = inputs(site_path)
    return {
        "gpu": owui_environment(rendered_inputs),
        "no-gpu": owui_environment(inputs(site_path, no_gpu=True)),
        "disconnected": owui_environment(rendered_inputs, engine=False),
        "drill": owui_environment(
            rendered_inputs, engine=False, store=False, webui_url=f"http://127.0.0.1:{DRILL_PORT}"
        ),
        "sibling": owui_environment(
            rendered_inputs, search=False, directory=False, webui_url=CI_BASE_URL
        ),
    }


class Environment(unittest.TestCase):
    def test_reply_editing_is_off_in_the_frontend_environment(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                env = owui_environment(inputs(site_path, no_gpu=no_gpu))
                self.assertEqual(env["USER_PERMISSIONS_CHAT_EDIT"], "false")

    def test_extraction_settings_route_uploads_to_the_hook_on_every_frontend(self) -> None:
        expected = {
            "CONTENT_EXTRACTION_ENGINE": CONTENT_EXTRACTION_ENGINE,
            "EXTERNAL_DOCUMENT_LOADER_URL": extraction_base_url(),
            "AUDIO_STT_SUPPORTED_CONTENT_TYPES": AUDIO_STT_PLACEHOLDER_CONTENT_TYPE,
            "RAG_FILE_MAX_SIZE": str(EXTRACTION_SIZE_LIMIT_MB),
        }
        self.assertEqual(CONTENT_EXTRACTION_ENGINE, "external")
        self.assertEqual(AUDIO_STT_PLACEHOLDER_CONTENT_TYPE, "application/x-gideon-no-speech-to-text")
        for site_path in (EXAMPLE, SECOND):
            for shape, env in _frontend_environments(site_path).items():
                with self.subTest(site=site_path.name, shape=shape):
                    self.assertEqual({name: env[name] for name in expected}, expected)
                    self.assertNotIn("CONTENT_EXTRACTION_SUPPORTED_MEDIA_MIME_TYPES", env)
                    self.assertNotIn("EXTERNAL_DOCUMENT_LOADER_HEADERS", env)
                    self.assertNotIn("EXTERNAL_DOCUMENT_LOADER_API_KEY", env)
                    self.assertNotIn(SECRETS[EXTRACTION_SECRET_NAME], env.values())

    def test_empty_extraction_url_refuses_with_the_release_fix(self) -> None:
        with mock.patch("gideon.host.render.owui.extraction_base_url", return_value=""):
            for no_gpu in (False, True):
                with self.subTest(no_gpu=no_gpu), self.assertRaises(ValueError) as ctx:
                    owui_environment(inputs(no_gpu=no_gpu))
                message = str(ctx.exception)
                self.assertIn("EXTERNAL_DOCUMENT_LOADER_URL", message)
                self.assertIn("empty", message)
                self.assertIn("release is broken", message)
                self.assertIn(f"Run {report.command('apply')} from a released tag", message)

    def test_every_proxied_frontend_keeps_uploads_off_the_proxy(self) -> None:
        for shape, env in _frontend_environments(SECOND).items():
            with self.subTest(shape=shape):
                expected = f"{NO_PROXY_LOCAL},caddy,postgres,open-webui,{API_SERVICE_NAME}"
                if shape != "drill":
                    expected += f",{QDRANT_SERVICE_NAME}"
                self.assertEqual(env["NO_PROXY"], expected)
                self.assertNotIn("HTTP_PROXY", env)
                self.assertNotIn("HTTPS_PROXY", env)

    def test_store_settings_apply_on_every_host_independent_of_engine(self) -> None:
        expected = {
            "VECTOR_DB": "qdrant",
            "QDRANT_URI": qdrant_rest_url(),
            "QDRANT_COLLECTION_PREFIX": OWUI_COLLECTION_PREFIX,
            "ENABLE_QDRANT_MULTITENANCY_MODE": "true",
            "QDRANT_PREFER_GRPC": "false",
        }
        self.assertTrue(qdrant_rest_url().startswith("http://"))
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                rendered_inputs = inputs(site_path, no_gpu=no_gpu)
                for engine in (True, False):
                    environment = owui_environment(rendered_inputs, engine=engine)
                    self.assertEqual(
                        {name: environment[name] for name in expected}, expected
                    )
                    self.assertNotIn(
                        SECRETS[QDRANT_READ_ONLY_SECRET_NAME], environment.values()
                    )
                    self.assertNotIn(SECRETS["qdrant_api_key"], environment.values())
                    for name in (
                        "QDRANT_ON_DISK",
                        "QDRANT_HNSW_M",
                        "QDRANT_GRPC_PORT",
                        "QDRANT_TIMEOUT",
                    ):
                        self.assertNotIn(name, environment)
                without_store = owui_environment(rendered_inputs, store=False)
                for name in expected:
                    self.assertNotIn(name, without_store)

    def test_rating_switch_is_on_for_every_rendered_host_kind(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site_path=site_path, no_gpu=no_gpu):
                env = owui_environment(inputs(site_path, no_gpu=no_gpu))
                self.assertEqual(env["ENABLE_MESSAGE_RATING"], "true")

    def test_allowlist_ends_with_the_exact_feedback_and_banner_routes(self) -> None:
        self.assertEqual(len(ALLOWED_ENDPOINTS), 10)
        self.assertEqual(ALLOWED_ENDPOINTS[-2:], (FEEDBACK_LIST_ROUTE, BANNERS_ROUTE))
        self.assertEqual(BANNERS_ROUTE, "/api/v1/configs/banners")
        self.assertNotIn("/api/v1/configs", ALLOWED_ENDPOINTS)

    def test_feature_switches_apply_to_every_frontend_environment(self) -> None:
        for frontend, environment in _frontend_environments().items():
            with self.subTest(frontend=frontend):
                for name in (
                    "ENABLE_NOTES",
                    "ENABLE_CALENDAR",
                    "ENABLE_CHANNELS",
                    "ENABLE_AUTOMATIONS",
                    "ENABLE_COMMUNITY_SHARING",
                ):
                    self.assertEqual(environment[name], "false", name)
                self.assertNotIn("ENABLE_FOLDERS", environment)

    def test_security_headers_apply_to_every_frontend_environment(self) -> None:
        for frontend, environment in _frontend_environments().items():
            with self.subTest(frontend=frontend):
                self.assertEqual(environment["REFERRER_POLICY"], "same-origin")
                directives = environment["CONTENT_SECURITY_POLICY"].split("; ")
                self.assertEqual(
                    directives,
                    ["img-src 'self' data: blob:", "frame-src 'self'", "media-src 'self' data: blob:"],
                )

    def test_webui_origin_normalizes_the_url(self) -> None:
        for url, origin in (
            ("HTTPS://viewer@FRONTEND.EXAMPLE.INVALID:443/chat?view=all#sources", "https://frontend.example.invalid"),
            ("http://frontend.example.invalid:80/", "http://frontend.example.invalid"),
            ("https://frontend.example.invalid:8443/chat", "https://frontend.example.invalid:8443"),
            ("http://[2001:DB8::1]:8080/", "http://[2001:db8::1]:8080"),
            ("http://[2001:0db8:0000:0000:0000:0000:0000:0001]/", "http://[2001:db8::1]"),
            ("https://XN--BRO-HOA.example.invalid/", "https://xn--bro-hoa.example.invalid"),
            ("https://frontend.example.invalid./chat", "https://frontend.example.invalid."),
        ):
            with self.subTest(url=url):
                self.assertEqual(webui_origin(url), origin)

    def test_webui_origin_refuses_invalid_urls_with_the_hostname_fix(self) -> None:
        for url in (
            "ftp://frontend.example.invalid",
            "https:///chat",
            "https://frontend.example.invalid:invalid",
            "https://frontend example.invalid",
            "https://frontend_.example.invalid",
            "https://büro.example.invalid",
            "https://faß.example.invalid",
            "https://frontend.example.invalid..",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(
                ValueError, r"Correct hostname in /etc/gideon/site\.yaml, then re-run render\.$"
            ):
                webui_origin(url)

    def test_explicit_webui_url_keeps_its_one_origin_with_https_address(self) -> None:
        base = inputs(SECOND)
        self.assertTrue(base.site.https_address)
        for url, origin in (
            (f"https://{base.site.hostname}", f"https://{base.site.hostname}"),
            ("https://FRONTEND.EXAMPLE.INVALID:8443/chat", "https://frontend.example.invalid:8443"),
        ):
            with self.subTest(url=url):
                environment = owui_environment(base, webui_url=url)
                self.assertEqual(environment["WEBUI_URL"], url)
                self.assertEqual(environment["CORS_ALLOW_ORIGIN"], origin)

    def test_interface_defaults_apply_to_every_frontend_environment(self) -> None:
        for frontend, environment in _frontend_environments().items():
            with self.subTest(frontend=frontend):
                settings = json.loads(environment["DEFAULT_INTERFACE_SETTINGS"])
                self.assertEqual(settings, {"richTextInput": False, "insertSuggestionPrompt": True})
                self.assertIs(settings["richTextInput"], False)
                self.assertIs(settings["insertSuggestionPrompt"], True)

    def test_the_identity_and_policy_env_is_the_spec_verbatim(self) -> None:
        env = owui_environment(inputs())
        self.assertEqual(env["WEBUI_NAME"], "GIDEON")
        self.assertEqual(env["WEBUI_URL"], "https://gideon.example.org")
        self.assertEqual(env["ENABLE_PERSISTENT_CONFIG"], "false")
        self.assertEqual(env["ENABLE_SIGNUP"], "false")
        self.assertEqual(env["DEFAULT_USER_ROLE"], "user")
        self.assertEqual(env["WEBUI_ADMIN_EMAIL"], BREAK_GLASS.email)
        self.assertEqual(env["WEBUI_SECRET_KEY_FILE"], "/run/secrets/webui_secret_key")
        self.assertEqual(env["JWT_EXPIRES_IN"], "12h")
        self.assertEqual(env["WEBUI_SESSION_COOKIE_SAME_SITE"], "strict")
        self.assertEqual(env["GLOBAL_LOG_LEVEL"], "INFO")
        self.assertEqual(env["AUDIT_LOG_LEVEL"], "METADATA")
        self.assertEqual(env["AUDIT_LOGS_FILE_PATH"], AUDIT_LOG_FILE)
        self.assertEqual(env["ENABLE_AUDIT_STDOUT"], "false")
        self.assertEqual(env["AUDIT_EXCLUDED_PATHS"], AUDIT_EXCLUDED_PATHS)
        self.assertEqual(env["ENABLE_AUDIT_GET_REQUESTS"], "false")
        self.assertEqual(env["AUDIT_UVICORN_LOGGER_NAMES"], "uvicorn.error")
        for name in (
            "ENABLE_OTEL",
            "ENABLE_OTEL_TRACES",
            "ENABLE_OTEL_METRICS",
            "ENABLE_OTEL_LOGS",
            "ENABLE_QUERIES_CACHE",
            "LOGURU_DIAGNOSE",
        ):
            self.assertEqual(env[name], "false")
        self.assertEqual(env["ENABLE_API_KEYS"], "true")
        self.assertEqual(env["ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS"], "true")
        self.assertEqual(env["API_KEYS_ALLOWED_ENDPOINTS"], ",".join(ALLOWED_ENDPOINTS))
        self.assertEqual(env["BYPASS_EMBEDDING_AND_RETRIEVAL"], "true")
        self.assertEqual(env["BYPASS_WEB_SEARCH_EMBEDDING_AND_RETRIEVAL"], "true")
        self.assertEqual(env["ENABLE_WEB_SEARCH"], "true")
        self.assertEqual(env["WEB_SEARCH_ENGINE"], "searxng")
        self.assertEqual(env["SEARXNG_QUERY_URL"], searxng_query_url())
        self.assertEqual(env["WEB_SEARCH_RESULT_COUNT"], str(WEB_SEARCH_RESULT_COUNT))
        self.assertEqual(env["WEB_LOADER_ENGINE"], "safe_web")
        self.assertEqual(env["USER_AGENT"], WEB_LOADER_USER_AGENT)
        self.assertEqual(env["WEB_LOADER_TIMEOUT"], str(WEB_LOADER_TIMEOUT_SECONDS))
        self.assertEqual(env["BYPASS_WEB_SEARCH_WEB_LOADER"], "false")
        self.assertEqual(env["WEB_SEARCH_TRUST_ENV"], "true")
        self.assertEqual(env["ENABLE_WEB_LOADER_SSL_VERIFICATION"], "true")
        self.assertEqual(env["ENABLE_WEB_SEARCH_CONFIRMATION"], "true")
        self.assertEqual(
            env["WEB_SEARCH_CONFIRMATION_CONTENT"], WEB_SEARCH_CONFIRMATION_TEXT
        )
        self.assertEqual(env["WEB_SEARCH_DOMAIN_FILTER_LIST"], "[]")
        self.assertEqual(env["DEFAULT_MODELS"], GENERAL_MODEL_ID)
        self.assertEqual(env["ENABLE_EVALUATION_ARENA_MODELS"], "false")
        self.assertEqual(env["ENABLE_OPENAI_API"], "true")
        self.assertEqual(env["OPENAI_API_BASE_URLS"], api_base_url())
        self.assertEqual(env["ENABLE_FORWARD_USER_INFO_HEADERS"], "true")
        self.assertEqual(env["TASK_MODEL_EXTERNAL"], GENERAL_MODEL_ID)
        self.assertEqual(
            {
                name: env[name]
                for name in (
                    "ENABLE_TITLE_GENERATION",
                    "ENABLE_TAGS_GENERATION",
                    "ENABLE_SEARCH_QUERY_GENERATION",
                    "QUERY_GENERATION_PROMPT_TEMPLATE",
                    "ENABLE_RETRIEVAL_QUERY_GENERATION",
                    "ENABLE_FOLLOW_UP_GENERATION",
                    "ENABLE_AUTOCOMPLETE_GENERATION",
                    "DEFAULT_MODELS",
                    "MODEL_ORDER_LIST",
                )
            },
            {
                "ENABLE_TITLE_GENERATION": "true",
                "ENABLE_TAGS_GENERATION": "false",
                "ENABLE_SEARCH_QUERY_GENERATION": "true",
                "QUERY_GENERATION_PROMPT_TEMPLATE": querytemplate.TEMPLATE,
                "ENABLE_RETRIEVAL_QUERY_GENERATION": "false",
                "ENABLE_FOLLOW_UP_GENERATION": "false",
                "ENABLE_AUTOCOMPLETE_GENERATION": "false",
                "DEFAULT_MODELS": GENERAL_MODEL_ID,
                "MODEL_ORDER_LIST": '["gideon-general","gideon-legal"]',
            },
        )
        self.assertEqual(
            set(env) - set(owui_environment(inputs(), engine=False)),
            {
                "OPENAI_API_BASE_URLS",
                "ENABLE_FORWARD_USER_INFO_HEADERS",
                "TASK_MODEL_EXTERNAL",
                "ENABLE_TITLE_GENERATION",
                "ENABLE_TAGS_GENERATION",
                "ENABLE_SEARCH_QUERY_GENERATION",
                "QUERY_GENERATION_PROMPT_TEMPLATE",
                "ENABLE_RETRIEVAL_QUERY_GENERATION",
                "ENABLE_FOLLOW_UP_GENERATION",
                "ENABLE_AUTOCOMPLETE_GENERATION",
                "DEFAULT_MODELS",
                "MODEL_ORDER_LIST",
                "WEB_SEARCH_ENGINE",
                "SEARXNG_QUERY_URL",
                "WEB_SEARCH_RESULT_COUNT",
                "WEB_LOADER_ENGINE",
                "USER_AGENT",
                "WEB_LOADER_TIMEOUT",
                "BYPASS_WEB_SEARCH_WEB_LOADER",
                "WEB_SEARCH_TRUST_ENV",
                "ENABLE_WEB_LOADER_SSL_VERIFICATION",
                "ENABLE_WEB_SEARCH_CONFIRMATION",
                "WEB_SEARCH_CONFIRMATION_CONTENT",
                "WEB_SEARCH_DOMAIN_FILTER_LIST",
            },
        )
        # With no OPENAI_API_CONFIGS, the pinned frontend uses the Chat
        # Completions path that supports withholding.
        for name in ("OPENAI_API_CONFIGS", "TASK_MODEL", "TASK_MODEL_PARAMS", "TEMPERATURE"):
            self.assertNotIn(name, env)
        self.assertEqual(env["ENABLE_VERSION_UPDATE_CHECK"], "false")
        self.assertEqual(env["RAG_EMBEDDING_MODEL"], "")
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        for name in ("RAG_EMBEDDING_ENGINE", "OFFLINE_MODE", "RAG_EMBEDDING_MODEL_AUTO_UPDATE"):
            self.assertNotIn(name, env)
        self.assertEqual(env["CONTENT_SECURITY_POLICY"], CONTENT_SECURITY_POLICY)
        self.assertNotIn("NO_PROXY", env)
        for value in env.values():
            self.assertNotIn("password", value.lower())

    def test_logging_audit_and_telemetry_posture_is_on_every_host_and_the_drill(self) -> None:
        """The pinned search-path posture is present on GPU, no-GPU, and drill frontends."""

        posture = {
            "GLOBAL_LOG_LEVEL": "INFO",
            "AUDIT_LOG_LEVEL": "METADATA",
            "AUDIT_LOGS_FILE_PATH": AUDIT_LOG_FILE,
            "ENABLE_AUDIT_STDOUT": "false",
            "AUDIT_EXCLUDED_PATHS": AUDIT_EXCLUDED_PATHS,
            "ENABLE_AUDIT_GET_REQUESTS": "false",
            "AUDIT_UVICORN_LOGGER_NAMES": "uvicorn.error",
            "ENABLE_OTEL": "false",
            "ENABLE_OTEL_TRACES": "false",
            "ENABLE_OTEL_METRICS": "false",
            "ENABLE_OTEL_LOGS": "false",
            "ENABLE_QUERIES_CACHE": "false",
            "LOGURU_DIAGNOSE": "false",
            "RAG_EMBEDDING_MODEL": "",
            "HF_HUB_OFFLINE": "1",
            "CONTENT_SECURITY_POLICY": CONTENT_SECURITY_POLICY,
        }
        drill = drill_compose_document(inputs())
        services = drill["services"]
        assert isinstance(services, Mapping)
        for name in (EXTRACTION_SECRET_NAME, UPLOAD_SECRET_NAME):
            self.assertIn(name, services[API_SERVICE_NAME]["secrets"])
            self.assertNotIn(name, services["open-webui"]["secrets"])
        drill_environment = services["open-webui"]["environment"]
        assert isinstance(drill_environment, Mapping)
        for environment in (
            owui_environment(inputs()),
            owui_environment(inputs(no_gpu=True)),
            owui_environment(inputs(), engine=False),
            drill_environment,
        ):
            with self.subTest(environment=environment):
                self.assertEqual(
                    {name: environment[name] for name in posture}, posture
                )
                self.assertNotIn("ENABLE_LOCAL_WEB_FETCH", environment)
        self.assertNotIn("ENABLE_RETRIEVAL_QUERY_GENERATION", drill_environment)

    def test_the_ldap_block_gates_login_on_the_users_group_dn(self) -> None:
        env = owui_environment(inputs())
        self.assertEqual(env["LDAP_SERVER_HOST"], "example.org")
        self.assertEqual(env["LDAP_SERVER_PORT"], "636")
        self.assertEqual(env["LDAP_USE_TLS"], "true")
        self.assertEqual(env["LDAP_VALIDATE_CERT"], "true")
        self.assertEqual(env["LDAP_CA_CERT_FILE"], "/etc/gideon/ca.pem")
        self.assertEqual(env["LDAP_APP_DN"], "svc-gideon-ldap@example.org")
        self.assertEqual(env["LDAP_SEARCH_FILTERS"], "(memberOf=CN=GIDEON-Users,CN=Users,DC=example,DC=org)")
        self.assertEqual(env["LDAP_ATTRIBUTE_FOR_USERNAME"], "sAMAccountName")
        self.assertEqual(env["LDAP_ATTRIBUTE_FOR_MAIL"], "userPrincipalName")
        self.assertEqual(env["ENABLE_LDAP_GROUP_MANAGEMENT"], "true")
        self.assertEqual(env["ENABLE_LDAP_GROUP_CREATION"], "false")
        self.assertNotIn("LDAP_APP_PASSWORD", env)

    def test_search_false_leaves_only_the_search_switch(self) -> None:
        enabled = owui_environment(inputs())
        disabled = owui_environment(inputs(), search=False)
        self.assertEqual(disabled["ENABLE_WEB_SEARCH"], "false")
        self.assertEqual(
            set(enabled) - set(disabled),
            {
                "WEB_SEARCH_ENGINE",
                "SEARXNG_QUERY_URL",
                "WEB_SEARCH_RESULT_COUNT",
                "WEB_LOADER_ENGINE",
                "USER_AGENT",
                "WEB_LOADER_TIMEOUT",
                "BYPASS_WEB_SEARCH_WEB_LOADER",
                "WEB_SEARCH_TRUST_ENV",
                "ENABLE_WEB_LOADER_SSL_VERIFICATION",
                "ENABLE_WEB_SEARCH_CONFIRMATION",
                "WEB_SEARCH_CONFIRMATION_CONTENT",
                "WEB_SEARCH_DOMAIN_FILTER_LIST",
            },
        )

    def test_directory_false_disables_ldap_without_directory_settings(self) -> None:
        enabled = owui_environment(inputs())
        disabled = owui_environment(inputs(), directory=False)
        self.assertEqual(disabled["ENABLE_LDAP"], "false")
        self.assertFalse(
            any(
                name.startswith("LDAP_") or name.startswith("ENABLE_LDAP_")
                for name in disabled
            )
        )
        self.assertEqual(
            set(enabled) - set(disabled),
            {
                name
                for name in enabled
                if name.startswith("LDAP_") or name.startswith("ENABLE_LDAP_")
            },
        )

    def test_a_dn_form_group_is_used_as_given(self) -> None:
        env = owui_environment(inputs(DN_GROUPS))
        self.assertEqual(env["LDAP_SEARCH_FILTERS"], "(memberOf=CN=GIDEON-Users,OU=Security Groups,DC=ad,DC=test)")

    def test_filter_syntax_characters_in_a_dn_are_escaped(self) -> None:
        site = load_site(DN_GROUPS).config
        assert site is not None
        escaped = replace(site.auth.ldap, users_group="CN=GIDEON (Users)\\, all,OU=Groups,DC=ad,DC=test")
        env = owui_environment(inputs(DN_GROUPS, site=replace(site, auth=replace(site.auth, ldap=escaped))))
        self.assertEqual(env["LDAP_SEARCH_FILTERS"], "(memberOf=CN=GIDEON \\28Users\\29\\5c, all,OU=Groups,DC=ad,DC=test)")

    def test_permission_env_covers_every_leaf_with_the_access_suffix_rule(self) -> None:
        """Each permission leaf gets an environment entry; workspace.knowledge stays disabled until Ingestion GA (v0.7.0)."""

        env = owui_environment(inputs())
        tree = permission_tree(inputs())
        leaves = sum(len(section) for section in tree.values())
        names = [name for name in env if name.startswith("USER_PERMISSIONS_")]
        self.assertEqual(len(names), leaves)
        self.assertEqual(env["USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_WORKSPACE_MODELS_ACCESS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_WORKSPACE_MODELS_IMPORT"], "false")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_API_KEYS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_NOTES"], "false")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_CALENDAR"], "false")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_CHANNELS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_FOLDERS"], "true")
        self.assertEqual(env["USER_PERMISSIONS_FEATURES_WEB_SEARCH"], "true")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_CONTROLS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_WEB_UPLOAD"], "false")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_STT"], "false")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_CALL"], "false")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_TTS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_CHAT_MULTIPLE_MODELS"], "false")
        self.assertEqual(env["USER_PERMISSIONS_SHARING_PROMPTS"], "true")
        for name, value in env.items():
            if name.startswith("USER_PERMISSIONS_SHARING_PUBLIC_"):
                self.assertEqual(value, "false", name)

    def test_proxied_site_gets_only_no_proxy_in_the_open_env(self) -> None:
        second = inputs(SECOND)
        env = owui_environment(second)
        self.assertTrue(
            env["NO_PROXY"].endswith(
                ",caddy,postgres,open-webui,gideon-api,qdrant"
            )
        )
        self.assertIn(API_SERVICE_NAME, env["NO_PROXY"])
        self.assertNotIn(ENGINE_SERVICE_NAME, env["NO_PROXY"])
        self.assertNotIn("HTTP_PROXY", env)
        self.assertNotIn("HTTPS_PROXY", env)
        searching_site = replace(
            second.site,
            web=replace(second.site.web, search="on"),
        )
        searching = owui_environment(replace(second, site=searching_site))
        self.assertEqual(searching["NO_PROXY"], env["NO_PROXY"])
        without_store = owui_environment(second, store=False)["NO_PROXY"]
        self.assertNotIn(QDRANT_SERVICE_NAME, without_store.split(","))

    def test_disconnected_frontends_omit_chat_connection_but_bypass_proxy_for_uploads(self) -> None:
        no_gpu = owui_environment(inputs(no_gpu=True))
        disconnected = owui_environment(inputs(), engine=False)
        self.assertNotEqual(no_gpu, owui_environment(inputs(no_gpu=True), engine=False))
        self.assertEqual(no_gpu["ENABLE_WEB_SEARCH"], "true")
        self.assertEqual(no_gpu["USER_AGENT"], WEB_LOADER_USER_AGENT)
        self.assertEqual(no_gpu["WEB_LOADER_TIMEOUT"], str(WEB_LOADER_TIMEOUT_SECONDS))
        self.assertEqual(no_gpu["ENABLE_OPENAI_API"], "false")
        self.assertNotIn("OPENAI_API_BASE_URLS", no_gpu)
        self.assertNotIn("ENABLE_FORWARD_USER_INFO_HEADERS", no_gpu)
        self.assertNotIn("TASK_MODEL_EXTERNAL", no_gpu)
        self.assertNotIn("DEFAULT_MODELS", no_gpu)
        self.assertNotIn("MODEL_ORDER_LIST", no_gpu)
        self.assertNotIn("ENABLE_RETRIEVAL_QUERY_GENERATION", no_gpu)
        self.assertEqual(no_gpu["ENABLE_EVALUATION_ARENA_MODELS"], "false")
        self.assertNotIn("NO_PROXY", no_gpu)
        self.assertEqual(disconnected["ENABLE_OPENAI_API"], "false")
        self.assertNotIn("OPENAI_API_BASE_URLS", disconnected)
        self.assertNotIn("ENABLE_FORWARD_USER_INFO_HEADERS", disconnected)
        self.assertNotIn("DEFAULT_MODELS", disconnected)
        self.assertNotIn("MODEL_ORDER_LIST", disconnected)
        self.assertEqual(disconnected["ENABLE_EVALUATION_ARENA_MODELS"], "false")
        self.assertEqual(disconnected["ENABLE_WEB_SEARCH"], "false")
        self.assertNotIn("USER_AGENT", disconnected)
        self.assertNotIn("WEB_LOADER_TIMEOUT", disconnected)
        self.assertNotIn("SEARXNG_QUERY_URL", disconnected)
        proxied_no_gpu = owui_environment(inputs(SECOND, no_gpu=True))
        self.assertTrue(
            proxied_no_gpu["NO_PROXY"].endswith(f",caddy,postgres,open-webui,{API_SERVICE_NAME},qdrant")
        )
        self.assertIn(API_SERVICE_NAME, proxied_no_gpu["NO_PROXY"].split(","))
        self.assertNotIn(ENGINE_SERVICE_NAME, proxied_no_gpu["NO_PROXY"])


    def test_the_domain_filter_is_a_json_array_of_bare_names(self) -> None:
        base = inputs()
        filtered = replace(
            base,
            site=replace(
                base.site,
                web=replace(base.site.web, domain_filter=["law.cornell.edu", "uscourts.gov"]),
            ),
        )
        env = owui_environment(filtered)
        self.assertEqual(env["WEB_SEARCH_DOMAIN_FILTER_LIST"], '["law.cornell.edu","uscourts.gov"]')
        self.assertEqual(owui_environment(base)["WEB_SEARCH_DOMAIN_FILTER_LIST"], "[]")

class SecretEnv(unittest.TestCase):
    def test_collection_names_match_the_frontends_multitenancy_layout(self) -> None:
        self.assertEqual(
            OWUI_COLLECTION_NAMES,
            tuple(
                f"{OWUI_COLLECTION_PREFIX}_{kind}"
                for kind in ("memories", "knowledge", "files", "web-search", "hash-based")
            ),
        )

    def test_env_file_carries_only_the_values_without_a_file_path(self) -> None:
        values = owui_secret_environment(inputs())
        self.assertEqual(list(values), ["LDAP_APP_PASSWORD", "DATABASE_URL", "WEBUI_ADMIN_PASSWORD", "OPENAI_API_KEYS", "EXTERNAL_DOCUMENT_LOADER_API_KEY", "QDRANT_API_KEY"])
        self.assertEqual(values["LDAP_APP_PASSWORD"], SECRETS["ldap_bind_password"])
        self.assertEqual(values["DATABASE_URL"], "postgresql://openwebui:p%40ss%2Fword@postgres:5432/openwebui")
        self.assertEqual(values["OPENAI_API_KEYS"], SECRETS["gideon_api_key"])
        self.assertEqual(values["EXTERNAL_DOCUMENT_LOADER_API_KEY"], SECRETS[EXTRACTION_SECRET_NAME])
        assert_read_token(self, values["QDRANT_API_KEY"], SECRETS[QDRANT_SECRET_NAME], OWUI_COLLECTION_NAMES)
        self.assertNotIn(SECRETS["engine_api_key"], values.values())
        self.assertNotIn(SECRETS["embed_api_key"], values.values())

    def test_directory_false_omits_the_bind_secret_and_name(self) -> None:
        values = owui_secret_environment(inputs(), directory=False)
        self.assertNotIn("LDAP_APP_PASSWORD", values)
        self.assertEqual(owui_secret_names(inputs(), directory=False), OWUI_SECRET_NAMES[1:])

    def test_store_false_omits_its_key_and_declared_name(self) -> None:
        self.assertNotIn("QDRANT_API_KEY", owui_secret_environment(inputs(), store=False))
        self.assertEqual(
            owui_secret_names(inputs(), store=False),
            tuple(name for name in OWUI_SECRET_NAMES if name != QDRANT_SECRET_NAME),
        )
        proxied_names = owui_secret_names(
            inputs(SECOND, secrets={**SECRETS, "proxy_auth": "user:password"})
        )
        self.assertLess(
            proxied_names.index(QDRANT_SECRET_NAME),
            proxied_names.index("proxy_auth"),
        )

    def test_no_gpu_env_file_carries_the_hook_key_without_the_chat_connection_key(self) -> None:
        values = owui_secret_environment(inputs(no_gpu=True, secrets={
            name: value
            for name, value in SECRETS.items()
            if name not in {"engine_api_key", "embed_api_key", "gideon_api_key"}
        }))
        self.assertNotIn("OPENAI_API_KEYS", values)
        self.assertEqual(values["EXTERNAL_DOCUMENT_LOADER_API_KEY"], SECRETS[EXTRACTION_SECRET_NAME])
        assert_read_token(self, values["QDRANT_API_KEY"], SECRETS[QDRANT_SECRET_NAME], OWUI_COLLECTION_NAMES)
        self.assertEqual(
            owui_secret_names(inputs(no_gpu=True)),
            tuple(name for name in OWUI_SECRET_NAMES if name != "gideon_api_key"),
        )
        self.assertNotIn(SECRETS["engine_api_key"], values.values())
        self.assertNotIn(SECRETS["embed_api_key"], values.values())

    def test_proxy_credentials_ride_in_the_secret_env_only(self) -> None:
        values = owui_secret_environment(inputs(SECOND, secrets={**SECRETS, "proxy_auth": "user:p@ss"}))
        self.assertEqual(values["HTTPS_PROXY"], "http://user:p%40ss@proxy.exd.example.internal:3128")
        self.assertEqual(values["HTTP_PROXY"], values["HTTPS_PROXY"])
        self.assertEqual(owui_secret_environment(inputs(SECOND))["HTTP_PROXY"], "http://proxy.exd.example.internal:3128")

    def test_malformed_proxy_auth_refuses(self) -> None:
        with self.assertRaises(ValueError):
            owui_secret_environment(inputs(SECOND, secrets={**SECRETS, "proxy_auth": "no-separator"}))

    def test_missing_secret_names_it(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            owui_secret_environment(inputs(secrets={"ldap_bind_password": "x"}))
        self.assertIn("postgres_openwebui_password", str(ctx.exception))

    def test_hook_key_is_required_on_every_host_and_with_directory_and_store_off(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            for directory, store in ((True, True), (False, False), (True, False), (False, True)):
                with self.subTest(site=site_path.name, no_gpu=no_gpu, directory=directory, store=store):
                    base = inputs(site_path, no_gpu=no_gpu)
                    names = owui_secret_names(base, directory=directory, store=store)
                    self.assertIn(EXTRACTION_SECRET_NAME, names)
                    values = owui_secret_environment(base, directory=directory, store=store)
                    self.assertEqual(values["EXTERNAL_DOCUMENT_LOADER_API_KEY"], base.secrets[EXTRACTION_SECRET_NAME])
                    missing = dict(base.secrets)
                    del missing[EXTRACTION_SECRET_NAME]
                    with self.assertRaisesRegex(ValueError, EXTRACTION_SECRET_NAME):
                        owui_secret_environment(replace(base, secrets=missing), directory=directory, store=store)

    def test_empty_or_whitespace_hook_key_refuses_with_all_three_recovery_steps(self) -> None:
        for no_gpu in (False, True):
            for value in ("", " \t "):
                with self.subTest(no_gpu=no_gpu, value=value):
                    base = inputs(no_gpu=no_gpu, secrets={**SECRETS, EXTRACTION_SECRET_NAME: value})
                    with self.assertRaises(ValueError) as ctx:
                        owui_secret_environment(base)
                    message = str(ctx.exception)
                    self.assertIn(str(secrets.secret_path(EXTRACTION_SECRET_NAME)), message)
                    self.assertIn("empty or whitespace", message)
                    remove = message.index("Remove the empty file")
                    apply = message.index(report.command("apply"))
                    rotate = message.index(report.command(f"secrets rotate {EXTRACTION_SECRET_NAME}"))
                    self.assertLess(remove, apply)
                    self.assertLess(apply, rotate)

    def test_artifact_is_a_raw_line_file_at_0600_owned_by_the_frontend(self) -> None:
        artifact = OwuiEnvArtifact()
        self.assertTrue(artifact.secret)
        self.assertEqual(artifact.mode, 0o600)
        self.assertEqual(artifact.owners, ("open-webui",))
        env_text = artifact.emit(inputs())
        lines = env_text.splitlines()
        self.assertEqual(lines[0], f"LDAP_APP_PASSWORD={SECRETS['ldap_bind_password']}")
        self.assertIn(f"EXTERNAL_DOCUMENT_LOADER_API_KEY={SECRETS[EXTRACTION_SECRET_NAME]}", lines)
        token = next(
            line.removeprefix("QDRANT_API_KEY=") for line in lines if line.startswith("QDRANT_API_KEY=")
        )
        assert_read_token(self, token, SECRETS[QDRANT_SECRET_NAME], OWUI_COLLECTION_NAMES)
        self.assertNotIn(SECRETS[QDRANT_SECRET_NAME], env_text)
        self.assertNotIn(SECRETS[QDRANT_READ_ONLY_SECRET_NAME], env_text)
        self.assertTrue(all("=" in line and not line.startswith(" ") for line in lines))
        self.assertEqual(
            tuple(name for name in OWUI_SECRET_NAMES),
            (
                "ldap_bind_password",
                "postgres_openwebui_password",
                "gideon_admin_password",
                "gideon_api_key",
                EXTRACTION_SECRET_NAME,
                QDRANT_SECRET_NAME,
            ),
        )
        self.assertEqual(owui_secret_names(inputs()), OWUI_SECRET_NAMES)


class Manifest(unittest.TestCase):
    def test_reply_editing_is_off_in_every_group(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            document = yaml.safe_load(ApplyManifestArtifact().emit(inputs(site_path, no_gpu=no_gpu)))
            self.assertTrue(document["groups"])
            for group in document["groups"]:
                with self.subTest(site=site_path.name, no_gpu=no_gpu, group=group["name"]):
                    self.assertIs(group["permissions"]["chat"]["edit"], False)

    def test_groups_identities_and_models_in_registry_order(self) -> None:
        document = yaml.safe_load(ApplyManifestArtifact().emit(inputs(SECOND)))
        groups = {group["name"]: group for group in document["groups"]}
        self.assertEqual(list(groups), ["GIDEON-Users", "GIDEON-Admins", "EXD-Trial", "EXD-Habeas", SERVICE_GROUP])
        for name in ("GIDEON-Users", "GIDEON-Admins", "EXD-Trial", "EXD-Habeas"):
            self.assertEqual(groups[name]["membership"], "ldap")
            self.assertNotIn("members", groups[name])
            self.assertFalse(groups[name]["permissions"]["features"]["api_keys"])
        for name, group in groups.items():
            with self.subTest(group=name):
                self.assertFalse(group["permissions"]["chat"]["web_upload"])
                self.assertIs(group["permissions"]["chat"]["tts"], False)
                features = group["permissions"]["features"]
                self.assertIs(features["notes"], False)
                self.assertIs(features["calendar"], False)
                self.assertIs(features["channels"], False)
                self.assertIs(features["folders"], True)
        service = groups[SERVICE_GROUP]
        self.assertEqual(service["membership"], "manifest")
        self.assertEqual(service["members"], [EVAL_IDENTITY.username])
        self.assertTrue(service["permissions"]["features"]["api_keys"])
        without_key = {**service["permissions"], "features": {**service["permissions"]["features"], "api_keys": False}}
        self.assertEqual(without_key, groups["GIDEON-Users"]["permissions"])
        self.assertEqual(
            document["identities"],
            [
                {"username": BREAK_GLASS.username, "email": BREAK_GLASS.email, "role": "admin"},
                {"username": EVAL_IDENTITY.username, "email": EVAL_IDENTITY.email, "role": "user", "groups": [SERVICE_GROUP]},
            ],
        )
        self.assertEqual(model_record_ids(), (GENERAL_MODEL_ID, LEGAL_PIPE_ID))
        self.assertEqual(tuple(model["id"] for model in document["models"]), model_record_ids())
        general = document["models"][0]
        self.assertEqual(general, general_preset_record(inputs(SECOND)))
        self.assertEqual(general["id"], GENERAL_MODEL_ID)
        self.assertEqual(general["name"], "General")
        self.assertIsNone(general["base_model_id"])
        self.assertEqual(general["params"], {"function_calling": GENERAL_FUNCTION_CALLING})
        self.assertEqual(
            general["meta"],
            {
                "description": general_texts(inputs(SECOND)).description,
                "capabilities": dict(GENERAL_CAPABILITIES),
                "suggestion_prompts": [],
                "filterIds": [],
                "actionIds": [],
            },
        )
        self.assertEqual(
            general["access_grants"],
            [{
                "id": MODEL_GRANT_ID,
                "resource_type": MODEL_GRANT_RESOURCE_TYPE,
                "resource_id": GENERAL_MODEL_ID,
                "principal_type": "user",
                "principal_id": "*",
                "permission": "read",
                "created_at": MODEL_GRANT_CREATED_AT,
            }],
        )
        self.assertEqual(general["user_id"], SYNC_ROW_USER_ID)
        self.assertEqual(general["updated_at"], SYNC_ROW_UPDATED_AT)
        self.assertEqual(general["created_at"], SYNC_ROW_CREATED_AT)
        self.assertEqual(GENERAL_CAPABILITIES, {
            "builtin_tools": False,
            "file_upload": False,
            "file_context": True,
            "vision": False,
            "memory": False,
            "code_interpreter": False,
            "image_generation": False,
            "web_search": True,
            "terminal": False,
        })

    def test_legal_record_fields_and_group_read_grants(self) -> None:
        for site_path in (EXAMPLE, SECOND, DN_GROUPS):
            with self.subTest(site=site_path):
                rendered_inputs = inputs(site_path)
                document = yaml.safe_load(ApplyManifestArtifact().emit(rendered_inputs))
                legal = next(model for model in document["models"] if model["id"] == LEGAL_PIPE_ID)
                source = yaml.safe_load(rendered_inputs.templates[LEGAL_TEMPLATE])
                starters = yaml.safe_load(rendered_inputs.templates[LEGAL_STARTERS_TEMPLATE])
                description = Template(source["description"]).substitute(
                    office_name=rendered_inputs.site.office.name
                )
                users_group = group_name(rendered_inputs.site.auth.ldap.users_group)
                self.assertEqual(legal, {
                    "id": LEGAL_PIPE_ID,
                    "user_id": SYNC_ROW_USER_ID,
                    "base_model_id": None,
                    "name": LEGAL_PIPE_NAME,
                    "params": {},
                    "meta": {
                        "description": description,
                        "capabilities": {
                            "builtin_tools": False,
                            "file_upload": False,
                            "file_context": False,
                            "vision": False,
                            "memory": False,
                            "code_interpreter": False,
                            "image_generation": False,
                            "web_search": False,
                            "terminal": False,
                        },
                        "suggestion_prompts": starters["suggestion_prompts"],
                        "filterIds": [],
                        "actionIds": [LEGAL_COPY_ID],
                    },
                    "access_grants": [
                        {"principal_type": "group", "group": users_group, "permission": "read"},
                        {"principal_type": "group", "group": SERVICE_GROUP, "permission": "read"},
                    ],
                    "is_active": True,
                    "updated_at": SYNC_ROW_UPDATED_AT,
                    "created_at": SYNC_ROW_CREATED_AT,
                })
                self.assertEqual(source["name"], legal["name"])

    def test_general_records_differ_between_offices_only_by_the_office_name(self) -> None:
        first = yaml.safe_load(ApplyManifestArtifact().emit(inputs(EXAMPLE)))["models"][0]
        second = yaml.safe_load(ApplyManifestArtifact().emit(inputs(SECOND)))["models"][0]
        self.assertEqual(first["meta"]["filterIds"], [])
        self.assertEqual(second["meta"]["filterIds"], [])
        first_name = inputs(EXAMPLE).site.office.name
        second_name = inputs(SECOND).site.office.name
        self.assertNotEqual(first, second)
        self.assertIn(first_name, first["meta"]["description"])
        # The second office's web.search is off; its record still differs only by the name.
        renamed = deepcopy(first)
        renamed["meta"]["description"] = first["meta"]["description"].replace(first_name, second_name)
        self.assertEqual(renamed, second)

    def test_general_instruction_is_a_service_owned_gpu_artifact(self) -> None:
        artifact = ApiInstructionArtifact()
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path):
                rendered_inputs = inputs(site_path)
                text = general_instruction_text(rendered_inputs)
                self.assertEqual(text, general_texts(rendered_inputs).system_prompt + "\n")
                self.assertEqual(text, artifact.emit(rendered_inputs))
                self.assertEqual(
                    render_all(rendered_inputs).by_path[API_INSTRUCTION_PATH].content,
                    text,
                )
                self.assertEqual(text[-1], "\n")
                self.assertNotEqual(text[-2], "\n")
        self.assertEqual(artifact.relative_path, API_INSTRUCTION_PATH)
        self.assertEqual(artifact.owners, (API_SERVICE_NAME,))
        self.assertEqual(artifact.template_paths, (GENERAL_TEMPLATE,))
        self.assertTrue(artifact.applies(inputs()))
        self.assertFalse(artifact.applies(inputs(no_gpu=True)))
        self.assertNotIn(API_INSTRUCTION_PATH, render_all(inputs(no_gpu=True)).by_path)

    def test_general_template_has_exact_keys_and_only_its_release_placeholder(self) -> None:
        source = inputs().templates["open-webui/general.yaml"]
        document = yaml.safe_load(source)
        self.assertEqual(set(document), {"name", "description", "system_prompt"})
        for leaf, value in document.items():
            with self.subTest(leaf=leaf):
                self.assertIsInstance(value, str)
                self.assertNotIn("{{", value)
                self.assertNotIn("}}", value)
                Template(value).substitute(office_name="Fictitious Office")
        self.assertNotIn("$office_name", document["name"])
        self.assertIn("$office_name", document["description"])
        self.assertIn("$office_name", document["system_prompt"])

    def test_general_loader_refuses_invalid_template_shapes(self) -> None:
        base = inputs()
        source = yaml.safe_load(base.templates[GENERAL_TEMPLATE])
        placeholder_rule = "may carry only the $office_name placeholder; write a literal dollar sign as $$"
        cases = {
            "missing key": ({"name": source["name"], "description": source["description"]}, "system_prompt is missing"),
            "extra key": ({**source, "extra": "nope"}, "extra is not one of name, description, system_prompt"),
            "empty text": ({**source, "name": ""}, "name must be a non-empty string"),
            "non-string leaf": ({**source, "description": 1}, "description must be a non-empty string"),
            "stray placeholder": ({**source, "description": "$unknown"}, f"description {placeholder_rule}"),
            "unescaped dollar": ({**source, "system_prompt": "costs $5"}, f"system_prompt {placeholder_rule}"),
        }
        for label, (document, detail) in cases.items():
            with self.subTest(case=label):
                rendered_inputs = replace(
                    base,
                    templates={
                        **base.templates,
                        GENERAL_TEMPLATE: yaml.safe_dump(document, sort_keys=False),
                    },
                )
                with self.assertRaises(ValueError) as ctx:
                    general_texts(rendered_inputs)
                self.assertEqual(str(ctx.exception), f"Render template {GENERAL_TEMPLATE} leaf {detail}.")

    def test_general_loader_refuses_a_missing_template(self) -> None:
        base = inputs()
        templates = dict(base.templates)
        del templates[GENERAL_TEMPLATE]
        with self.assertRaises(ValueError) as ctx:
            general_texts(replace(base, templates=templates))
        self.assertEqual(str(ctx.exception), f"Render template {GENERAL_TEMPLATE} is missing.")

    def test_legal_texts_localize_only_the_office_placeholder(self) -> None:
        localized_template = "name: Fictitious Research of $office_name\ndescription: Fixed fictitious text with $$5.\n"
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path):
                base = inputs(site_path)
                source = yaml.safe_load(base.templates[LEGAL_TEMPLATE])
                texts = legal_texts(base)
                for key, value in source.items():
                    self.assertNotIn("{{", value)
                    self.assertNotIn("}}", value)
                    self.assertEqual(
                        getattr(texts, key),
                        Template(value).substitute(office_name=base.site.office.name),
                    )
                localized = legal_texts(replace(base, templates={**base.templates, LEGAL_TEMPLATE: localized_template}))
                self.assertEqual(localized.name, f"Fictitious Research of {base.site.office.name}")
                self.assertEqual(localized.description, "Fixed fictitious text with $5.")

    def test_legal_loader_refuses_invalid_templates(self) -> None:
        base = inputs()
        templates = dict(base.templates)
        source = yaml.safe_load(templates.pop(LEGAL_TEMPLATE))
        with self.assertRaises(ValueError) as ctx:
            legal_texts(replace(base, templates=templates))
        self.assertEqual(str(ctx.exception), f"Render template {LEGAL_TEMPLATE} is missing.")
        cases = (
            ({**source, "system_prompt": "Fictitious prompt"}, "system_prompt is not one of name, description"),
            ({**source, "name": ""}, "name must be a non-empty string"),
            ({**source, "description": "$unknown"},
             "description may carry only the $office_name placeholder; write a literal dollar sign as $$"),
        )
        for document, detail in cases:
            with self.subTest(detail=detail):
                templates[LEGAL_TEMPLATE] = yaml.safe_dump(document, sort_keys=False)
                with self.assertRaises(ValueError) as ctx:
                    legal_texts(replace(base, templates=templates))
                self.assertEqual(str(ctx.exception), f"Render template {LEGAL_TEMPLATE} leaf {detail}.")

    def test_legal_starters_template(self) -> None:
        document = yaml.safe_load(inputs().templates[LEGAL_STARTERS_TEMPLATE])
        self.assertEqual(set(document), {"suggestion_prompts"})
        prompts = document["suggestion_prompts"]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts, [
            {
                "title": ["Search and seizure", "when the good-faith exception applies"],
                "content": "Under Supreme Court and Sixth Circuit case law, when does the good-faith "
                           "exception admit evidence seized under a warrant that is later held invalid?",
            },
            {
                "title": ["Ineffective assistance", "prejudice from advice about a plea offer"],
                "content": "How do the Supreme Court and the Sixth Circuit decide prejudice when "
                           "counsel's advice about a plea offer was deficient?",
            },
            {
                "title": ["Miranda", "when a suspect is in custody"],
                "content": "Under Supreme Court and Sixth Circuit case law, when is a suspect in "
                           "custody for Miranda purposes?",
            },
        ])
        for prompt in prompts:
            self.assertLess(len(prompt["content"]), 500)
            for value in (*prompt["title"], prompt["content"]):
                self.assertNotIn("{{", value)
                self.assertNotIn("}}", value)
                self.assertNotIn("$office_name", value)

    def test_legal_starters_substitute_office_name_and_escape_dollars(self) -> None:
        base = inputs()
        source = """suggestion_prompts:
  - title: [Fictitious $$1, at $office_name]
    content: What does $$2 buy at $office_name?
"""
        localized = replace(base, templates={**base.templates, LEGAL_STARTERS_TEMPLATE: source})
        starter, = legal_starters(localized)
        self.assertEqual(starter.title, ("Fictitious $1", f"at {base.site.office.name}"))
        self.assertEqual(starter.content, f"What does $2 buy at {base.site.office.name}?")

    def test_legal_starters_refuse_invalid_templates(self) -> None:
        base = inputs()
        templates = dict(base.templates)
        del templates[LEGAL_STARTERS_TEMPLATE]
        prefix = f"Render template {LEGAL_STARTERS_TEMPLATE}"
        with self.assertRaises(ValueError) as ctx:
            legal_starters(replace(base, templates=templates))
        self.assertEqual(str(ctx.exception), f"{prefix} is missing.")

        broken = "suggestion_prompts: ["
        with self.assertRaises(yaml.YAMLError) as parser:
            yaml.safe_load(broken)
        templates[LEGAL_STARTERS_TEMPLATE] = broken
        with self.assertRaises(ValueError) as ctx:
            legal_starters(replace(base, templates=templates))
        self.assertEqual(str(ctx.exception), f"{prefix} is invalid: {parser.exception}")

        card = {"title": ["Fictitious", "card"], "content": "Example question?"}
        placeholder = "may carry only the $office_name placeholder; write a literal dollar sign as $$"
        cases: list[tuple[object, str]] = [
            ([], "must be a mapping"),
            ({}, "leaf suggestion_prompts is missing"),
            ({"suggestion_prompts": [card], "extra": 1}, "leaf extra is not one of suggestion_prompts"),
            ({"suggestion_prompts": card}, "leaf suggestion_prompts must be a non-empty list"),
            ({"suggestion_prompts": []}, "leaf suggestion_prompts must be a non-empty list"),
            ({"suggestion_prompts": [card] * 4}, "leaf suggestion_prompts must have at most 3 entries"),
            ({"suggestion_prompts": ["card"]}, "leaf suggestion_prompts[0] must be a mapping"),
        ]
        entries = (
            ({"content": "Example"}, ".title is missing"),
            ({"title": card["title"]}, ".content is missing"),
            ({**card, "id": 1}, ".id is not one of title, content"),
            ({**card, "title": "ab"}, ".title must be a list of two strings"),
            ({**card, "title": ["one"]}, ".title must be a list of two strings"),
            ({**card, "title": ["one", "two", "three"]}, ".title must be a list of two strings"),
            ({**card, "title": ["", "two"]}, ".title[0] must be a non-empty string"),
            ({**card, "title": ["one", 2]}, ".title[1] must be a non-empty string"),
            ({**card, "content": ""}, ".content must be a non-empty string"),
            ({**card, "content": 1}, ".content must be a non-empty string"),
            ({**card, "title": ["$unknown", "two"]}, f".title[0] {placeholder}"),
            ({**card, "title": ["one", "$"]}, f".title[1] {placeholder}"),
            ({**card, "content": "$unknown"}, f".content {placeholder}"),
        )
        for entry, detail in entries:
            cases.append(({"suggestion_prompts": [entry]}, f"leaf suggestion_prompts[0]{detail}"))
        for document, detail in cases:
            with self.subTest(document=document):
                templates[LEGAL_STARTERS_TEMPLATE] = yaml.safe_dump(document)
                with self.assertRaises(ValueError) as ctx:
                    legal_starters(replace(base, templates=templates))
                self.assertEqual(str(ctx.exception), f"{prefix} {detail}.")

    def test_general_suggestion_prompts_stay_empty_when_legal_has_three_starters(self) -> None:
        for site_path in (EXAMPLE, SECOND, DN_GROUPS):
            with self.subTest(site=site_path):
                document = yaml.safe_load(ApplyManifestArtifact().emit(inputs(site_path)))
                prompts = {model["id"]: model["meta"]["suggestion_prompts"] for model in document["models"]}
                self.assertEqual(prompts[GENERAL_MODEL_ID], [])
                self.assertEqual(len(prompts[LEGAL_PIPE_ID]), 3)

    def test_gpu_manifest_carries_both_legal_functions_in_the_sync_form(self) -> None:
        self.assertEqual(LEGAL_PIPE_ID, LEGAL_BRANCH)
        self.assertEqual(LEGAL_PIPE_NAME, "Legal")
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site_path=site_path):
                rendered_inputs = inputs(site_path)
                document = yaml.safe_load(ApplyManifestArtifact().emit(rendered_inputs))
                self.assertEqual(document["functions"], [{
                    "id": LEGAL_PIPE_ID,
                    "user_id": SYNC_ROW_USER_ID,
                    "name": LEGAL_PIPE_NAME,
                    "type": "pipe",
                    "content": rendered_inputs.templates[LEGAL_PIPE_TEMPLATE],
                    "meta": {"description": LEGAL_PIPE_DESCRIPTION},
                    "valves": {},
                    "is_active": True,
                    "is_global": False,
                    "updated_at": SYNC_ROW_UPDATED_AT,
                    "created_at": SYNC_ROW_CREATED_AT,
                }, {
                    "id": LEGAL_COPY_ID,
                    "user_id": SYNC_ROW_USER_ID,
                    "name": LEGAL_COPY_NAME,
                    "type": "action",
                    "content": rendered_inputs.templates[LEGAL_COPY_TEMPLATE],
                    "meta": {"description": LEGAL_COPY_DESCRIPTION, "manifest": {}},
                    "valves": {},
                    "is_active": True,
                    "is_global": False,
                    "updated_at": SYNC_ROW_UPDATED_AT,
                    "created_at": SYNC_ROW_CREATED_AT,
                }])
        self.assertEqual(
            ApplyManifestArtifact().template_paths,
            (
                PERMISSIONS_TEMPLATE,
                GENERAL_TEMPLATE,
                LEGAL_TEMPLATE,
                LEGAL_STARTERS_TEMPLATE,
                LEGAL_PIPE_TEMPLATE,
                LEGAL_COPY_TEMPLATE,
            ),
        )

    def test_no_gpu_manifest_has_no_functions_or_model_records(self) -> None:
        document = yaml.safe_load(ApplyManifestArtifact().emit(inputs(no_gpu=True)))
        self.assertEqual(document["functions"], [])
        self.assertEqual(document["models"], [])

    def test_manifest_refuses_a_broken_function_with_its_template_and_line(self) -> None:
        rendered_inputs = inputs()
        for path in (LEGAL_PIPE_TEMPLATE, LEGAL_COPY_TEMPLATE):
            with self.subTest(path=path):
                broken = replace(rendered_inputs, templates={
                    **rendered_inputs.templates, path: "# Fictitious header\nclass Fictitious(\n",
                })
                with self.assertRaises(ValueError) as ctx:
                    ApplyManifestArtifact().emit(broken)
                self.assertIn(path, str(ctx.exception))
                self.assertIn("syntax error on line 2", str(ctx.exception))

    def test_dn_form_groups_are_named_by_their_cn(self) -> None:
        document = yaml.safe_load(ApplyManifestArtifact().emit(inputs(DN_GROUPS)))
        self.assertEqual([group["name"] for group in document["groups"]], ["GIDEON-Users", "GIDEON-Admins", "GIDEON-ReadOnly", SERVICE_GROUP])

    def test_manifest_has_no_owner_and_no_secret(self) -> None:
        artifact = ApplyManifestArtifact()
        self.assertEqual(artifact.owners, ())
        self.assertFalse(artifact.secret)
        self.assertNotIn(SECRETS["ldap_bind_password"], artifact.emit(inputs()))


class Units(unittest.TestCase):
    def test_service_runs_reconcile_now_from_the_checkout_after_docker(self) -> None:
        text = ReconcileServiceArtifact().emit(inputs(checkout="/srv/gideon"))
        self.assertIn("WorkingDirectory=/srv/gideon", text)
        self.assertIn("ExecStart=/usr/bin/python3 -m gideon users reconcile --now", text)
        self.assertIn("Requires=docker.service", text)
        self.assertIn("After=docker.service network-online.target", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("TimeoutStartSec=900", text)

    def test_timer_is_nightly_and_persistent(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                site_inputs = inputs(site_path)
                text = ReconcileTimerArtifact().emit(site_inputs)
                self.assertIn(
                    f"OnCalendar={RECONCILE_CALENDAR} {site_inputs.site.office.timezone}",
                    text,
                )
                self.assertIn("Persistent=true", text)
                self.assertIn("WantedBy=timers.target", text)

    def test_empty_checkout_refuses(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            ReconcileServiceArtifact().emit(inputs(checkout=""))
        self.assertIn("checkout", str(ctx.exception))

    def test_backup_service_and_timer_are_daily_and_bounded_for_both_sites(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                service = BackupServiceArtifact().emit(inputs(site_path))
                timer = BackupTimerArtifact().emit(inputs(site_path))
                self.assertIn("Type=oneshot", service)
                self.assertIn("ExecStart=/usr/bin/python3 -m gideon backup run", service)
                self.assertIn("ExecStart=/usr/bin/python3 -m gideon backup push", service)
                self.assertIn("Requires=docker.service", service)
                self.assertIn("WorkingDirectory=/opt/gideon", service)
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertRegex(service, r"TimeoutStartSec=[1-9][0-9]*")
                self.assertIn(
                    f"OnCalendar={BACKUP_CALENDAR} {inputs(site_path).site.office.timezone}",
                    timer,
                )
                self.assertIn("Persistent=true", timer)

    def test_drill_calendar_has_the_six_release_values(self) -> None:
        self.assertEqual(
            DRILL_CALENDAR,
            {
                "1w": "Sat *-*-* 04:00:00",
                "2w": "Sat *-*-1..7,15..21 04:00:00",
                "1m": "Sat *-*-1..7 04:00:00",
                "3m": "Sat *-01,04,07,10-1..7 04:00:00",
                "6m": "Sat *-01,07-1..7 04:00:00",
                "1y": "Sat *-01-1..7 04:00:00",
            },
        )

    def test_drill_service_and_timer_use_each_site_interval(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                service = DrillServiceArtifact().emit(inputs(site_path))
                timer = DrillTimerArtifact().emit(inputs(site_path))
                self.assertIn("ExecStart=/usr/bin/python3 -m gideon backup drill", service)
                self.assertIn("Requires=docker.service", service)
                self.assertIn("After=gideon-backup.service", service)
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertRegex(service, r"TimeoutStartSec=[1-9][0-9]*")
                self.assertIn(
                    "OnCalendar="
                    f"{DRILL_CALENDAR[inputs(site_path).site.backup.drill_interval]} "
                    f"{inputs(site_path).site.office.timezone}",
                    timer,
                )
                self.assertIn("Persistent=true", timer)

    def test_verify_all_is_quarterly_and_runs_the_full_push_verification(self) -> None:
        self.assertEqual(VERIFY_ALL_CALENDAR, "Sat *-01,04,07,10-8..14 04:00:00")
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                site_inputs = inputs(site_path)
                service = VerifyServiceArtifact().emit(site_inputs)
                timer = VerifyTimerArtifact().emit(site_inputs)
                self.assertIn(
                    "ExecStart=/usr/bin/python3 -m gideon backup push --verify-all",
                    service,
                )
                self.assertIn("WorkingDirectory=/opt/gideon", service)
                self.assertIn("After=gideon-backup.service", service)
                self.assertIn("StandardOutput=journal", service)
                self.assertIn("StandardError=journal", service)
                self.assertIn(
                    f"OnCalendar={VERIFY_ALL_CALENDAR} {site_inputs.site.office.timezone}",
                    timer,
                )
                self.assertIn("Persistent=true", timer)

    def test_every_rendered_timer_carries_the_site_timezone(self) -> None:
        timer_artifacts = [
            artifact for artifact in ARTIFACTS if artifact.relative_path.endswith(".timer")
        ]
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                site_inputs = inputs(site_path)
                for artifact in timer_artifacts:
                    with self.subTest(timer=artifact.relative_path):
                        text = artifact.emit(site_inputs)
                        calendar_lines = [
                            line
                            for line in text.splitlines()
                            if line.startswith("OnCalendar=")
                        ]
                        self.assertEqual(len(calendar_lines), 1)
                        self.assertTrue(
                            calendar_lines[0].endswith(
                                " " + site_inputs.site.office.timezone
                            )
                        )


class ComposeShape(unittest.TestCase):
    def test_service_order_matches_the_fixture(self) -> None:
        fixture = yaml.safe_load(
            (ROOT / "tests/fixtures/render/example/compose.yaml").read_text()
        )
        self.assertEqual(
            service_names(inputs()),
            tuple(fixture["services"]),
        )

    def test_compose_document_wires_the_frontend_to_its_dependencies(self) -> None:
        rendered_inputs = inputs()
        rendered = render_all(rendered_inputs)
        compose = yaml.safe_load(rendered.by_path["compose.yaml"].content)
        frontend = compose["services"]["open-webui"]
        environment = frontend["environment"]
        self.assertEqual(environment["CORS_ALLOW_ORIGIN"], webui_origin(environment["WEBUI_URL"]))
        self.assertEqual(environment["CORS_ALLOW_ORIGIN"], f"https://{rendered_inputs.site.hostname}")
        self.assertEqual(
            json.loads(environment["DEFAULT_INTERFACE_SETTINGS"]),
            {"richTextInput": False, "insertSuggestionPrompt": True},
        )
        self.assertEqual(frontend["depends_on"], {"postgres": {"condition": "service_healthy"}})
        self.assertEqual(frontend["env_file"], [{"path": "/etc/gideon/rendered/open-webui/env", "format": "raw"}])
        self.assertIn(f"{OWUI_DATA_DIR}:/app/backend/data", frontend["volumes"])
        self.assertEqual(
            frontend["secrets"],
            ["webui_secret_key"],
        )
        self.assertEqual(frontend["healthcheck"]["test"][0], "CMD-SHELL")
        self.assertNotIn("ports", frontend)
        postgres = compose["services"]["postgres"]
        self.assertEqual(postgres["environment"]["POSTGRES_PASSWORD_FILE"], "/run/secrets/postgres_superuser_password")
        self.assertIn("/data/fast/postgres:/var/lib/postgresql", postgres["volumes"])
        self.assertEqual(
            postgres["command"],
            [
                "postgres",
                *(
                    arg
                    for name, value in POSTGRES_LOG_SETTINGS.items()
                    for arg in ("-c", f"{name}={value}")
                ),
                "-c",
                "archive_mode=on",
                "-c",
                "archive_command=pgbackrest --stanza=gideon archive-push %p",
                "-c",
                "archive_timeout=300",
                *(
                    arg
                    for name, value in POSTGRES_SERVER_SETTINGS.items()
                    for arg in ("-c", f"{name}={value}")
                ),
            ],
        )
        self.assertIn(
            "/data/backup-staging/pgbackrest-cipher:/data/backup-staging/pgbackrest-cipher",
            postgres["volumes"],
        )
        self.assertIn(
            "/etc/gideon/rendered/postgres/pgbackrest.conf:/etc/pgbackrest.conf:ro",
            postgres["volumes"],
        )
        self.assertEqual(postgres["healthcheck"]["test"][:2], ["CMD", "pg_isready"])
        self.assertNotIn("ports", postgres)
        self.assertEqual(
            set(compose["secrets"]),
            {
                "tls_key",
                "postgres_superuser_password",
                "webui_secret_key",
                "grafana_admin_password",
                "ldap_bind_password",
                "postgres_gideon_ro_metrics_password",
                "postgres_gideon_ro_grafana_password",
                "postgres_gideon_audit_password",
                "postgres_gideon_worker_password",
                "postgres_gideon_ro_owui_password",
                TURN_READER_SECRET_NAME,
                EXTRACTION_SECRET_NAME,
                UPLOAD_SECRET_NAME,
                "engine_api_key",
                "embed_api_key",
                "rerank_2_api_key",
                "gideon_api_key",
                "qdrant_api_key",
                "qdrant_read_only_api_key",
                "opensearch_password",
                OPENSEARCH_METRICS_SECRET_NAME,
                OPENSEARCH_TURN_SECRET_NAME,
                "opensearch_transport_key",
                "opensearch_transport_cert",
            },
        )
        for secret in SECRETS.values():
            self.assertNotIn(secret, rendered.by_path["compose.yaml"].content)

    def test_site_with_uppercase_hostname_preserves_the_url_and_normalizes_its_origin(self) -> None:
        rendered_inputs = inputs()
        hostname = "GIDEON.EXAMPLE.INVALID"
        site = replace(rendered_inputs.site, hostname=hostname)
        rendered = render_all(replace(rendered_inputs, site=site))
        compose = yaml.safe_load(rendered.by_path["compose.yaml"].content)
        environment = compose["services"]["open-webui"]["environment"]
        self.assertEqual(environment["WEBUI_URL"], f"https://{hostname}")
        self.assertEqual(environment["CORS_ALLOW_ORIGIN"], f"https://{hostname.lower()}")

    def test_site_with_https_address_lists_both_origins_in_order(self) -> None:
        base = inputs(SECOND)
        self.assertTrue(base.site.https_address)
        hostname = base.site.hostname.upper()
        site = replace(base.site, hostname=hostname)
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                rendered = render_all(replace(base, site=site, no_gpu=no_gpu))
                compose = yaml.safe_load(rendered.by_path["compose.yaml"].content)
                environment = compose["services"][OpenWebuiService.name]["environment"]
                self.assertEqual(environment["WEBUI_URL"], f"https://{hostname}")
                self.assertEqual(
                    environment["CORS_ALLOW_ORIGIN"].split(";"),
                    [f"https://{hostname.lower()}", f"https://{site.https_address}"],
                )

    def test_loopback_projects_keep_their_single_origin_with_https_address(self) -> None:
        base = inputs(SECOND)
        self.assertTrue(base.site.https_address)
        for builder, rendered_inputs, url in (
            (drill_compose_document, replace(base, no_gpu=True), f"http://127.0.0.1:{DRILL_PORT}"),
            (ci_compose_document, base, CI_BASE_URL),
        ):
            with self.subTest(url=url):
                document = builder(rendered_inputs)
                unset_inputs = replace(
                    rendered_inputs, site=replace(rendered_inputs.site, https_address="")
                )
                self.assertEqual(document, builder(unset_inputs))
                services = cast(Mapping[str, object], document["services"])
                frontend = cast(Mapping[str, object], services[OpenWebuiService.name])
                environment = cast(Mapping[str, str], frontend["environment"])
                self.assertEqual(environment["WEBUI_URL"], url)
                self.assertEqual(environment["CORS_ALLOW_ORIGIN"], webui_origin(url))

    def test_every_rendered_service_carries_the_site_timezone(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                site_inputs = inputs(site_path)
                rendered = render_all(site_inputs)
                compose = yaml.safe_load(rendered.by_path["compose.yaml"].content)
                for name, service in compose["services"].items():
                    with self.subTest(service=name):
                        self.assertEqual(
                            service["environment"]["TZ"],
                            site_inputs.site.office.timezone,
                        )

    def test_drill_blocks_differ_from_definitions_only_at_drill_keys(self) -> None:
        rendered_inputs = inputs(SECOND, no_gpu=True)
        target = parse_registry(rendered_inputs.site.registry)
        assert target is not None
        document = drill_compose_document(rendered_inputs)
        services = cast(Mapping[str, object], document["services"])
        cases = (
            (PostgresService(), {"volumes", "command", "networks"}),
            (OpenWebuiService(), {"environment", "volumes", "ports"}),
        )
        for definition, differences in cases:
            with self.subTest(service=definition.name):
                drill = cast(Mapping[str, object], services[definition.name])
                production = definition.block(rendered_inputs, target)
                excluded = differences | {"mem_limit", "memswap_limit"}
                self.assertEqual(
                    {key: value for key, value in drill.items() if key not in excluded},
                    {key: value for key, value in production.items() if key not in excluded},
                )
                row = rendered_inputs.profile.memory_row(definition.name)
                assert row is not None
                self.assertEqual(drill["mem_limit"], row.gb * GIGABYTE)
                self.assertEqual(list(drill)[-1], "mem_limit")

        postgres = cast(Mapping[str, object], services[PostgresService.name])
        self.assertEqual(
            postgres["volumes"],
            [
                f"{DRILL_ROOT}/postgres:/var/lib/postgresql",
                f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro",
                f"/etc/gideon/rendered/postgres/pgbackrest.conf:{PG_BACKREST_CONF_PATH}:ro",
            ],
        )
        self.assertEqual(postgres["networks"], [NETWORK_NAME])
        self.assertEqual(postgres["shm_size"], POSTGRES_SHM_SIZE_BYTES)

        frontend = cast(Mapping[str, object], services[OpenWebuiService.name])
        environment = cast(Mapping[str, str], frontend["environment"])
        self.assertEqual(
            environment,
            owui_environment(
                rendered_inputs, engine=False, store=False, webui_url=f"http://127.0.0.1:{DRILL_PORT}"
            ),
        )
        self.assertEqual(
            json.loads(environment["DEFAULT_INTERFACE_SETTINGS"]),
            {"richTextInput": False, "insertSuggestionPrompt": True},
        )
        self.assertEqual(frontend["ports"], [f"127.0.0.1:{DRILL_PORT}:8080"])
        self.assertEqual(
            frontend["volumes"],
            [
                f"{DRILL_ROOT}/openwebui:/app/backend/data",
                "/etc/gideon/ca.pem:/etc/gideon/ca.pem:ro",
            ],
        )
        self.assertEqual(
            document["secrets"],
            {
                "postgres_superuser_password": {
                    "file": "/etc/gideon/secrets/postgres_superuser_password"
                },
                "webui_secret_key": {"file": "/etc/gideon/secrets/webui_secret_key"},
            },
        )

    def test_drill_secrets_follow_the_definitions_mounted_lists(self) -> None:
        rendered_inputs = inputs(SECOND, no_gpu=True)
        target = parse_registry(rendered_inputs.site.registry)
        assert target is not None
        frontend = dict(OpenWebuiService().block(rendered_inputs, target))
        mounted = cast(list[str], frontend["secrets"])
        extra_secret = "fictitious_drill_secret"
        frontend["secrets"] = [*mounted, extra_secret]
        with mock.patch.object(OpenWebuiService, "block", return_value=frontend):
            document = drill_compose_document(rendered_inputs)

        secrets = cast(Mapping[str, object], document["secrets"])
        self.assertEqual(
            list(secrets),
            ["postgres_superuser_password", "webui_secret_key", extra_secret],
        )
        self.assertEqual(secrets[extra_secret], {"file": f"/etc/gideon/secrets/{extra_secret}"})
        services = cast(Mapping[str, object], document["services"])
        drill_frontend = cast(Mapping[str, object], services[OpenWebuiService.name])
        self.assertEqual(drill_frontend["secrets"], [*mounted, extra_secret])

    def test_drill_document_is_isolated_and_does_not_archive(self) -> None:
        rendered_inputs = inputs(SECOND, no_gpu=True)
        document = drill_compose_document(rendered_inputs)
        self.assertEqual(document["name"], DRILL_PROJECT)
        services = cast(Mapping[str, object], document["services"])
        postgres = cast(Mapping[str, object], services["postgres"])
        frontend = cast(Mapping[str, object], services["open-webui"])
        postgres_volumes = cast(list[str], postgres["volumes"])
        frontend_volumes = cast(list[str], frontend["volumes"])
        frontend_environment = cast(Mapping[str, str], frontend["environment"])
        rendered = render_all(rendered_inputs)
        production = yaml.safe_load(rendered.by_path["compose.yaml"].content)
        production_command: list[str] = production["services"]["postgres"]["command"]
        drill_command = cast(list[str], postgres["command"])
        expected_settings = {**POSTGRES_LOG_SETTINGS, **POSTGRES_SERVER_SETTINGS}
        self.assertEqual(drill_command[0], "postgres")
        self.assertEqual(drill_command[1::2], ["-c"] * len(expected_settings))
        self.assertEqual(
            drill_command[2::2],
            [f"{name}={value}" for name, value in expected_settings.items()],
        )
        production_settings = dict(arg.split("=", 1) for arg in production_command[2::2])
        drill_settings = dict(arg.split("=", 1) for arg in drill_command[2::2])
        self.assertEqual(drill_settings["max_connections"], production_settings["max_connections"])
        self.assertIn(f"{DRILL_ROOT}/postgres:/var/lib/postgresql", postgres_volumes)
        self.assertIn("/data/backup-staging/pgbackrest-cipher:/data/backup-staging/pgbackrest-cipher:ro", postgres_volumes)
        self.assertIn("/etc/gideon/rendered/postgres/pgbackrest.conf:/etc/pgbackrest.conf:ro", postgres_volumes)
        self.assertEqual(frontend["ports"], [f"127.0.0.1:{DRILL_PORT}:8080"])
        self.assertIn(f"{DRILL_ROOT}/openwebui:/app/backend/data", frontend_volumes)
        self.assertIn("/etc/gideon/ca.pem:/etc/gideon/ca.pem:ro", frontend_volumes)
        drill_url = f"http://127.0.0.1:{DRILL_PORT}"
        self.assertEqual(frontend_environment["WEBUI_URL"], drill_url)
        origin = frontend_environment["CORS_ALLOW_ORIGIN"]
        self.assertEqual(origin, webui_origin(frontend_environment["WEBUI_URL"]))
        self.assertEqual(origin, drill_url)
        self.assertNotEqual(origin, owui_environment(rendered_inputs)["CORS_ALLOW_ORIGIN"])
        self.assertEqual(frontend_environment["ENABLE_OPENAI_API"], "false")
        self.assertNotIn("DEFAULT_MODELS", frontend_environment)
        self.assertNotIn("MODEL_ORDER_LIST", frontend_environment)
        self.assertEqual(frontend_environment["ENABLE_EVALUATION_ARENA_MODELS"], "false")
        self.assertNotIn("OPENAI_API_BASE_URLS", frontend_environment)
        for name in (
            "VECTOR_DB",
            "QDRANT_URI",
            "QDRANT_COLLECTION_PREFIX",
            "ENABLE_QDRANT_MULTITENANCY_MODE",
            "QDRANT_PREFER_GRPC",
        ):
            self.assertNotIn(name, frontend_environment)
        self.assertNotIn("TASK_MODEL_EXTERNAL", frontend_environment)
        self.assertEqual(frontend["depends_on"], {"postgres": {"condition": "service_healthy"}})
        self.assertNotIn("caddy", services)
        secrets = cast(Mapping[str, object], document["secrets"])
        self.assertEqual(set(secrets), {"postgres_superuser_password", "webui_secret_key"})

    def test_drill_services_use_their_production_memory_rows(self) -> None:
        rendered_inputs = inputs(SECOND)
        services = cast(
            Mapping[str, object], drill_compose_document(rendered_inputs)["services"]
        )
        for name in ("postgres", "open-webui"):
            with self.subTest(service=name):
                row = rendered_inputs.profile.memory_row(name)
                self.assertIsNotNone(row)
                assert row is not None
                block = cast(Mapping[str, object], services[name])
                self.assertEqual(block["mem_limit"], row.gb * GIGABYTE)
                self.assertEqual(list(block)[-1], "mem_limit")

    def test_drill_missing_postgres_memory_row_refuses_with_its_fix(self) -> None:
        rendered_inputs = inputs(SECOND)
        profile = replace(
            rendered_inputs.profile,
            memory=tuple(
                row
                for row in rendered_inputs.profile.memory
                if row.service != "postgres"
            ),
        )
        with self.assertRaises(ValueError) as caught:
            drill_compose_document(replace(rendered_inputs, profile=profile))
        message = str(caught.exception)
        self.assertIn("Cannot render Compose:", message)
        self.assertIn("service 'postgres'", message)
        self.assertIn("memory.postgres.gb", message)
        self.assertTrue(message.endswith("then re-run render."))


class CommandSecrets(unittest.TestCase):
    """The command layer's secret loading (render and apply share it)."""

    def files(self) -> dict[str, str]:
        files = {
            str(ROOT / "host.lock"): (ROOT / "host.lock").read_text(),
            str(ROOT / "images.lock"): (ROOT / "images.lock").read_text(),
            str(ROOT / "models.lock"): (ROOT / "models.lock").read_text(),
            str(ROOT / "config/egress.yaml"): (ROOT / "config/egress.yaml").read_text(),
            str(ROOT / "courts.yaml"): (ROOT / "courts.yaml").read_text(),
            "/etc/gideon/site.yaml": EXAMPLE.read_text(),
            **declared_source_files(),
            **artifact_source_files(),
        }
        for name in TEMPLATE_PATHS:
            files[str(ROOT / "compose" / name)] = (ROOT / "compose" / name).read_text()
        for name, value in SECRETS.items():
            files[f"/etc/gideon/secrets/{name}"] = value + "\n"
        return files

    def render(self, files: dict[str, str]) -> tuple[int, str, str]:
        import argparse
        import contextlib
        import io as io_module
        import os
        import subprocess
        from collections.abc import Mapping

        from gideon.host.render.command import run_render
        from gideon.host.sysio import Command, PathLike

        class DirHost:
            def __init__(self) -> None:
                self.files = dict(files)
                self.dirs: set[str] = set()

            def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
                if tuple(argv) == ("nvidia-smi", "-L"):
                    return subprocess.CompletedProcess(list(argv), 0, "GPU 0: X (UUID: GPU-a)\nGPU 1: X (UUID: GPU-b)\n", "")
                if tuple(argv) == ("getent", "group", "gideon"):
                    return subprocess.CompletedProcess(list(argv), 0, "gideon:x:4242:\n", "")
                return subprocess.CompletedProcess(list(argv), 127, "", "")

            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                key = os.fspath(path)
                if key not in self.files:
                    raise FileNotFoundError(key)
                return self.files[key]

            def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
                self.files[os.fspath(path)] = text

            def exists(self, path: PathLike) -> bool:
                key = os.fspath(path)
                return key in self.files or key in self.dirs

            def listdir(self, path: PathLike) -> list[str]:
                prefix = os.fspath(path).rstrip("/") + "/"
                return sorted({key[len(prefix):].split("/")[0] for key in self.files if key.startswith(prefix)})

            def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
                self.files.pop(os.fspath(path), None)

            def stat(self, path: PathLike) -> os.stat_result:
                import stat as stat_module

                key = os.fspath(path)
                mode = stat_module.S_IFREG | 0o644 if key in self.files else stat_module.S_IFDIR | 0o755
                return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))

            def chmod(self, path: PathLike, mode: int) -> None:
                return None

            def chown(self, path: PathLike, uid: int, gid: int) -> None:
                return None

            def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
                self.dirs.add(os.fspath(path))

            def geteuid(self) -> int:
                return 0

        out, err = io_module.StringIO(), io_module.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_render(argparse.Namespace(diff=False), host=DirHost(), root=ROOT)
        return code, out.getvalue(), err.getvalue()

    def test_missing_generated_secret_names_apply(self) -> None:
        files = self.files()
        del files["/etc/gideon/secrets/gideon_admin_password"]
        code, _, err = self.render(files)
        self.assertEqual(code, 1)
        self.assertIn("gideon_admin_password", err)
        self.assertIn("gideon apply", err)

    def test_missing_supplied_secret_names_its_path(self) -> None:
        files = self.files()
        del files["/etc/gideon/secrets/ldap_bind_password"]
        code, _, err = self.render(files)
        self.assertEqual(code, 1)
        self.assertIn("Place the secret in /etc/gideon/secrets/ldap_bind_password", err)
        self.assertNotIn("gideon apply", err)

    def test_line_break_in_a_secret_refuses_naming_the_file(self) -> None:
        files = self.files()
        files["/etc/gideon/secrets/ldap_bind_password"] = "two\nlines\n"
        code, _, err = self.render(files)
        self.assertEqual(code, 1)
        self.assertIn("CR, LF, or NUL: /etc/gideon/secrets/ldap_bind_password", err)

    def test_invalid_token_claim_refuses_render_with_a_fix(self) -> None:
        with mock.patch("gideon.host.render.owui.OWUI_COLLECTION_NAMES", ()):
            code, out, err = self.render(self.files())
        self.assertEqual(code, 1)
        self.assertIn("render failed: ValueError: The Qdrant read token requires collection names.", err)
        self.assertIn("Fix: Correct the render inputs, then re-run render.", err)
        self.assertNotIn(SECRETS[QDRANT_SECRET_NAME], out + err)

    def test_secrets_never_reach_stdout_and_the_env_file_is_written(self) -> None:
        files = self.files()
        files["/etc/gideon/secrets/proxy_auth"] = "u:p\n"
        code, out, err = self.render(files)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("open-webui/env: new", out)
        for value in SECRETS.values():
            self.assertNotIn(value, out)
        self.assertNotIn(owui_secret_environment(inputs())["QDRANT_API_KEY"], out + err)
