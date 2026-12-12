"""Pure Compose document rendering for the throwaway backup drill project.

The blocks are the service definitions' with the drill's differences stated.
"""

from collections.abc import Mapping
from typing import Final

from gideon.host.images import parse_registry
from gideon.host.render import RenderInputs, relay
from gideon.host.render.api import (
    API_EMBED_URL_ENV,
    API_ENGINE_URL_ENV,
    API_RERANK_URL_ENV,
)
from gideon.host.render.compose import (
    INTERNAL_NETWORK_NAME,
    NETWORK_NAME,
    container_name,
    integration_network_name,
    memory_limit_bytes,
    mounted_secret_names,
    network_name,
    with_memory_limit,
)
from gideon.host.render.engine import (
    EMBED,
    ENGINE_PORT,
    ENGINE_SERVICE_NAME,
    INTEGRATION_NETWORK_NAME,
    RERANK,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_MOUNT,
    OPENSEARCH_SNAPSHOTS_MOUNT,
)
from gideon.host.render.owui import owui_environment
from gideon.host.render.pgbackrest import (
    PG_BACKREST_CONF_PATH,
    REPOSITORY_PATH,
)
from gideon.host.render.qdrant import QDRANT_SNAPSHOTS_MOUNT, QDRANT_STORAGE_MOUNT
from gideon.host.render.services.api import ApiService, api_service
from gideon.host.render.services.model_server import has_reranker
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.opensearch import OpensearchService, opensearch_service
from gideon.host.render.services.postgres import PostgresService, postgres_argv
from gideon.host.render.services.qdrant import QdrantService

DRILL_PROJECT: Final = "gideon-drill"
DRILL_STACK: Final = "drill"
DRILL_ROOT: Final = "/data/drill"
DRILL_PORT: Final = 18090
DRILL_QDRANT_DATA_ROOT: Final = f"{DRILL_ROOT}/qdrant"
DRILL_QDRANT_SNAPSHOTS_ROOT: Final = f"{DRILL_ROOT}/qdrant-snapshots"
DRILL_OPENSEARCH_DATA_ROOT: Final = f"{DRILL_ROOT}/opensearch"
DRILL_OPENSEARCH_SNAPSHOTS_ROOT: Final = f"{DRILL_ROOT}/opensearch-snapshots"
DRILL_ENGINE_RELAY_SERVICE_NAME: Final = "drill-engine-relay"
DRILL_EMBED_RELAY_SERVICE_NAME: Final = "drill-embed-relay"
DRILL_RERANK_RELAY_SERVICE_NAME: Final = "drill-rerank-relay"


def drill_service_names() -> tuple[str, ...]:
    """Return every service name the drill document can contain, in document order."""

    return (
        PostgresService.name,
        OpenWebuiService.name,
        QdrantService.name,
        OpensearchService.name,
        ApiService.name,
        DRILL_ENGINE_RELAY_SERVICE_NAME,
        DRILL_EMBED_RELAY_SERVICE_NAME,
        DRILL_RERANK_RELAY_SERVICE_NAME,
    )


def drill_relays(inputs: RenderInputs) -> tuple[relay.RelayRow, ...]:
    """Return the drill's ordered relays to the production model servers."""

    if inputs.no_gpu:
        return ()
    internal_networks = (NETWORK_NAME, INTERNAL_NETWORK_NAME)
    rows = (
        relay.RelayRow(
            DRILL_ENGINE_RELAY_SERVICE_NAME, ENGINE_SERVICE_NAME,
            ENGINE_PORT, (NETWORK_NAME, INTEGRATION_NETWORK_NAME),
        ),
        relay.RelayRow(
            DRILL_EMBED_RELAY_SERVICE_NAME, container_name(EMBED.service_name),
            EMBED.port, internal_networks,
        ),
    )
    if has_reranker(inputs.profile, no_gpu=inputs.no_gpu):
        return (*rows, relay.RelayRow(
            DRILL_RERANK_RELAY_SERVICE_NAME, container_name(RERANK.service_name),
            RERANK.port, internal_networks,
        ))
    return rows


def _drill_sources(volumes: object, sources: Mapping[str, str]) -> list[str]:
    """Swap the host source of each volume mounted at a named target, in order."""

    assert isinstance(volumes, list)
    swapped: list[str] = []
    replaced: set[str] = set()
    for volume in volumes:
        _, separator, mount = str(volume).partition(":")
        mount_target = mount.split(":", 1)[0]
        if separator and mount_target in sources:
            swapped.append(f"{sources[mount_target]}:{mount}")
            replaced.add(mount_target)
        else:
            swapped.append(str(volume))
    if replaced != set(sources):
        raise ValueError(f"drill volumes lack mount(s): {', '.join(sorted(set(sources) - replaced))}")
    return swapped


