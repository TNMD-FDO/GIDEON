"""Pure Open WebUI environment, frontend posture, and apply-manifest artifacts.

The frontend's one Chat Completions connection is General's service: the base
URL and key belong to ``gideon-api``, and forwarded user-info headers carry the
seat's identity to it, so frontend requests reach the service rather than the
engine.
"""

import ipaddress
import json
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from string import Template
from typing import Any, Final
from urllib.parse import quote, urlsplit

import yaml  # type: ignore[import-untyped]

from gideon.host import owuifeedbackshapes, querytemplate, report
from gideon.host.images import NO_PROXY_LOCAL
from gideon.host.ldap import bind_identity, filter_value
from gideon.host.render import Artifact, RenderInputs, template_text
from gideon.host.render.api import (
    API_INSTRUCTION_PATH,
    API_SECRET_NAME,
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    EXTRACTION_SIZE_LIMIT_MB,
    api_base_url,
    api_enabled,
    extraction_base_url,
)
from gideon.host.render.proxy import PROXY_AUTH_NAME, proxy_environment_values
from gideon.host.render.qdrant import (
    QDRANT_SECRET_NAME,
    QDRANT_SERVICE_NAME,
    qdrant_read_token,
    qdrant_rest_url,
)
from gideon.host.render.searxng import search_enabled, searxng_query_url
from gideon.host.render.yamlout import dump
from gideon.host.secrets import secret_path
from gideon.host.site import group_name

PERMISSIONS_TEMPLATE: Final = "open-webui/permissions.yaml"
# General's three texts (name, description, system prompt) are release text in
# one template beside the permission set; the office supplies its name and
# nothing else.
GENERAL_TEMPLATE: Final = "open-webui/general.yaml"
LEGAL_TEMPLATE: Final = "open-webui/legal.yaml"
LEGAL_STARTERS_TEMPLATE: Final = "open-webui/legal-starters.yaml"
# exempt: the pinned frontend shows three cards and hides the scrollbar
# needed to reach a fourth. Recheck the layout at each frontend pin bump.
MAX_LEGAL_STARTERS: Final = 3
LEGAL_PIPE_TEMPLATE: Final = "open-webui/functions/legal_pipe.py"
# Stored Legal chats and the turn's guardrail record use this id.
LEGAL_PIPE_ID: Final = "gideon-legal"
LEGAL_PIPE_NAME: Final = "Legal"
LEGAL_PIPE_DESCRIPTION: Final = "Streams GIDEON research answers, progress, and source passages into the Legal chat."
LEGAL_COPY_TEMPLATE: Final = "open-webui/functions/legal_copy.py"
LEGAL_COPY_ID: Final = "gideon-legal-copy"
LEGAL_COPY_NAME: Final = "Copy as text"
LEGAL_COPY_DESCRIPTION: Final = "Copies a Legal answer to the clipboard as clean text."
# Effectively permanent: chat rows, URLs, the service's listing, and the
# default-model value name the frontend's row on this id.
GENERAL_MODEL_ID: Final = "gideon-general"
# General carries no Filter since the cutover: the citation stamp is the
# service's.  The key is kept and rendered empty rather than dropped, so the
# push overwrites a live attachment whether the sync route merges `meta` or
# replaces it, and the read-back's stale-key check still has
# a key to compare.
GENERAL_FILTER_IDS: Final[tuple[str, ...]] = ()
# An explicit empty list clears a live Action attachment even if sync merges meta.
GENERAL_ACTION_IDS: Final[tuple[str, ...]] = ()
# This exact path admits the banner list's read and set alone. Its parent
# prefix would admit config import and export.
BANNERS_ROUTE: Final[str] = "/api/v1/configs/banners"
ALLOWED_ENDPOINTS: Final[tuple[str, ...]] = (
    # Prefixes, not just the sync paths: the admin key lists Functions and
    # models before each desired-state sync so removals are reported by id;
    # role gating still refuses the eval identity every admin-only listing.
    # The feedback list and banner routes are exact paths.
    "/api/v1/functions",
    "/api/v1/models",
    "/api/v1/groups",
    "/api/v1/users",
    "/api/v1/knowledge",
    "/api/v1/auths/add",
    "/api/chat/completions",
    "/api/models",
    # The feedback adapter reads only the admin list route, which answers each
    # rating without its chat snapshot. The frontend admits a key's request when
    # the path equals an entry or begins with it and a slash; the admin role gets
    # no bypass. This exact entry admits the one GET and leaves the export twin,
    # deletes, and arena configuration under the evaluations router out.
    owuifeedbackshapes.FEEDBACK_LIST_ROUTE,
    BANNERS_ROUTE,
)
SERVICE_GROUP: Final = "gideon-service"
OWUI_COLLECTION_PREFIX: Final[str] = "owui"
OWUI_COLLECTION_NAMES: Final[tuple[str, ...]] = tuple(
    f"{OWUI_COLLECTION_PREFIX}_{kind}"
    for kind in ("memories", "knowledge", "files", "web-search", "hash-based")
)


@dataclass(frozen=True, slots=True)
class MachineIdentity:
    """One of the exactly two non-human accounts."""

    username: str
    email: str
    role: str
    groups: tuple[str, ...] = ()


