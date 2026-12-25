"""Compose definition for the queue worker."""

from collections.abc import Mapping
from typing import Final

from gideon.host import weights
from gideon.host.cas import ROOT as CAS_ROOT
from gideon.host.images import RegistryTarget, reference
from gideon.host.index import header
from gideon.host.render import RenderInputs
from gideon.host.render.api import (
    API_IMAGE_NAME,
    API_MOUNT_TARGET,
    API_WORKING_DIRECTORY,
)
from gideon.host.render.egress import INTERNAL_NETWORK_NAME, egress_proxy_url
from gideon.host.render.engine import EMBED, EMBED_SECRET_NAME
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_REST_PORT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_USER,
)
from gideon.host.render.parse import (
    PARSE_CLIENT_DIRECTORY,
    PARSE_SOCKET_NAME,
    PARSE_SPOOL_ROOT,
    parse_spool_paths,
)
from gideon.host.render.qdrant import QDRANT_SECRET_NAME, qdrant_rest_url
from gideon.host.render.services import (
    ServiceDefinition,
    image_pin,
    internal_members,
    source_digest,
)
from gideon.host.render.worker import (
    CONCURRENCY_ENV,
    CORPUS_DATABASE_HOST_ENV,
    CORPUS_DATABASE_NAME_ENV,
    CORPUS_DATABASE_PORT_ENV,
    CORPUS_DATABASE_ROLE_ENV,
    CORPUS_PASSWORD_FILE_ENV,
    DATABASE_HOST_ENV,
    DATABASE_NAME_ENV,
    DATABASE_PORT_ENV,
    DATABASE_ROLE_ENV,
    EMBED_DIMENSIONS_ENV,
    EMBED_KEY_FILE_ENV,
    EMBED_MODEL_ENV,
    EMBED_SPACE_ENV,
    EMBED_URL_ENV,
    OPENSEARCH_PASSWORD_FILE_ENV,
    OPENSEARCH_URL_ENV,
    OPENSEARCH_USER_ENV,
    PARSE_CLIENT_DIRECTORY_ENV,
    PARSE_SOCKETS_ENV,
    PASSWORD_FILE_ENV,
    QDRANT_KEY_FILE_ENV,
    QDRANT_URL_ENV,
    READER_DATABASE_HOST_ENV,
    READER_DATABASE_NAME,
    READER_DATABASE_NAME_ENV,
    READER_DATABASE_PORT_ENV,
    READER_DATABASE_ROLE_ENV,
    READER_PASSWORD_FILE_ENV,
    READER_ROLE,
    READER_SECRET_NAME,
    SERVING_CEILING_CHUNKS_ENV,
    SNAPSHOTS_ROOT,
    UPLOAD_STORE_ROOT_ENV,
    WORK_ROOT,
    WORKER_CONCURRENCY,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
    WORKER_DATABASE_PORT,
    WORKER_ROLE,
    WORKER_SECRET_NAME,
    WORKER_SERVICE_NAME,
)

WORKER_SOURCES_DIGEST_LABEL: Final = "org.gideon.worker-sources-digest"

# exempt: these bounds allow a database round trip before the next probe.
WORKER_HEALTHCHECK: Final[Mapping[str, object]] = {
    "test": ["CMD", "python", "-m", "gideon.worker.health"],
    "interval": "30s",
    "timeout": "10s",
    "retries": 3,
    "start_period": "30s",
}


def _no_proxy_hosts(inputs: RenderInputs) -> tuple[str, ...]:
    """Return the host's rendered internal peers in document order."""

    return tuple(name for name in internal_members(inputs) if name != WORKER_SERVICE_NAME)


