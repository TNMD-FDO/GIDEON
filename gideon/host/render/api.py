"""The ``gideon-api`` service's identity as its clients see it.

The Compose block in ``render/services/api.py``, the scrape jobs in
``render/prometheus.py``, and the probe rule in ``render/grafana.py`` share
these names, as ``render/engine.py`` holds the engine's, so neither observer
imports the document builder. The service listens on the engine's port number
and the frontend's connection names the service by hostname alone.
The API Compose block reads three forwarded header names: the email for the
source word, the chat id for both rows, and the user id for the search turn row.
It is the one rendered artifact that reads forwarded header names.
General's instruction reaches the container as a rendered file at a fixed
mount. The sibling uses the shared environment names to route requests
through its relays.
"""

from typing import Final

from gideon.host.courts import CourtMap
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.site import Jurisdiction

API_SERVICE_NAME: Final[str] = "gideon-api"
API_IMAGE_NAME: Final[str] = "gideon"
API_SECRET_NAME: Final[str] = "gideon_api_key"
EXTRACTION_SECRET_NAME: Final[str] = "owui_extraction_key"
# E75 starting value in the frontend's megabyte unit (1,048,576 bytes).
# test_render_api.py holds it equal in bytes to SIZE_LIMIT_BYTES.
EXTRACTION_SIZE_LIMIT_MB: Final[int] = 200
UPLOAD_ROLE: Final[str] = "gideon_upload"
UPLOAD_SECRET_NAME: Final[str] = "postgres_gideon_upload_password"
API_EXTRACTION_KEY_FILE_ENV: Final[str] = "GIDEON_API_EXTRACTION_KEY_FILE"
API_UPLOAD_DATABASE_HOST_ENV: Final[str] = "GIDEON_API_UPLOAD_DB_HOST"
API_UPLOAD_DATABASE_PORT_ENV: Final[str] = "GIDEON_API_UPLOAD_DB_PORT"
API_UPLOAD_DATABASE_NAME_ENV: Final[str] = "GIDEON_API_UPLOAD_DB_NAME"
API_UPLOAD_DATABASE_ROLE_ENV: Final[str] = "GIDEON_API_UPLOAD_DB_ROLE"
API_UPLOAD_PASSWORD_FILE_ENV: Final[str] = "GIDEON_API_UPLOAD_PASSWORD_FILE"
API_UPLOAD_STORE_ROOT_ENV: Final[str] = "GIDEON_API_UPLOAD_STORE_ROOT"
TURN_READER_ROLE: Final[str] = "gideon_ro_turn"
TURN_READER_SECRET_NAME: Final[str] = "postgres_gideon_ro_turn_password"
API_CORPUS_DATABASE_HOST_ENV: Final[str] = "GIDEON_API_CORPUS_DB_HOST"
API_CORPUS_DATABASE_ROLE_ENV: Final[str] = "GIDEON_API_CORPUS_DB_ROLE"
API_CORPUS_PASSWORD_FILE_ENV: Final[str] = "GIDEON_API_CORPUS_PASSWORD_FILE"
API_ENGINE_URL_ENV: Final[str] = "GIDEON_ENGINE_URL"
API_EMBED_URL_ENV: Final[str] = "GIDEON_API_EMBED_URL"
API_EMBED_MODEL_ENV: Final[str] = "GIDEON_API_EMBED_MODEL"
API_EMBED_REPOSITORY_ENV: Final[str] = "GIDEON_API_EMBED_REPOSITORY"
API_EMBED_SPACE_ENV: Final[str] = "GIDEON_API_EMBED_SPACE"
API_EMBED_DIMENSIONS_ENV: Final[str] = "GIDEON_API_EMBED_DIMENSIONS"
API_COURTS_SCOTUS_ENV: Final[str] = "GIDEON_API_COURTS_SCOTUS"
API_COURTS_CIRCUIT_ENV: Final[str] = "GIDEON_API_COURTS_CIRCUIT"
API_COURTS_DISTRICTS_ENV: Final[str] = "GIDEON_API_COURTS_DISTRICTS"
API_COURTS_STATES_ENV: Final[str] = "GIDEON_API_COURTS_STATES"
API_RERANK_URL_ENV: Final[str] = "GIDEON_API_RERANK_URL"
API_RERANK_KEY_FILE_ENV: Final[str] = "GIDEON_API_RERANK_KEY_FILE"
API_JOB_NAME: Final[str] = "api"
API_HEALTH_PATH: Final[str] = "/health"
API_METRICS_JOB_NAME: Final[str] = "api-metrics"
API_METRICS_PATH: Final[str] = "/metrics"
API_USER_NAME_HEADER: Final[str] = "X-OpenWebUI-User-Name"
API_USER_EMAIL_HEADER: Final[str] = "X-OpenWebUI-User-Email"
API_USER_ROLE_HEADER: Final[str] = "X-OpenWebUI-User-Role"
API_USER_ID_HEADER: Final[str] = "X-OpenWebUI-User-Id"
API_SOURCE_HEADER: Final[str] = API_USER_EMAIL_HEADER
API_CHAT_HEADER: Final[str] = "X-OpenWebUI-Chat-Id"
API_MOUNT_TARGET: Final[str] = "/opt/gideon-src/gideon"
API_WORKING_DIRECTORY: Final[str] = "/opt/gideon-src"
API_INSTRUCTION_PATH: Final[str] = "gideon-api/instruction.txt"
API_INSTRUCTION_MOUNT: Final[str] = "/etc/gideon/instruction.txt"
API_COURTS_PATH: Final[str] = "gideon-api/courts.json"
API_COURTS_MOUNT: Final[str] = "/etc/gideon/courts.json"
API_COURTS_FILE_ENV: Final[str] = "GIDEON_API_COURTS_FILE"