# The .invalid TLD (RFC 2606) keeps both addresses hostname-independent and
# unroutable; the frontend requires an email per account.
BREAK_GLASS: Final = MachineIdentity("gideon-admin", "gideon-admin@gideon.invalid", "admin")
EVAL_IDENTITY: Final = MachineIdentity(
    "gideon-eval", "gideon-eval@gideon.invalid", "user", (SERVICE_GROUP,)
)
EVAL_PASSWORD_SECRET: Final[str] = "gideon_eval_password"
MACHINE_IDENTITIES: Final[tuple[MachineIdentity, ...]] = (BREAK_GLASS, EVAL_IDENTITY)
OWUI_SECRET_NAMES: Final[tuple[str, ...]] = (
    "ldap_bind_password",
    "postgres_openwebui_password",
    "gideon_admin_password",
    API_SECRET_NAME,
    EXTRACTION_SECRET_NAME,
    QDRANT_SECRET_NAME,
)
# The pinned frontend shows this once per chat while the search toggle stays
# on.
WEB_SEARCH_CONFIRMATION_TEXT: Final[str] = (
    "Turning on search sends what you type — as search queries — to internet search engines, "
    "and fetches pages from the web. Do not paste client or case material here."
)
# The citations component's sources toggle and both rows of web-search results
# load an image from a third-party favicon service, using the source link as
# its query. The toggle falls back to the frontend's logo when it fails; the
# rows have no fallback. The pinned backend's security-headers module reads this
# value from the environment and its pure-ASGI middleware sets it on every
# response, computed once at start.  ``'self'`` admits the frontend's own files
# and uploads, ``data:`` admits stored profile images and forms-plugin inline
# backgrounds, and ``blob:`` admits the composer's previews.
# The Markdown renderer frames model-written iframe URLs and YouTube embeds,
# and hands model-written video and audio URLs to the browser. The frontend's
# own frames use srcdoc or same-origin file URLs, so frame-src allows 'self'.
# Media uses the same sources as images to allow local files and previews.
# Omitting default-src keeps this policy focused on images, frames, and media.
# The ingress header is the fallback if a frontend bump drops this setting.
# exempt: policy.
CONTENT_SECURITY_POLICY: Final[str] = (
    "img-src 'self' data: blob:; frame-src 'self'; media-src 'self' data: blob:"
)
# The pinned security-headers module accepts same-origin and sets
# Referrer-Policy on every response, so links followed off the box carry no
# site hostname as a referrer. exempt: policy.
REFERRER_POLICY: Final[str] = "same-origin"
# The pinned frontend (Open WebUI v0.11.3) reads ``USER_AGENT`` in its
# environment module, and ``safe_web`` puts it on the session headers every
# fetch forwards. Its own comment names Wikipedia and Cloudflare as blockers
# of langchain's default placeholder. When unset, that placeholder goes out;
# Wikipedia answers it with a 403 whose body is stored as the page because
# non-2xx responses do not raise. This descriptive product name and repository
# address, the convention a crawler declares itself by, turns Wikipedia's
# refusal into the page and changes nothing else in the 23-site probe.
# The value has no version, keeping the frontend's Compose block digest stable;
# a browser-shaped agent was declined.
# The SearXNG client's own request carries its named bot agent, unrelated to
# this value. exempt: policy.
WEB_LOADER_USER_AGENT: Final[str] = "GIDEON (+https://github.com/TNMD-FDO/gideon)"
# The loader's per-page bound in seconds. The pinned loader's session sets no
# timeout unless the loader factory is given one (``WEB_LOADER_TIMEOUT``,
# passed through as each fetch's total), so aiohttp's own 300 s default bounds
# a page that never answers; one site tarpits any address-carrying agent, and
# the factory's continue_on_failure then skips the page as an empty document
# once the bound passes while the other pages load.  Thirty seconds against
# pages that answer in a fraction of a second: a starting value corrected by
# watching the box.  exempt: policy.
WEB_LOADER_TIMEOUT_SECONDS: Final[int] = 30
CONTENT_EXTRACTION_ENGINE: Final[str] = "external"
# The speech-to-text list holds one content type no file carries, so every
# upload, audio included, goes to the extraction hook and none to the
# frontend's own speech model, which cannot load on the box.
# An empty list restores audio/* and video/webm on the pinned frontend, and
# entries without a slash are dropped. Replace this placeholder with the
# recorder's content type when chat dictation is enabled.
AUDIO_STT_PLACEHOLDER_CONTENT_TYPE: Final[str] = "application/x-gideon-no-speech-to-text"
# Three results per query, a fixed policy value recorded as exempt. The pinned
# client enforces it per query in code, while the query count comes from the
# task model.
WEB_SEARCH_RESULT_COUNT: Final[int] = 3
# The frontend's audit sink defaults to a file under its data directory. An
# explicit path gives the search-path check one known source.
AUDIT_LOG_FILE: Final[str] = "/app/backend/data/audit.log"
# The host directory the frontend's data mount binds, where the retention sweep
# finds the audit file's rotated archives.
OWUI_DATA_DIR: Final[str] = "/data/bulk/openwebui"
# The pinned frontend's default excluded paths, rendered as its comma-separated
# environment form.
AUDIT_EXCLUDED_PATHS: Final[str] = "/chats,/chat,/folders"
_WORKSPACE_ACCESS_FLAGS: Final[frozenset[str]] = frozenset(
    {"models", "knowledge", "prompts", "tools", "skills"}
)

# General's capabilities: web search and file context on, the other seven off.
# The pinned middleware runs its files handler only under the record's
# `file_context`; the search handler's loaded pages are
# files, and that handler is the only step that applies the citation template
# to them, so this flag makes the loaded pages available whole in context.
# `file_upload: false` keeps attachments out and `builtin_tools: false` keeps
# file tools out, since the engine has no tool-call parser. With no
# `defaultFeatureIds`, an enabled capability is offered
# but off for every new chat, and `memory: false` on the record forces memory
# off for every user regardless of the frontend's defaults or personal
# settings. `terminal` stays off beside `builtin_tools` because it also
# attaches tools. Display-only capabilities are absent, leaving the frontend's
# own defaults in place.
GENERAL_CAPABILITIES: Final[Mapping[str, bool]] = {
    "builtin_tools": False,
    "file_upload": False,
    "file_context": True,
    "vision": False,
    "memory": False,
    "code_interpreter": False,
    "image_generation": False,
    "web_search": True,
    "terminal": False,
}

# File Upload waits for Ingestion GA, and File Context stays off because the
# service assembles its own research context. Web search belongs to General.
# Built-in tools and terminal require tool calls the engine cannot parse.
# Memory would inject prior chat content. Vision, code execution, and image
# generation are outside the text-only research service's capabilities
# (exempt: policy toggles).
LEGAL_CAPABILITIES: Final[Mapping[str, bool]] = dict.fromkeys(GENERAL_CAPABILITIES, False)

# No suggestion cards on General's new-chat screen (exempt: policy toggles).
# The record is the one lever: at boot the pinned frontend replaces an empty
# DEFAULT_PROMPT_SUGGESTIONS with its stock six. The screen uses that list only
# when the record has none of its own, and otherwise shows the name and
# description alone. A product list is later fog, to be written after real use
# has been watched under general.yaml's rules.
GENERAL_SUGGESTION_PROMPTS: Final[tuple[Mapping[str, str], ...]] = ()

# The composer's interface defaults (exempt: policy toggles). At the pin a
# card tap submits unless insertSuggestionPrompt is true. The frontend merges
# these defaults under each user's saved settings, so their choice stands.
# Only Legal shows cards because General supplies an empty list.
INTERFACE_DEFAULTS: Final[Mapping[str, bool]] = {
    "richTextInput": False,
    "insertSuggestionPrompt": True,
}