def drill_compose_document(inputs: RenderInputs) -> Mapping[str, object]:
    """Build the isolated drill Compose document without host I/O."""

    target = parse_registry(inputs.site.registry)
    if target is None:
        raise ValueError(
            "Cannot render drill Compose: the registry key is not usable. "
            "Correct registry in /etc/gideon/site.yaml, then re-run render."
        )

    postgres = dict(PostgresService().block(inputs, target))
    postgres["volumes"] = [
        f"{DRILL_ROOT}/postgres:/var/lib/postgresql",
        f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro",
        f"/etc/gideon/rendered/postgres/pgbackrest.conf:{PG_BACKREST_CONF_PATH}:ro",
    ]
    postgres["networks"] = [NETWORK_NAME]
    postgres["command"] = postgres_argv(archive=False)

    open_webui = dict(OpenWebuiService().block(inputs, target))
    open_webui["environment"] = owui_environment(
        inputs, engine=False, store=False, webui_url=f"http://127.0.0.1:{DRILL_PORT}"
    )
    open_webui["volumes"] = [
        f"{DRILL_ROOT}/openwebui:/app/backend/data",
        "/etc/gideon/ca.pem:/etc/gideon/ca.pem:ro",
    ]
    open_webui["ports"] = [f"127.0.0.1:{DRILL_PORT}:8080"]

    services: dict[str, object] = {
        PostgresService.name: with_memory_limit(
            postgres,
            memory_limit_bytes(inputs.profile, PostgresService.name),
            swap=PostgresService.swap,
        ),
        OpenWebuiService.name: with_memory_limit(
            open_webui,
            memory_limit_bytes(inputs.profile, OpenWebuiService.name),
            swap=OpenWebuiService.swap,
        ),
    }
    networks: dict[str, object] = {NETWORK_NAME: {}}

    if not inputs.no_gpu:
        qdrant = dict(QdrantService().block(inputs, target))
        qdrant["networks"] = [NETWORK_NAME]
        qdrant["volumes"] = _drill_sources(
            qdrant["volumes"],
            {
                QDRANT_STORAGE_MOUNT: DRILL_QDRANT_DATA_ROOT,
                QDRANT_SNAPSHOTS_MOUNT: DRILL_QDRANT_SNAPSHOTS_ROOT,
            },
        )

        # Production's rendered settings and security files stay mounted:
        # the drill's store carries production's secrets.
        opensearch = dict(opensearch_service(inputs, target))
        opensearch["networks"] = [NETWORK_NAME]
        opensearch["volumes"] = _drill_sources(
            opensearch["volumes"],
            {
                OPENSEARCH_DATA_MOUNT: DRILL_OPENSEARCH_DATA_ROOT,
                OPENSEARCH_SNAPSHOTS_MOUNT: DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
            },
        )

        api = dict(api_service(inputs, target))
        api["networks"] = [NETWORK_NAME]
        api_environment = api["environment"]
        assert isinstance(api_environment, Mapping)
        environment = {
            **api_environment,
            API_ENGINE_URL_ENV: f"http://{DRILL_ENGINE_RELAY_SERVICE_NAME}:{ENGINE_PORT}/v1",
            API_EMBED_URL_ENV: f"http://{DRILL_EMBED_RELAY_SERVICE_NAME}:{EMBED.port}",
        }
        if API_RERANK_URL_ENV in environment:
            environment[API_RERANK_URL_ENV] = f"http://{DRILL_RERANK_RELAY_SERVICE_NAME}:{RERANK.port}"
        api["environment"] = environment

        for definition, block in (
            (QdrantService, qdrant), (OpensearchService, opensearch), (ApiService, api),
        ):
            services[definition.name] = with_memory_limit(
                block,
                memory_limit_bytes(inputs.profile, definition.name),
                swap=definition.swap,
            )
        services.update(
            relay.relay_service(inputs, target, row.service_name, row.target_host, row.target_port, row.networks)
            for row in drill_relays(inputs)
        )
        networks.update({
            INTEGRATION_NETWORK_NAME: {
                "external": True,
                "name": integration_network_name(),
            },
            INTERNAL_NETWORK_NAME: {
                "external": True,
                "name": network_name(INTERNAL_NETWORK_NAME),
            },
        })

    secrets = {
        name: {"file": f"/etc/gideon/secrets/{name}"}
        for name in mounted_secret_names(services)
    }

    return {
        "name": DRILL_PROJECT,
        "services": services,
        "networks": networks,
        "secrets": secrets,
    }