# The host renders before the service dependencies are installed. The two sides
# share the path grammar and the refusal policy through the render checks.
OPINION_INGRESS_PREFIX: Final = "/o/"
OPINION_PATH_PATTERN: Final = OPINION_INGRESS_PREFIX + "([0-9a-f]{64})(/text)?"
OPINION_POLICY_HEADERS: Final = {
    "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
# The ingress answers alone while the API is unreachable, so it restates the service's own unavailable words.
OPINION_UNAVAILABLE_TEXT: Final = "Opinion temporarily unavailable. Try opening the opinion again in a few minutes."


def opinion_ingress_matcher() -> str:
    """Match the original request target because decoding or cleaning can hide typed path text."""
    return f"vars_regexp {{http.request.orig_uri}} ^{OPINION_PATH_PATTERN}([?].*)?$"


def opinion_upstream_address() -> str:
    """Return the opinion reader's Compose address for the HTTPS proxy."""
    return f"{API_SERVICE_NAME}:{ENGINE_PORT}"


def api_base_url() -> str:
    """Return the API's OpenAI-compatible base URL."""

    return f"http://{API_SERVICE_NAME}:{ENGINE_PORT}/v1"


def extraction_base_url() -> str:
    """Return the hook's base URL, to which the frontend appends /process."""

    return f"http://{API_SERVICE_NAME}:{ENGINE_PORT}"


def api_health_url() -> str:
    """Return the API's Compose-network health endpoint."""

    return f"http://{API_SERVICE_NAME}:{ENGINE_PORT}{API_HEALTH_PATH}"


def api_metrics_target() -> str:
    """Return the metrics listener as a Compose host and port."""

    return f"{API_SERVICE_NAME}:{ENGINE_PORT}"


def api_enabled(no_gpu: bool) -> bool:
    """Return whether the API belongs in this host's rendered stack."""

    return not no_gpu


def jurisdiction_environment(jurisdiction: Jurisdiction, court_map: CourtMap) -> dict[str, str]:
    """Resolve the site's court groups for the API service environment."""

    state_courts: set[str] = set()
    for leaf, identifiers, level in (
        ("jurisdiction.circuit", (jurisdiction.circuit,), "circuit"),
        ("jurisdiction.districts", jurisdiction.districts, "district"),
        ("jurisdiction.states", jurisdiction.states, "state_supreme"),
    ):
        for identifier in identifiers:
            court = court_map.court(identifier)
            if court is None:
                raise ValueError(
                    f"{leaf} court {identifier!r} is absent from courts.yaml. "
                    f"Correct {leaf}, then re-run preflight."
                )
            if court.level != level:
                raise ValueError(
                    f"{leaf} court {identifier!r} has level {court.level!r}, expected {level!r}. "
                    f"Correct {leaf}, then re-run preflight."
                )
            if level == "state_supreme" and court.state is not None:
                state_courts.update(court_map.appellate_courts(court.state))
    return {
        API_COURTS_SCOTUS_ENV: ",".join(court_map.ids_at_level("scotus")),
        API_COURTS_CIRCUIT_ENV: jurisdiction.circuit,
        API_COURTS_DISTRICTS_ENV: ",".join(sorted(set(jurisdiction.districts))),
        API_COURTS_STATES_ENV: ",".join(sorted(state_courts)),
    }