# This is the request shape the engine can serve, not a sampling override.
# The per-chat search toggle runs the non-tool path, using queries from the
# task model and loading whole pages into context, only under this mode. Under
# the default `native`, it expects the `search_web` built-in tool, which
# `builtin_tools: false` suppresses, so the toggle silently does nothing. The
# mode also stops built-in tools being added at all and opens nothing else:
# other gated paths sit behind capabilities that are off.
GENERAL_FUNCTION_CALLING: Final[str] = "legacy"

# Model and Function sync forms carry these row fields. The server
# replaces the owner with the syncing admin's id and the update time with its
# clock, while it stores the creation time verbatim. Shared placeholders keep
# both deterministic.
SYNC_ROW_USER_ID: Final[str] = BREAK_GLASS.username
SYNC_ROW_CREATED_AT: Final[int] = 0
SYNC_ROW_UPDATED_AT: Final[int] = 0

# The banner route requires a timestamp. The page ignores it, so a fixed
# value keeps comparisons exact.
BANNER_TIMESTAMP: Final[int] = 0

# A grant entry in the sync payload must carry an id, a resource type, a
# resource id, and a creation time the server discards, keeping only the
# (principal_type, principal_id, permission) triple. The server forces the
# resource fields; the id and time are deterministic placeholders.
MODEL_GRANT_ID: Final[str] = "gideon-public-read"
MODEL_GRANT_RESOURCE_TYPE: Final[str] = "model"
MODEL_GRANT_CREATED_AT: Final[int] = 0


@dataclass(frozen=True, slots=True)
class GeneralTexts:
    """The three release texts for General's preset and service instruction."""

    name: str
    description: str
    system_prompt: str


@dataclass(frozen=True, slots=True)
class LegalTexts:
    """The release name and description for the Legal model record."""

    name: str
    description: str


@dataclass(frozen=True, slots=True)
class LegalStarter:
    """One new-chat card and the question it supplies."""

    title: tuple[str, str]
    content: str


def permission_tree(inputs: RenderInputs) -> dict[str, dict[str, bool]]:
    """Load the complete versioned permission tree supplied to render."""

    try:
        source = inputs.templates[PERMISSIONS_TEMPLATE]
    except KeyError as exc:
        raise ValueError(f"Render template {PERMISSIONS_TEMPLATE} is missing.") from exc
    try:
        document = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        raise ValueError(f"Render template {PERMISSIONS_TEMPLATE} is invalid: {exc}") from exc
    if not isinstance(document, Mapping):
        raise TypeError(f"Render template {PERMISSIONS_TEMPLATE} must be a mapping.")
    tree: dict[str, dict[str, bool]] = {}
    for section, values in document.items():
        if not isinstance(section, str) or not isinstance(values, Mapping):
            raise TypeError(f"Render template {PERMISSIONS_TEMPLATE} has an invalid section.")
        leaves: dict[str, bool] = {}
        for leaf, value in values.items():
            if not isinstance(leaf, str) or not isinstance(value, bool):
                raise TypeError(
                    f"Render template {PERMISSIONS_TEMPLATE} has an invalid permission leaf."
                )
            leaves[leaf] = value
        tree[section] = leaves
    return tree


def _release_texts(
    inputs: RenderInputs, template: str, fields: tuple[str, ...]
) -> dict[str, str]:
    """Parse the release texts before substituting the office name.

    This keeps punctuation in the office name from affecting YAML parsing.
    Release texts use ``$office_name`` and escape literal dollars as ``$$``.
    Double-brace variables are reserved for the frontend, which substitutes
    them at request time and leaves an unresolved one empty, so the tests hold
    each template free of them.
    """

    def leaf_error(leaf: str, detail: str) -> ValueError:
        return ValueError(f"Render template {template} leaf {leaf} {detail}.")

    try:
        source = inputs.templates[template]
    except KeyError as exc:
        raise ValueError(f"Render template {template} is missing.") from exc
    try:
        document = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        raise ValueError(f"Render template {template} is invalid: {exc}") from exc
    if not isinstance(document, Mapping):
        raise TypeError(f"Render template {template} must be a mapping.")
    for leaf in fields:
        if leaf not in document:
            raise leaf_error(leaf, "is missing")
    for key in document:
        if key not in fields:
            raise leaf_error(str(key), f"is not one of {', '.join(fields)}")
    values: dict[str, str] = {}
    for leaf in fields:
        value = document[leaf]
        if not isinstance(value, str) or not value:
            raise leaf_error(leaf, "must be a non-empty string")
        try:
            values[leaf] = Template(value).substitute(office_name=inputs.site.office.name)
        except (KeyError, ValueError) as exc:
            raise leaf_error(
                leaf,
                "may carry only the $office_name placeholder; write a literal dollar sign as $$",
            ) from exc
    return values


def general_texts(inputs: RenderInputs) -> GeneralTexts:
    """Load General's three release texts with the office name filled in."""

    return GeneralTexts(
        **_release_texts(inputs, GENERAL_TEMPLATE, ("name", "description", "system_prompt"))
    )


def legal_texts(inputs: RenderInputs) -> LegalTexts:
    """Load Legal's two release texts with the office name filled in."""

    return LegalTexts(**_release_texts(inputs, LEGAL_TEMPLATE, ("name", "description")))


def legal_starters(inputs: RenderInputs) -> tuple[LegalStarter, ...]:
    """Validate Legal's cards and substitute the office name after YAML parsing."""

    template = LEGAL_STARTERS_TEMPLATE

    def leaf_error(leaf: str, detail: str) -> ValueError:
        return ValueError(f"Render template {template} leaf {leaf} {detail}.")

    def starter_text(value: object, leaf: str) -> str:
        if not isinstance(value, str) or not value:
            raise leaf_error(leaf, "must be a non-empty string")
        try:
            return Template(value).substitute(office_name=inputs.site.office.name)
        except (KeyError, ValueError) as exc:
            raise leaf_error(
                leaf,
                "may carry only the $office_name placeholder; write a literal dollar sign as $$",
            ) from exc

    try:
        source = inputs.templates[template]
    except KeyError as exc:
        raise ValueError(f"Render template {template} is missing.") from exc
    try:
        document = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        raise ValueError(f"Render template {template} is invalid: {exc}") from exc
    if not isinstance(document, Mapping):
        raise ValueError(f"Render template {template} must be a mapping.")
    field = "suggestion_prompts"
    if field not in document:
        raise leaf_error(field, "is missing")
    for key in document:
        if key != field:
            raise leaf_error(str(key), f"is not one of {field}")
    prompts = document[field]
    if not isinstance(prompts, list) or not prompts:
        raise leaf_error(field, "must be a non-empty list")
    if len(prompts) > MAX_LEGAL_STARTERS:
        raise leaf_error(field, f"must have at most {MAX_LEGAL_STARTERS} entries")

    starters = []
    for index, prompt in enumerate(prompts):
        leaf = f"{field}[{index}]"
        if not isinstance(prompt, Mapping):
            raise leaf_error(leaf, "must be a mapping")
        for name in ("title", "content"):
            if name not in prompt:
                raise leaf_error(f"{leaf}.{name}", "is missing")
        for key in prompt:
            if key not in ("title", "content"):
                raise leaf_error(f"{leaf}.{key}", "is not one of title, content")
        title = prompt["title"]
        if not isinstance(title, list) or len(title) != 2:
            raise leaf_error(f"{leaf}.title", "must be a list of two strings")
        starters.append(
            LegalStarter(
                title=(
                    starter_text(title[0], f"{leaf}.title[0]"),
                    starter_text(title[1], f"{leaf}.title[1]"),
                ),
                content=starter_text(prompt["content"], f"{leaf}.content"),
            )
        )
    return tuple(starters)