class WorkerService(ServiceDefinition):
    """The queue worker writes snapshots, staged files, and stored objects."""

    name = WORKER_SERVICE_NAME
    internal = True
    sources = (
        "gideon/worker", "gideon/parse", "gideon/host/cas.py", "gideon/host/sysio.py",
        "gideon/host/report.py", "gideon/casecite", "gideon/extraction",
        "gideon/host/index/sample.py", "gideon/host/index/header.py",
        "gideon/host/index/matterslayout.py",
        "gideon/host/owuitables.py", "gideon/host/owuifeedbackshapes.py",
    )

    def block(
        self, inputs: RenderInputs, target: RegistryTarget
    ) -> Mapping[str, object]:
        if not inputs.checkout:
            raise ValueError(
                "Render input checkout is empty; the worker needs the release "
                "checkout's absolute path. Re-run render with a checkout."
            )
        space = inputs.profile.embedding_space
        embed = inputs.profile.model(EMBED.role)
        embed_environment = {}
        if space is not None and embed is not None:
            embed_environment = {
                EMBED_MODEL_ENV: embed.serve.served_name,
                EMBED_SPACE_ENV: header.embedding_space(space.id, header.RELEASE_HEADER),
                EMBED_DIMENSIONS_ENV: str(space.dimensions),
            }
        return {
            "image": reference(target, image_pin(inputs, API_IMAGE_NAME)),
            "restart": "unless-stopped",
            "command": ["python", "-m", "gideon.worker"],
            "working_dir": API_WORKING_DIRECTORY,
            "volumes": [
                f"{inputs.checkout}/gideon:{API_MOUNT_TARGET}:ro",
                f"{SNAPSHOTS_ROOT}:{SNAPSHOTS_ROOT}",
                f"{WORK_ROOT}:{WORK_ROOT}",
                f"{CAS_ROOT}:{CAS_ROOT}",
                f"{weights.MODELS_ROOT}:{weights.MODELS_ROOT}:ro",
                f"{PARSE_SPOOL_ROOT}:{PARSE_SPOOL_ROOT}",
            ],
            "read_only": True,
            "group_add": [str(inputs.facts.service_gid)],
            "secrets": [
                WORKER_SECRET_NAME, OPENSEARCH_PASSWORD_SECRET_NAME,
                QDRANT_SECRET_NAME, EMBED_SECRET_NAME, READER_SECRET_NAME,
            ],
            "environment": {
                DATABASE_HOST_ENV: WORKER_DATABASE_HOST,
                DATABASE_PORT_ENV: str(WORKER_DATABASE_PORT),
                DATABASE_NAME_ENV: WORKER_DATABASE_NAME,
                DATABASE_ROLE_ENV: WORKER_ROLE,
                PASSWORD_FILE_ENV: f"/run/secrets/{WORKER_SECRET_NAME}",
                CORPUS_DATABASE_HOST_ENV: WORKER_DATABASE_HOST,
                CORPUS_DATABASE_PORT_ENV: str(WORKER_DATABASE_PORT),
                CORPUS_DATABASE_NAME_ENV: WORKER_DATABASE_NAME,
                CORPUS_DATABASE_ROLE_ENV: WORKER_ROLE,
                CORPUS_PASSWORD_FILE_ENV: f"/run/secrets/{WORKER_SECRET_NAME}",
                READER_DATABASE_HOST_ENV: WORKER_DATABASE_HOST,
                READER_DATABASE_PORT_ENV: str(WORKER_DATABASE_PORT),
                READER_DATABASE_NAME_ENV: READER_DATABASE_NAME,
                READER_DATABASE_ROLE_ENV: READER_ROLE,
                READER_PASSWORD_FILE_ENV: f"/run/secrets/{READER_SECRET_NAME}",
                CONCURRENCY_ENV: str(WORKER_CONCURRENCY),
                UPLOAD_STORE_ROOT_ENV: str(CAS_ROOT),
                OPENSEARCH_URL_ENV: f"http://{OPENSEARCH_SERVICE_NAME}:{OPENSEARCH_REST_PORT}",
                OPENSEARCH_USER_ENV: OPENSEARCH_USER,
                OPENSEARCH_PASSWORD_FILE_ENV: f"/run/secrets/{OPENSEARCH_PASSWORD_SECRET_NAME}",
                QDRANT_URL_ENV: qdrant_rest_url(),
                QDRANT_KEY_FILE_ENV: f"/run/secrets/{QDRANT_SECRET_NAME}",
                SERVING_CEILING_CHUNKS_ENV: str(inputs.profile.chunk_guards.serving_ceiling_chunks),
                EMBED_URL_ENV: f"http://{EMBED.service_name}:{EMBED.port}",
                EMBED_KEY_FILE_ENV: f"/run/secrets/{EMBED_SECRET_NAME}",
                **embed_environment,
                PARSE_SOCKETS_ENV: ",".join(str(path / PARSE_SOCKET_NAME) for path in parse_spool_paths()),
                PARSE_CLIENT_DIRECTORY_ENV: str(PARSE_CLIENT_DIRECTORY),
                "HTTPS_PROXY": egress_proxy_url(),
                "HTTP_PROXY": egress_proxy_url(),
                "NO_PROXY": ",".join(_no_proxy_hosts(inputs)),
                "TZ": inputs.site.office.timezone,
            },
            "labels": {
                WORKER_SOURCES_DIGEST_LABEL: source_digest(inputs, self.name)
            },
            # exempt: above an idle worker's few seconds to unregister, below the
            # thirty-second stall window, so a job outliving a stop dies with its
            # process before another worker could read its silence as a stall.
            "stop_grace_period": "20s",
            "healthcheck": dict(WORKER_HEALTHCHECK),
            "networks": [INTERNAL_NETWORK_NAME],
        }