def general_instruction_text(inputs: RenderInputs) -> str:
    """Render General's system prompt with one trailing newline."""

    return general_texts(inputs).system_prompt + "\n"


def _permission_environment(tree: Mapping[str, Mapping[str, bool]]) -> dict[str, str]:
    environment: dict[str, str] = {}
    for section, leaves in tree.items():
        for leaf, value in leaves.items():
            suffix = "_ACCESS" if section == "workspace" and leaf in _WORKSPACE_ACCESS_FLAGS else ""
            name = f"USER_PERMISSIONS_{section}_{leaf}{suffix}".upper()
            environment[name] = "true" if value else "false"
    return environment


# ASCII DNS labels, an internationalized name in its xn-- form, and one
# optional final dot, which a browser keeps in the origin.
_ORIGIN_HOST: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.?")


def webui_origin(url: str) -> str:
    """Return the HTTP origin of the frontend URL in browser form."""

    # The CORS check compares strings, so the host takes the form a browser
    # serializes: lower case, an IPv6 literal compressed. A Unicode name is
    # refused rather than converted, since its browser form follows rules the
    # standard library's codec does not.
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
        if parsed.scheme not in {"http", "https"} or not hostname:
            raise ValueError
        if ":" in hostname:
            host = f"[{ipaddress.IPv6Address(hostname).compressed}]"
        else:
            host = hostname.lower()
            if _ORIGIN_HOST.fullmatch(host) is None:
                raise ValueError
    except ValueError:
        raise ValueError(
            "Cannot render the Open WebUI origin: hostname must yield an HTTP origin, "
            "written in ASCII (an internationalized name in its xn-- form). "
            "Correct hostname in /etc/gideon/site.yaml, then re-run render."
        ) from None

    default_port = 443 if parsed.scheme == "https" else 80
    if port is not None and port != default_port:
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}"


def owui_environment(
    inputs: RenderInputs,
    *,
    engine: bool = True,
    search: bool = True,
    directory: bool = True,
    store: bool = True,
    webui_url: str | None = None,
) -> Mapping[str, str]:
    """Return the non-secret Compose environment for Open WebUI.

    The service connection is rendered only on a GPU host and only when
    ``engine`` is true — the drill passes false because its project has no
    service to reach. ``search`` and ``directory`` false render the search
    switch and ``ENABLE_LDAP`` off with no search or LDAP keys whatever the
    site says — the ``gideon-ci`` sibling, which has neither.
    ``store`` false leaves the image's own vector-store settings in place for
    a project without Qdrant.
    The drill and the sibling pass their loopback address as ``webui_url``.
    """

    if webui_url is None:
        urls = [f"https://{inputs.site.hostname}"]
        if inputs.site.https_address:
            urls.append(f"https://{inputs.site.https_address}")
    else:
        urls = [webui_url]
    ldap = inputs.site.auth.ldap
    connected = engine and not inputs.no_gpu
    searching = engine and search and search_enabled(inputs)
    extraction_url = extraction_base_url()
    if not extraction_url:
        raise ValueError(
            "Cannot render Open WebUI: the extraction hook URL (EXTERNAL_DOCUMENT_LOADER_URL) "
            "is empty. The release is broken because the frontend would use its built-in parsers. "
            f"Run {report.command('apply')} from a released tag."
        )
    environment: dict[str, str] = {
        "WEBUI_NAME": "GIDEON",
        "WEBUI_URL": urls[0],
        # The image defaults to *. The pinned backend splits this setting on
        # semicolons, validates HTTP origins as scheme://host with an optional
        # port, and passes them to CORS and the socket server.
        # WEBUI_URL supplies the first origin and the URL for the search
        # descriptor, notification links, and OAuth. The directory sign-in
        # depends on neither origin. Foreign origins fail preflight and socket
        # checks and cannot read credentialed responses. Simple cross-origin
        # requests still reach the frontend.
        "CORS_ALLOW_ORIGIN": ";".join(webui_origin(url) for url in urls),
        "ENABLE_PERSISTENT_CONFIG": "false",
        "ENABLE_SIGNUP": "false",
        "ENABLE_LOGIN_FORM": "true",
        "DEFAULT_USER_ROLE": "user",
        "WEBUI_ADMIN_EMAIL": BREAK_GLASS.email,
        "WEBUI_ADMIN_NAME": BREAK_GLASS.username,
        "WEBUI_SECRET_KEY_FILE": "/run/secrets/webui_secret_key",
        "JWT_EXPIRES_IN": f"{inputs.site.auth.session_hours}h",
        "WEBUI_SESSION_COOKIE_SECURE": "true",
        "WEBUI_SESSION_COOKIE_SAME_SITE": "strict",
        # The frontend's process-wide logger threshold controls search-query
        # diagnostics; the audit level controls content detail, not Python log
        # severity.
        "GLOBAL_LOG_LEVEL": "INFO",
        "AUDIT_LOG_LEVEL": "METADATA",
        # The audit default is a file below DATA_DIR, and stdout is disabled so
        # audit rows do not reach the container journal.
        "AUDIT_LOGS_FILE_PATH": AUDIT_LOG_FILE,
        "ENABLE_AUDIT_STDOUT": "false",
        "AUDIT_EXCLUDED_PATHS": AUDIT_EXCLUDED_PATHS,
        # The pinned middleware audits POST, PUT, PATCH, and DELETE; enabling
        # this switch adds GET, putting a page load's URI and query string into
        # the audit file.  Off by default, and rendered by name as
        # ENABLE_QUERIES_CACHE is.
        "ENABLE_AUDIT_GET_REQUESTS": "false",
        # The frontend clears uvicorn's two loggers at startup and attaches its
        # own handler to each logger named here. The default uvicorn.access
        # logger would restore access lines to the journal after the Compose
        # command disables them; each connection asks for handlers when it
        # opens. Naming uvicorn.error keeps the flag effective and sends
        # harmless lifecycle lines to the journal. The value is comma-split
        # without trimming.
        "AUDIT_UVICORN_LOGGER_NAMES": "uvicorn.error",
        # OpenTelemetry's root and signal gates are explicit: tracing needs both
        # root and trace gates, while metrics and logs have their own gates.
        "ENABLE_OTEL": "false",
        "ENABLE_OTEL_TRACES": "false",
        "ENABLE_OTEL_METRICS": "false",
        "ENABLE_OTEL_LOGS": "false",
        # The same-request query cache emits generated queries at INFO, so it
        # stays off at its pinned default.
        "ENABLE_QUERIES_CACHE": "false",
        # Loguru's diagnostic dump can include local values in tracebacks; it
        # is pinned off.
        "LOGURU_DIAGNOSE": "false",
        "ENABLE_ADMIN_CHAT_ACCESS": "true",
        "BYPASS_ADMIN_ACCESS_CONTROL": "true",
        "ENABLE_API_KEYS": "true",
        "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS": "true",
        "API_KEYS_ALLOWED_ENDPOINTS": ",".join(ALLOWED_ENDPOINTS),
        "BYPASS_EMBEDDING_AND_RETRIEVAL": "true",
        # This governs the search path and the attach route's HTML branch;
        # General uses neither vectors nor embeddings.
        "BYPASS_WEB_SEARCH_EMBEDDING_AND_RETRIEVAL": "true",
        # The pinned frontend loads an in-process SentenceTransformer at start
        # for any non-empty model name, the image's baked default among them,
        # fetching it from the hub with its update check on. An empty name
        # makes get_ef import and load nothing, so a flipped bypass fails at
        # its first embedding with the frontend's own message instead of
        # writing 384-dimension vectors the store refuses. The hub switch, the
        # one the model servers carry in models.lock, closes every remaining
        # huggingface_hub path (whisper's retry among them) without
        # OFFLINE_MODE's wider reach. The engine key keeps its default, the
        # in-process engine, so nothing points the frontend at gideon-embed.
        "RAG_EMBEDDING_MODEL": "",
        "HF_HUB_OFFLINE": "1",
        "STORAGE_PROVIDER": "local",
        # Leave CONTENT_EXTRACTION_SUPPORTED_MEDIA_MIME_TYPES unset: even an
        # empty value can mark video completed without text. Leave
        # EXTERNAL_DOCUMENT_LOADER_HEADERS unset because a header template
        # can override the hook's bearer key.
        "CONTENT_EXTRACTION_ENGINE": CONTENT_EXTRACTION_ENGINE,
        "EXTERNAL_DOCUMENT_LOADER_URL": extraction_url,
        "AUDIO_STT_SUPPORTED_CONTENT_TYPES": AUDIO_STT_PLACEHOLDER_CONTENT_TYPE,
        "RAG_FILE_MAX_SIZE": str(EXTRACTION_SIZE_LIMIT_MB),
        "ENABLE_OLLAMA_API": "false",
        "ENABLE_OPENAI_API": "false",
    }
    if store:
        # With this prefix and multitenancy on, the client names exactly five
        # shared collections in OWUI_COLLECTION_NAMES. Every point carries a tenant_id
        # equal to the frontend's own collection name, and a collection comes
        # into being at the first write of its kind and by nothing else. The
        # frontend holds a read-only token on those names signed by the store's
        # main key, so the store refuses every write and every other collection.
        # Multitenancy on and gRPC off are the pinned tag's defaults,
        # rendered so a pin bump cannot move the layout or the transport.
        # QDRANT_ON_DISK, QDRANT_HNSW_M, and QDRANT_GRPC_PORT are read only at
        # a collection's creation or over gRPC, and QDRANT_TIMEOUT stays as
        # shipped.
        environment.update(
            {
                "VECTOR_DB": "qdrant",
                "QDRANT_URI": qdrant_rest_url(),
                "QDRANT_COLLECTION_PREFIX": OWUI_COLLECTION_PREFIX,
                "ENABLE_QDRANT_MULTITENANCY_MODE": "true",
                "QDRANT_PREFER_GRPC": "false",
            }
        )
    if connected:
        # One Chat Completions connection, discovered from the service's model
        # list. Leaving out OPENAI_API_CONFIGS keeps the request shape Chat
        # Completions and uses live model discovery. General is the task model,
        # with tags, follow-ups, and autocomplete off. The key rides the env file.
        environment.update(
            {
                "ENABLE_OPENAI_API": "true",
                "OPENAI_API_BASE_URLS": api_base_url(),
                # Forward plain user-info headers to the service; the signed-JWT
                # form is unused, and the service reads the email header as its
                # source identity.
                "ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                "TASK_MODEL_EXTERNAL": GENERAL_MODEL_ID,
                "ENABLE_TITLE_GENERATION": "true",
                # One route serves a first thumb click's tags call and a chat's
                # auto-tags after a turn, and with this off it answers disabled
                # before any model call, so the one switch ends both; generated
                # tags held the engine and no GIDEON reader uses them. The page
                # reads the disabled reply as an empty list, so the rating's tag
                # write still follows the click, with no engine call. Titles,
                # search queries, and hand-added tags are unaffected. Upstream
                # default true (exempt: policy toggles). Re-read the frontend
                # contract's rows 7 and 9 at a pin bump.
                "ENABLE_TAGS_GENERATION": "false",
                "ENABLE_SEARCH_QUERY_GENERATION": "true",
                # The query step is given the last message alone, framed, and
                # the template's opening is how General's service tells the
                # call, so it renders wherever the switch is. Re-read the
                # frontend contract's rows 3 and 7 at a pin bump.
                "QUERY_GENERATION_PROMPT_TEMPLATE": querytemplate.TEMPLATE,
                # The files handler asks the task model for retrieval queries
                # unless every files item is marked full-context; the search
                # handler's bypass append marks nothing, and the same-request
                # cache is off so no query text reaches a log.  Under bypass the
                # queries are never read, so the call is pure cost.  Disabled,
                # the task router raises the feature-disabled exception inside
                # the handler's own try, which passes, and the sources are
                # built from the docs whole.  The upstream default is true; the
                # later Research branch renders its own value.
                "ENABLE_RETRIEVAL_QUERY_GENERATION": "false",
                "ENABLE_FOLLOW_UP_GENERATION": "false",
                "ENABLE_AUTOCOMPLETE_GENERATION": "false",
                # General is the frontend's default model for every user.  The
                # pinned frontend reads this as one raw comma-separated id list,
                # serves it as `default_models` to a signed-in caller, and a new
                # chat takes it after a `?model=` parameter, a folder's pins,
                # and the user's own default, and before its fallback to the
                # first visible model. Rendered where General's record is (a connected
                # GPU host).  A panel edit lives in the process's memory until
                # the frontend next starts, which apply causes only when a
                # frontend-owned file changed.
                "DEFAULT_MODELS": GENERAL_MODEL_ID,
                # The pinned frontend sorts the listing only when this list is
                # non-empty, so the rendered order puts General first for every
                # role (exempt: policy toggles).
                "MODEL_ORDER_LIST": model_order_list(),
            }
        )
    if searching:
        environment.update(
            {
                # Use unmodified SearXNG for the non-tool path General's record
                # opens.
                "ENABLE_WEB_SEARCH": "true",
                "WEB_SEARCH_ENGINE": "searxng",
                # The frontend adds its query string to the Caddy hop's URL.
                "SEARXNG_QUERY_URL": searxng_query_url(),
                # Return three results per query.
                "WEB_SEARCH_RESULT_COUNT": str(WEB_SEARCH_RESULT_COUNT),
                # The safe_web loader fetches whole pages; the snippet shortcut
                # stays off.
                "WEB_LOADER_ENGINE": "safe_web",
                "USER_AGENT": WEB_LOADER_USER_AGENT,
                "WEB_LOADER_TIMEOUT": str(WEB_LOADER_TIMEOUT_SECONDS),
                "BYPASS_WEB_SEARCH_WEB_LOADER": "false",
                # The loader honors the proxy environment variables.
                "WEB_SEARCH_TRUST_ENV": "true",
                "ENABLE_WEB_LOADER_SSL_VERIFICATION": "true",
                # Let the frontend show its search reminder.
                "ENABLE_WEB_SEARCH_CONFIRMATION": "true",
                "WEB_SEARCH_CONFIRMATION_CONTENT": WEB_SEARCH_CONFIRMATION_TEXT,
                # The pinned frontend parses this setting as a JSON array.
                "WEB_SEARCH_DOMAIN_FILTER_LIST": json.dumps(
                    list(inputs.site.web.domain_filter), separators=(",", ":")
                ),
            }
        )
    else:
        # Disconnected frontends and sites with search off have no search path.
        environment["ENABLE_WEB_SEARCH"] = "false"
    environment.update(
        {
            # The editor loads its typography rules only with rich text on.
            # They rewrite typed forms such as "(c)". With rich text off,
            # the formatting toolbar and Markdown shortcuts are hidden and
            # pasted content arrives as plain text. The frontend merges this
            # default under the user's settings, so turning rich text back on
            # is a saved choice. Re-read the frontend contract's row 23 at a
            # pin bump.
            "DEFAULT_INTERFACE_SETTINGS": json.dumps(
                INTERFACE_DEFAULTS, separators=(",", ":"), sort_keys=True
            ),
            # Thumbs on for every chat the frontend shows: the pinned frontend
            # shows them when this switch and the chat.rate_response permission
            # both hold and reads no model record for either, so there is no
            # per-model gate.  Upstream default true; exempt: policy toggle.
            "ENABLE_MESSAGE_RATING": "true",
            # The pinned frontend's evaluation arena (anonymous chatbots,
            # votes, a leaderboard) is on by default and offered to admins
            # alone; an arena turn draws a model at random from the
            # process-wide cache, where General is the only candidate here.
            # A feature outside the evaluation harness and General's
            # feature list, off for every role on every host (exempt: policy
            # toggles).  The Admin → Evaluations page stays.
            "ENABLE_EVALUATION_ARENA_MODELS": "false",
            # Notes and Calendar default on in the pinned frontend. Turning
            # both off hides their controls for admins too, removes the
            # composer's attach-a-note item, and closes the calendar routes
            # for every role. Channels defaults off and is set explicitly so a
            # pin bump cannot enable it. Folders stays on with its shipped
            # ENABLE_FOLDERS default. exempt: policy toggles.
            "ENABLE_NOTES": "false",
            "ENABLE_CALENDAR": "false",
            "ENABLE_CHANNELS": "false",
            # Automations default on, though the users' permission is off.
            # An admin's scheduled automation can run a full completion even
            # during the quiet window. The scheduler checks this switch before
            # running a due automation, so turning it off covers every role.
            # exempt: policy toggles.
            "ENABLE_AUTOMATIONS": "false",
            # Community sharing defaults on. Admins bypass chat.share, and
            # the Share dialog's community button posts the whole chat to
            # openwebui.com. This switch gates community sharing for every
            # role. exempt: policy toggles.
            "ENABLE_COMMUNITY_SHARING": "false",
            # No egress off the allowlist and no self-update nudge: releases are
            # digest-pinned, so the frontend never phones home for versions or models.
            "ENABLE_VERSION_UPDATE_CHECK": "false",
            "CONTENT_SECURITY_POLICY": CONTENT_SECURITY_POLICY,
            "REFERRER_POLICY": REFERRER_POLICY,
            "TZ": inputs.site.office.timezone,
            "ENABLE_LDAP": "true" if directory else "false",
        }
    )
    if directory:
        environment.update(
            {
                "LDAP_SERVER_LABEL": ldap.host,
                "LDAP_SERVER_HOST": ldap.host,
                "LDAP_SERVER_PORT": str(ldap.port),
                "LDAP_USE_TLS": "true",
                "LDAP_VALIDATE_CERT": "true",
                "LDAP_CA_CERT_FILE": "/etc/gideon/ca.pem",
                "LDAP_APP_DN": bind_identity(ldap.bind_user, ldap.host),
                "LDAP_SEARCH_BASE": ldap.search_base,
                "LDAP_SEARCH_FILTERS": f"(memberOf={filter_value(ldap.users_group_dn)})",
                "LDAP_ATTRIBUTE_FOR_USERNAME": "sAMAccountName",
                # The frontend keys every human by this address, which is an
                # identity rather than a mailbox; every directory account has one.
                "LDAP_ATTRIBUTE_FOR_MAIL": "userPrincipalName",
                "ENABLE_LDAP_GROUP_MANAGEMENT": "true",
                "ENABLE_LDAP_GROUP_CREATION": "false",
                "LDAP_ATTRIBUTE_FOR_GROUPS": "memberOf",
            }
        )
    environment.update(_permission_environment(permission_tree(inputs)))
    if inputs.site.egress_proxy:
        # The frontend's HTTP client reads the proxy variables unconditionally.
        # Including caddy keeps the search hop on the Compose network.
        # An upload must never leave through the proxy, even on hosts without
        # the extraction hook.
        no_proxy = f"{NO_PROXY_LOCAL},caddy,postgres,open-webui,{API_SERVICE_NAME}"
        if store:
            no_proxy += f",{QDRANT_SERVICE_NAME}"
        environment["NO_PROXY"] = no_proxy
    return environment


def public_read_grant(model_id: str) -> Mapping[str, object]:
    """Give every verified user read access to a model.

    The ``user`` principal with the ``*`` id is the frontend's form for every
    authenticated account.
    """

    return model_read_grant(model_id, principal_type="user", principal_id="*")


def model_read_grant(
    model_id: str, *, principal_type: str, principal_id: str
) -> Mapping[str, object]:
    """Build a read grant with the placeholder fields the sync form requires."""

    return {
        "id": MODEL_GRANT_ID,
        "resource_type": MODEL_GRANT_RESOURCE_TYPE,
        "resource_id": model_id,
        "principal_type": principal_type,
        "principal_id": principal_id,
        "permission": "read",
        "created_at": MODEL_GRANT_CREATED_AT,
    }


def general_preset_record(inputs: RenderInputs) -> Mapping[str, object]:
    """Build General's row on the model discovered from its own service."""

    texts = general_texts(inputs)
    # The frontend reads this baseless row by its public-read grant and applies
    # its params to the discovered service model. General's instruction belongs
    # to the service, so the frontend splices none.
    return {
        "id": GENERAL_MODEL_ID,
        "user_id": SYNC_ROW_USER_ID,
        "base_model_id": None,
        "name": texts.name,
        "params": {"function_calling": GENERAL_FUNCTION_CALLING},
        "meta": {
            "description": texts.description,
            "capabilities": dict(GENERAL_CAPABILITIES),
            "suggestion_prompts": [dict(prompt) for prompt in GENERAL_SUGGESTION_PROMPTS],
            "filterIds": list(GENERAL_FILTER_IDS),
            "actionIds": list(GENERAL_ACTION_IDS),
        },
        "access_grants": [dict(public_read_grant(GENERAL_MODEL_ID))],
        "is_active": True,
        "updated_at": SYNC_ROW_UPDATED_AT,
        "created_at": SYNC_ROW_CREATED_AT,
    }


def legal_preset_record(inputs: RenderInputs) -> Mapping[str, object]:
    """Build the baseless model record on the Legal Pipe's own id."""

    texts = legal_texts(inputs)
    return {
        "id": LEGAL_PIPE_ID,
        "user_id": SYNC_ROW_USER_ID,
        "base_model_id": None,
        "name": texts.name,
        "params": {},
        "meta": {
            "description": texts.description,
            "capabilities": dict(LEGAL_CAPABILITIES),
            "suggestion_prompts": [
                {"title": list(starter.title), "content": starter.content}
                for starter in legal_starters(inputs)
            ],
            # An explicit empty list clears a live attachment even if sync merges meta.
            "filterIds": [],
            "actionIds": [LEGAL_COPY_ID],
        },
        "access_grants": [
            {"principal_type": "group", "group": name, "permission": "read"}
            for name in (group_name(inputs.site.auth.ldap.users_group), SERVICE_GROUP)
        ],
        "is_active": True,
        "updated_at": SYNC_ROW_UPDATED_AT,
        "created_at": SYNC_ROW_CREATED_AT,
    }


_MODEL_RECORDS: Final[Mapping[str, Callable[[RenderInputs], Mapping[str, object]]]] = {
    GENERAL_MODEL_ID: general_preset_record,
    LEGAL_PIPE_ID: legal_preset_record,
}


def model_record_ids() -> tuple[str, ...]:
    """Return the manifest's model IDs in registry order."""

    return tuple(_MODEL_RECORDS)


def model_order_list() -> str:
    """Encode the manifest's model order as the compact JSON the frontend reads."""

    return json.dumps(model_record_ids(), separators=(",", ":"))


def owui_secret_names(
    inputs: RenderInputs, *, directory: bool = True, store: bool = True
) -> tuple[str, ...]:
    """The secret names the frontend's env file reads on this host, in emit order.

    The one declaration the emitter and the consumer map share: the LDAP bind
    password, the frontend's database password, the break-glass password, the
    service's key while the marker is absent, the extraction hook's key on
    every host, the store's main key to sign the frontend's read-only token on
    its five collections when ``store`` is true, and the proxy credential
    when the inputs carry it.
    """

    names = ["postgres_openwebui_password", "gideon_admin_password"]
    if directory:
        names.insert(0, "ldap_bind_password")
    if not inputs.no_gpu:
        names.append(API_SECRET_NAME)
    names.append(EXTRACTION_SECRET_NAME)
    if store:
        names.append(QDRANT_SECRET_NAME)
    # The proxy helper reads the credential only under a configured proxy, so a
    # leftover credential file with the proxy off is carried by nothing.
    if inputs.site.egress_proxy and PROXY_AUTH_NAME in inputs.secrets:
        names.append(PROXY_AUTH_NAME)
    return tuple(names)


def owui_secret_environment(
    inputs: RenderInputs,
    *,
    directory: bool = True,
    store: bool = True,
    empty_key_fix: str | None = None,
) -> Mapping[str, str]:
    """Return raw env-file values, including the hook's key on every host.

    ``empty_key_fix`` replaces production's recovery for an empty hook key, so
    a stack with its own secrets directory names its own commands.
    """

    def required(name: str) -> str:
        value = inputs.secrets.get(name)
        if value is None:
            raise ValueError(f"Render secret is missing: {name}.")
        return value

    names = owui_secret_names(inputs, directory=directory, store=store)
    values: dict[str, str] = {
        "DATABASE_URL": (
            "postgresql://openwebui:"
            + quote(required("postgres_openwebui_password"), safe="")
            + "@postgres:5432/openwebui"
        ),
        "WEBUI_ADMIN_PASSWORD": required("gideon_admin_password"),
    }
    if directory:
        values = {"LDAP_APP_PASSWORD": required("ldap_bind_password"), **values}
    if API_SECRET_NAME in names:
        values["OPENAI_API_KEYS"] = required(API_SECRET_NAME)
    extraction_key = required(EXTRACTION_SECRET_NAME)
    if not extraction_key.strip():
        raise ValueError(" ".join((
            f"Extraction hook secret file is empty or whitespace: {secret_path(EXTRACTION_SECRET_NAME)}.",
            "An empty key would restore the frontend's built-in parsers.",
            empty_key_fix or extraction_key_fix(),
        )))
    values["EXTERNAL_DOCUMENT_LOADER_API_KEY"] = extraction_key
    if QDRANT_SECRET_NAME in names:
        values["QDRANT_API_KEY"] = qdrant_read_token(required(QDRANT_SECRET_NAME), OWUI_COLLECTION_NAMES)
    values.update(proxy_environment_values(inputs))
    return values


def extraction_key_fix() -> str:
    """Production's recovery from an empty hook key, in the order that works.

    ``secrets rotate`` renders in its own preconditions, so it meets the same
    refusal until ``apply`` has minted a key in place of the removed file.
    """

    return (
        f"Remove the empty file, run {report.command('apply')} to generate a key, "
        f"then run {report.command(f'secrets rotate {EXTRACTION_SECRET_NAME}')} "
        "to refresh every consumer's key."
    )


def owui_env_file_text(values: Mapping[str, str]) -> str:
    """Render Open WebUI's secret environment mapping as raw lines."""

    return "".join(f"{name}={value}\n" for name, value in values.items())


class OwuiEnvArtifact(Artifact):
    """Render the raw, secret-bearing Open WebUI env file.

    The frontend reads passwords and API keys from its environment only, so
    this file carries the LDAP bind password, database URL, break-glass
    password, the extraction hook's key on every host, a token read-only on
    the five frontend collections signed by the store's main key, and — on a
    GPU host — the service's key, which the frontend pairs with its one base
    URL.
    """

    name = "open-webui-env"
    relative_path = "open-webui/env"
    mode = 0o600
    owners = ("open-webui",)
    secret = True

    def secret_names(self, inputs: RenderInputs) -> tuple[str, ...]:
        return owui_secret_names(inputs)

    def emit(self, inputs: RenderInputs) -> str:
        return owui_env_file_text(owui_secret_environment(inputs))


def _manifest_permissions(inputs: RenderInputs, *, api_keys: bool = False) -> dict[str, dict[str, bool]]:
    permissions = deepcopy(permission_tree(inputs))
    if api_keys:
        permissions["features"]["api_keys"] = True
    return permissions


def _manifest_group(name: str, membership: str, permissions: Mapping[str, Mapping[str, bool]]) -> Mapping[str, object]:
    return {
        "name": name,
        "membership": membership,
        "permissions": permissions,
    }


def _compiled_function_template(inputs: RenderInputs, path: str) -> str:
    """Read and compile a Function template before it can reach the manifest."""

    content = template_text(inputs, path)
    try:
        compile(content, path, "exec")
    except SyntaxError as exc:
        line = exc.lineno if exc.lineno is not None else "unknown"
        raise ValueError(
            f"Render template {path} has a syntax error on line {line}: {exc.msg}."
        ) from exc
    return content


def _legal_pipe_function(inputs: RenderInputs) -> Mapping[str, object]:
    """Build the Legal Pipe's Functions sync row."""

    return {
        "id": LEGAL_PIPE_ID,
        "user_id": SYNC_ROW_USER_ID,
        "name": LEGAL_PIPE_NAME,
        "type": "pipe",
        "content": _compiled_function_template(inputs, LEGAL_PIPE_TEMPLATE),
        "meta": {"description": LEGAL_PIPE_DESCRIPTION},
        "valves": {},
        "is_active": True,
        "is_global": False,
        "updated_at": SYNC_ROW_UPDATED_AT,
        "created_at": SYNC_ROW_CREATED_AT,
    }


def _legal_copy_function(inputs: RenderInputs) -> Mapping[str, object]:
    """Build the Legal Copy Action's Functions sync row."""

    return {
        "id": LEGAL_COPY_ID,
        "user_id": SYNC_ROW_USER_ID,
        "name": LEGAL_COPY_NAME,
        "type": "action",
        "content": _compiled_function_template(inputs, LEGAL_COPY_TEMPLATE),
        "meta": {"description": LEGAL_COPY_DESCRIPTION, "manifest": {}},
        "valves": {},
        "is_active": True,
        "is_global": False,
        "updated_at": SYNC_ROW_UPDATED_AT,
        "created_at": SYNC_ROW_CREATED_AT,
    }


class ApplyManifestArtifact(Artifact):
    """Render the desired Open WebUI groups, identities, and sync sets.

    A GPU host carries General's and Legal's baseless model records and both Legal Functions.
    A no-GPU host carries empty model and Function sets for desired-state sync.
    """

    name = "open-webui-manifest"
    relative_path = "open-webui/manifest.yaml"
    template_paths = (
        PERMISSIONS_TEMPLATE,
        GENERAL_TEMPLATE,
        LEGAL_TEMPLATE,
        LEGAL_STARTERS_TEMPLATE,
        LEGAL_PIPE_TEMPLATE,
        LEGAL_COPY_TEMPLATE,
    )

    def emit(self, inputs: RenderInputs) -> str:
        ldap = inputs.site.auth.ldap
        permissions = _manifest_permissions(inputs)
        groups: list[Mapping[str, object]] = [
            _manifest_group(group_name(ldap.users_group), "ldap", permissions),
            _manifest_group(group_name(ldap.admins_group), "ldap", permissions),
        ]
        groups.extend(
            _manifest_group(group_name(group), "ldap", permissions)
            for group in ldap.mirror_groups
        )
        groups.append(
            {
                "name": SERVICE_GROUP,
                "membership": "manifest",
                "members": [EVAL_IDENTITY.username],
                "permissions": _manifest_permissions(inputs, api_keys=True),
            }
        )
        identities: list[dict[str, object]] = []
        for machine in MACHINE_IDENTITIES:
            identity: dict[str, object] = {
                "username": machine.username,
                "email": machine.email,
                "role": machine.role,
            }
            if machine.groups:
                identity["groups"] = list(machine.groups)
            identities.append(identity)
        document: Mapping[str, Any] = {
            "groups": groups,
            "identities": identities,
            "functions": (
                [_legal_pipe_function(inputs), _legal_copy_function(inputs)] if api_enabled(inputs.no_gpu) else []
            ),
            "models": [] if inputs.no_gpu else [build(inputs) for build in _MODEL_RECORDS.values()],
        }
        return dump(document)


class ApiInstructionArtifact(Artifact):
    """Render General's text, owned by the API so its change recreates that service."""

    name = "api-instruction"
    relative_path = API_INSTRUCTION_PATH
    mode = 0o644
    owners = (API_SERVICE_NAME,)
    template_paths = (GENERAL_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        """Emit the instruction only where the API service runs."""

        return api_enabled(inputs.no_gpu)

    def emit(self, inputs: RenderInputs) -> str:
        """Emit General's rendered instruction for the mounted service file."""

        return general_instruction_text(inputs)
