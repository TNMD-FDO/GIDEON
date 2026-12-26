"""Pure Compose and Open WebUI artifacts for the standing CI sibling stack.

Four relays reach production's engine, corpus record, embedder, and reranker
on their networks. The reranker relay follows the profile's pin. The worker
and API mount the sibling's case-law store read-only and its upload store
read-write. Both corpus connections sign in to production's record as the
sibling reader, whose grants and row policies admit the public corpus alone.
Production's password for that role and its model-server keys are the only
files mounted from production's secrets directory; each service's own record
is the sibling's Postgres, under the sibling's own passwords. Its server
command carries only the two log settings, with archiving off and image-default
sizes.
"""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from gideon.host import secrets, weights
from gideon.host.cas import ROOT as CAS_ROOT
from gideon.host.models import GIGABYTE
from gideon.host.render import RenderInputs, relay
from gideon.host.render.api import (
    API_CORPUS_DATABASE_HOST_ENV,
    API_CORPUS_DATABASE_ROLE_ENV,
    API_CORPUS_PASSWORD_FILE_ENV,
    API_EMBED_URL_ENV,
    API_ENGINE_URL_ENV,
    API_RERANK_URL_ENV,
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_UPLOAD_STORE_ROOT_ENV,
    EXTRACTION_SECRET_NAME,
)
from gideon.host.render.compose import (
    NETWORK_NAME,
    container_name,
    integration_network_name,
    limited_services,
    network_name,
    secret_entries,
)
from gideon.host.render.courts import ApiCourtsArtifact
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.engine import (
    EMBED,
    EMBED_SECRET_NAME,
    ENGINE_PORT,
    ENGINE_SECRET_NAME,
    ENGINE_SERVICE_NAME,
    INTEGRATION_NETWORK_NAME,
    RERANK,
    RERANK_SECRET_NAME,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_MOUNT,
    OPENSEARCH_SECURITY_PATH,
    OPENSEARCH_SETTINGS_PATH,
)
from gideon.host.render.owui import (
    ApplyManifestArtifact,
    general_instruction_text,
    owui_env_file_text,
    owui_environment,
    owui_secret_environment,
)
from gideon.host.render.parse import (
    PARSE_CONTAINER_COUNT,
    PARSE_SPOOL_MOUNT,
    PARSE_SPOOL_ROOT,
    parse_service_names,
)
from gideon.host.render.pgbackrest import REPOSITORY_PASSPHRASE_NAME
from gideon.host.render.qdrant import (
    QDRANT_SECRET_NAME,
    QDRANT_STORAGE_MOUNT,
)
from gideon.host.render.searxng import SEARXNG_SECRET_NAME
from gideon.host.render.services import registry_target
from gideon.host.render.services.api import ApiService, api_service
from gideon.host.render.services.model_server import has_reranker
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.opensearch import OpensearchService, opensearch_service
from gideon.host.render.services.parse import ParseService
from gideon.host.render.services.postgres import PostgresService, postgres_argv
from gideon.host.render.services.qdrant import QdrantService
from gideon.host.render.services.worker import WorkerService
from gideon.host.render.stackroots import CI_ROOT, CI_STACK, PRODUCTION_STACK
from gideon.host.render.worker import (
    CORPUS_DATABASE_HOST_ENV,
    CORPUS_DATABASE_NAME_ENV,
    CORPUS_DATABASE_PORT_ENV,
    CORPUS_DATABASE_ROLE_ENV,
    CORPUS_PASSWORD_FILE_ENV,
    EMBED_URL_ENV,
    SERVING_CEILING_CHUNKS_ENV,
    UPLOAD_STORE_ROOT_ENV,
    WORK_ROOT,
    WORKER_DATABASE_NAME,
    WORKER_DATABASE_PORT,
)

CI_PROJECT: Final[str] = "gideon-ci"
# The stacks a run's turns drive, production first, the order --stack offers them in;
# here because the bare-host entry chain reads them for its parser.
STACKS: Final[tuple[str, str]] = (PRODUCTION_STACK, CI_STACK)
CI_WORK_ROOT: Final[str] = f"{CI_ROOT}/work"
CI_SPOOL_ROOT: Final[str] = f"{CI_ROOT}/{PARSE_SPOOL_ROOT.name}"
CI_CAS_ROOT: Final[str] = f"{CI_ROOT}/cas"
# Filled by index build caselaw --sample. Both the API and worker mount it
# read-only at CAS_ROOT, the store's container path.
CI_CASELAW_CAS_ROOT: Final[str] = f"{CI_ROOT}/caselaw-cas"
CI_SECRETS_DIR: Final[str] = f"{CI_ROOT}/secrets"
CI_CORPUS_SECRET_NAME: Final[str] = "postgres_corpus_password"
SIBLING_READER_ROLE: Final[str] = "gideon_ro_sibling"
SIBLING_READER_SECRET_NAME: Final[str] = "postgres_gideon_ro_sibling_password"
CI_PORT: Final[int] = 18100
CI_BASE_URL: Final[str] = f"http://127.0.0.1:{CI_PORT}"
# The sibling's four relays, with the reranker relay present under its pin.
RELAY_SERVICE_NAME: Final[str] = "engine-relay"
RECORD_RELAY_SERVICE_NAME: Final[str] = "record-relay"
EMBED_RELAY_SERVICE_NAME: Final[str] = "embed-relay"
RERANK_RELAY_SERVICE_NAME: Final[str] = "rerank-relay"
# The sibling has no recreate rule, only Compose's config diff at ``up -d``, so
# its API block carries digests of the mounted files the service reads at startup.
CI_INSTRUCTION_DIGEST_LABEL: Final[str] = "org.gideon.instruction-digest"
CI_COURTS_DIGEST_LABEL: Final[str] = "org.gideon.courts-digest"
# The sibling's Postgres ceiling in the memory table's unit, decimal gigabytes,
# sized as the table's rows are: the smallest whole gigabyte at least four times
# the service's working-set peak, floor 1. The peak is the maximum by Compose
# project and service of container_memory_working_set_bytes over fourteen days,
# read from the box's cAdvisor series through Prometheus on loopback port 9090:
# 67 MiB on 2026-09-23, so 1. Re-take it the same way; a rise past the box
# ledger's GIDEON line is a ledger change first. A constant, not a table row,
# because the table is held to production's services in both directions and
# the sibling runs on the build box alone.
CI_POSTGRES_MEMORY_GB: Final[int] = 1
# The sibling's Qdrant ceiling, sized as the Postgres one above: the smallest
# whole gigabyte at least four times the working-set peak, floor 1, the peak
# read the same way: 405 MiB on 2026-10-05, over an empty store through one
# smoke run, so 2; re-taken on 2026-10-14 over the eval sample generation's
# 26,114 points through two builds, a wipe and rebuild, and one smoke run,
# 512 MiB, four times 2.15 GB, so 3, which the next two rebuilds' 505 and
# 504 MiB hold. Re-take it when the sample grows. A constant for the Postgres
# one's reason.
# exempt: a measured starting value, corrected by the table's rule.
CI_QDRANT_MEMORY_GB: Final[int] = 3
# The sibling's OpenSearch ceiling. Its heap is half the limit and touched at
# start, so four-fold headroom applies to what it holds beside the heap: the
# smallest whole gigabyte whose non-heap half is at least four times the
# off-heap peak, floor 1, the off-heap peak being the working-set peak less
# the heap in force when it was read. The off-heap part grows with the heap
# (the collector's structures), so the rule is re-applied at each new figure
# until it holds. Read as the Postgres one's, over an empty index, on
# 2026-10-05: 1486 MiB through one smoke run under a 2 GB ceiling's 953 MiB
# heap, 534 MiB off-heap, so 5; 3005 MiB under 5 GB's 2384 MiB heap, 621 MiB
# off-heap, four times 2.61 GB, so 6; 3532 MiB under 6 GB's 2861 MiB heap,
# 671 MiB off-heap, four times 2.82 GB, which 6 holds. Re-taken on 2026-10-14
# over the eval sample generation's 26,114 chunks, each reading a build from a
# wiped sibling: 4048 MiB under 6 GB's 2861 MiB heap, 1187 MiB off-heap, four
# times 4.98 GB, so 10; 5621 MiB under 10 GB's 4768 MiB heap, 853 MiB
# off-heap, four times 3.58 GB, so 8; 4672 MiB under 8 GB's 3815 MiB heap,
# 857 MiB off-heap, four times 3.59 GB, which 8 holds. Re-take it when the
# sample grows. A constant for the Postgres one's reason.
# exempt: a measured starting value, corrected by the stated rule.
CI_OPENSEARCH_MEMORY_GB: Final[int] = 8
CI_QDRANT_DATA_ROOT: Final[str] = f"{CI_ROOT}/qdrant"
CI_OPENSEARCH_DATA_ROOT: Final[str] = f"{CI_ROOT}/opensearch-data"
CI_OPENSEARCH_RENDERED_DIR: Final[str] = f"{CI_ROOT}/opensearch"
# The sibling env file's reads on a GPU host with the directory off: what
# ``tools.cistack`` loads from the sibling's secrets directory, no supplied one.
CI_SECRET_NAMES: Final[tuple[str, ...]] = (
    "postgres_openwebui_password",
    "gideon_admin_password",
    API_SECRET_NAME,
    EXTRACTION_SECRET_NAME,
    QDRANT_SECRET_NAME,
)
# The sibling mints its own lexical-store password and transport pair, and all
# the role passwords for its own Postgres. The corpus mount uses the production
# file for the sibling reader so its connections can sign in to production.
# The model-server keys are skipped because the sibling mounts production's
# copies where the profile uses them. Grafana's password, SearXNG's key, and
# the repository passphrase are skipped because they have no sibling consumer.
CI_SKIPPED_SECRETS: Final[tuple[str, ...]] = (
    ENGINE_SECRET_NAME,
    EMBED_SECRET_NAME,
    RERANK_SECRET_NAME,
    "grafana_admin_password",
    SEARXNG_SECRET_NAME,
    REPOSITORY_PASSPHRASE_NAME,
)
# The sibling mints its own hook key; a fresh one reaches both of its consumers
# only when their containers are made again, which down and up do.
CI_EXTRACTION_KEY_FIX: Final[str] = (
    "Remove the empty file, then run sudo python3 -m tools.cistack down and "
    "sudo python3 -m tools.cistack up, which mints a new key for the sibling's "
    "hook and frontend."
)
CI_WIPE_PATHS: Final[tuple[str, ...]] = (
    f"{CI_ROOT}/postgres",
    f"{CI_ROOT}/openwebui",
    CI_WORK_ROOT,
    CI_SPOOL_ROOT,
    CI_CAS_ROOT,
    CI_CASELAW_CAS_ROOT,
    CI_QDRANT_DATA_ROOT,
    CI_OPENSEARCH_DATA_ROOT,
    CI_OPENSEARCH_RENDERED_DIR,
    f"{CI_ROOT}/open-webui",
    f"{CI_ROOT}/{API_SERVICE_NAME}",
    f"{CI_ROOT}/compose.yaml",
    f"{CI_SECRETS_DIR}/gideon_admin_api_key",
    f"{CI_SECRETS_DIR}/gideon_eval_api_key",
)


def ci_service_names() -> tuple[str, ...]:
    """Return every service name the CI document can contain, in document order."""

    return (
        PostgresService.name,
        OpenWebuiService.name,
        QdrantService.name,
        OpensearchService.name,
        API_SERVICE_NAME,
        WorkerService.name,
        *parse_service_names(),
        RELAY_SERVICE_NAME,
        RECORD_RELAY_SERVICE_NAME,
        EMBED_RELAY_SERVICE_NAME,
        RERANK_RELAY_SERVICE_NAME,
    )


def ci_relays(inputs: RenderInputs) -> tuple[relay.RelayRow, ...]:
    """Return the ordered relay table read by the document and tools.cistack."""

    internal_networks = (NETWORK_NAME, INTERNAL_NETWORK_NAME)
    rows: tuple[relay.RelayRow, ...] = (
        relay.RelayRow(
            RELAY_SERVICE_NAME, ENGINE_SERVICE_NAME,
            ENGINE_PORT, (NETWORK_NAME, INTEGRATION_NETWORK_NAME),
        ),
        relay.RelayRow(
            RECORD_RELAY_SERVICE_NAME, container_name(PostgresService.name),
            WORKER_DATABASE_PORT, internal_networks,
        ),
        relay.RelayRow(
            EMBED_RELAY_SERVICE_NAME, container_name(EMBED.service_name),
            EMBED.port, internal_networks,
        ),
    )
    if has_reranker(inputs.profile, no_gpu=inputs.no_gpu):
        rows += (
            relay.RelayRow(
                RERANK_RELAY_SERVICE_NAME, container_name(RERANK.service_name),
                RERANK.port, internal_networks,
            ),
        )
    return rows


def _relay_base_url() -> str:
    return f"http://{RELAY_SERVICE_NAME}:{ENGINE_PORT}/v1"


_PRODUCTION_SECRET_MOUNTS: Final = {
    ENGINE_SECRET_NAME: ENGINE_SECRET_NAME,
    EMBED_SECRET_NAME: EMBED_SECRET_NAME,
    RERANK_SECRET_NAME: RERANK_SECRET_NAME,
    CI_CORPUS_SECRET_NAME: SIBLING_READER_SECRET_NAME,
}


def ci_production_secret_files(inputs: RenderInputs) -> tuple[Path, ...]:
    """The production files mounted by the sibling's document under this profile."""

    return tuple(
        secrets.PRODUCTION_SECRETS_DIR / name
        for mount, name in _PRODUCTION_SECRET_MOUNTS.items()
        if mount != RERANK_SECRET_NAME or has_reranker(inputs.profile, no_gpu=inputs.no_gpu)
    )


def _ci_secret_file(name: str) -> str:
    if name in _PRODUCTION_SECRET_MOUNTS:
        return str(secrets.PRODUCTION_SECRETS_DIR / _PRODUCTION_SECRET_MOUNTS[name])
    return f"{CI_SECRETS_DIR}/{name}"


def ci_compose_document(inputs: RenderInputs) -> Mapping[str, object]:
    """Build the sibling's document from the service definitions, stating its differences.

    Each block is its definition's with only the keys the sibling changes
    replaced or dropped; nothing here touches the host. Postgres starts with
    the two log settings alone, without archiving or production's sizes.
    """

    target = registry_target(inputs, "CI Compose")
    memory_overrides = {
        PostgresService.name: CI_POSTGRES_MEMORY_GB * GIGABYTE,
        QdrantService.name: CI_QDRANT_MEMORY_GB * GIGABYTE,
        OpensearchService.name: CI_OPENSEARCH_MEMORY_GB * GIGABYTE,
    }

    postgres_definition = PostgresService()
    postgres = dict(postgres_definition.block(inputs, target))
    del postgres["env_file"]
    postgres["volumes"] = [f"{CI_ROOT}/postgres:/var/lib/postgresql"]
    postgres["networks"] = [NETWORK_NAME]
    postgres["command"] = postgres_argv(archive=False, sizes=False)

    open_webui_definition = OpenWebuiService()
    open_webui = dict(open_webui_definition.block(inputs, target))
    open_webui_env_file = open_webui["env_file"]
    assert isinstance(open_webui_env_file, list)
    open_webui["env_file"] = [
        {**entry, "path": "./open-webui/env"} for entry in open_webui_env_file
    ]
    open_webui["environment"] = owui_environment(
        inputs, search=False, directory=False, webui_url=CI_BASE_URL
    )
    open_webui["volumes"] = [f"{CI_ROOT}/openwebui:/app/backend/data"]
    open_webui["ports"] = [f"127.0.0.1:{CI_PORT}:8080"]

    qdrant_definition = QdrantService()
    qdrant = dict(qdrant_definition.block(inputs, target))
    qdrant["networks"] = [NETWORK_NAME]
    qdrant["volumes"] = [f"{CI_QDRANT_DATA_ROOT}:{QDRANT_STORAGE_MOUNT}"]

    opensearch = dict(
        opensearch_service(
            inputs, target, limit_bytes=memory_overrides[OpensearchService.name]
        )
    )
    opensearch["networks"] = [NETWORK_NAME]
    opensearch["volumes"] = [
        f"{CI_OPENSEARCH_DATA_ROOT}:{OPENSEARCH_DATA_MOUNT}",
        f"{CI_OPENSEARCH_RENDERED_DIR}/opensearch.yml:{OPENSEARCH_SETTINGS_PATH}:ro",
        f"{CI_OPENSEARCH_RENDERED_DIR}/security:{OPENSEARCH_SECURITY_PATH}:ro",
    ]

    relays = ci_relays(inputs)
    rerank_relay = next(
        (row for row in relays if row.service_name == RERANK_RELAY_SERVICE_NAME), None
    )
    embed_relay_url = f"http://{EMBED_RELAY_SERVICE_NAME}:{EMBED.port}"
    api = dict(api_service(inputs, target, rendered_root=CI_ROOT, store_writable=False))
    api_volumes = api["volumes"]
    assert isinstance(api_volumes, list)
    api["volumes"] = [
        f"{CI_CASELAW_CAS_ROOT}:{CAS_ROOT}:ro" if volume == f"{CAS_ROOT}:{CAS_ROOT}:ro" else volume
        for volume in api_volumes
    ] + [f"{CI_CAS_ROOT}:{CI_CAS_ROOT}"]
    api_labels = api["labels"]
    assert isinstance(api_labels, Mapping)
    api["labels"] = {
        **api_labels,
        CI_INSTRUCTION_DIGEST_LABEL: hashlib.sha256(
            ci_instruction(inputs).encode("utf-8")
        ).hexdigest(),
        CI_COURTS_DIGEST_LABEL: hashlib.sha256(
            ApiCourtsArtifact().emit(inputs).encode("utf-8")
        ).hexdigest(),
    }
    api_environment = api["environment"]
    assert isinstance(api_environment, Mapping)
    environment = {
        **api_environment,
        API_ENGINE_URL_ENV: _relay_base_url(),
        API_CORPUS_DATABASE_HOST_ENV: RECORD_RELAY_SERVICE_NAME,
        API_CORPUS_DATABASE_ROLE_ENV: SIBLING_READER_ROLE,
        API_CORPUS_PASSWORD_FILE_ENV: f"/run/secrets/{CI_CORPUS_SECRET_NAME}",
        API_UPLOAD_STORE_ROOT_ENV: CI_CAS_ROOT,
        API_EMBED_URL_ENV: embed_relay_url,
    }
    # The API builder includes the rerank pair and key mount under the same
    # profile pin as the relay. The sibling points the URL at that relay.
    if rerank_relay is not None:
        environment[API_RERANK_URL_ENV] = (
            f"http://{rerank_relay.service_name}:{rerank_relay.target_port}"
        )
    api["environment"] = environment
    api_secrets = api["secrets"]
    assert isinstance(api_secrets, list)
    api["secrets"] = [*api_secrets, CI_CORPUS_SECRET_NAME]
    api["depends_on"] = {
        "postgres": {"condition": "service_healthy"},
        RELAY_SERVICE_NAME: {"condition": "service_started"},
    }

    worker_definition = WorkerService()
    worker = dict(worker_definition.block(inputs, target))
    worker_volumes = worker["volumes"]
    assert isinstance(worker_volumes, list)
    worker["volumes"] = [
        *(volume for volume in worker_volumes if volume.startswith(f"{inputs.checkout}/")),
        f"{CI_CASELAW_CAS_ROOT}:{CAS_ROOT}:ro",
        f"{CI_WORK_ROOT}:{WORK_ROOT}",
        f"{CI_SPOOL_ROOT}:{PARSE_SPOOL_ROOT}",
        f"{CI_CAS_ROOT}:{CI_CAS_ROOT}",
        f"{weights.MODELS_ROOT}:{weights.MODELS_ROOT}:ro",
    ]
    worker_environment = worker["environment"]
    assert isinstance(worker_environment, Mapping)
    worker["environment"] = {
        **{key: value for key, value in worker_environment.items()
           if key not in {"HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}},
        CORPUS_DATABASE_HOST_ENV: RECORD_RELAY_SERVICE_NAME,
        CORPUS_DATABASE_PORT_ENV: str(WORKER_DATABASE_PORT),
        CORPUS_DATABASE_NAME_ENV: WORKER_DATABASE_NAME,
        CORPUS_DATABASE_ROLE_ENV: SIBLING_READER_ROLE,
        CORPUS_PASSWORD_FILE_ENV: f"/run/secrets/{CI_CORPUS_SECRET_NAME}",
        EMBED_URL_ENV: embed_relay_url,
        UPLOAD_STORE_ROOT_ENV: CI_CAS_ROOT,
        SERVING_CEILING_CHUNKS_ENV: str(
            memory_overrides[QdrantService.name] // inputs.profile.chunk_guards.resident_bytes_per_chunk
        ),
    }
    worker_secrets = worker["secrets"]
    assert isinstance(worker_secrets, list)
    worker["secrets"] = [*worker_secrets, CI_CORPUS_SECRET_NAME]
    worker["networks"] = [NETWORK_NAME]

    parse_blocks: list[tuple[ParseService, Mapping[str, object]]] = []
    for position in range(1, PARSE_CONTAINER_COUNT + 1):
        definition = ParseService(position)
        block = dict(definition.block(inputs, target))
        volumes = block["volumes"]
        assert isinstance(volumes, list)
        block["volumes"] = [
            f"{CI_SPOOL_ROOT}/{definition.spool.name}:{PARSE_SPOOL_MOUNT}"
            if volume == f"{definition.spool}:{PARSE_SPOOL_MOUNT}" else volume
            for volume in volumes
        ]
        parse_blocks.append((definition, block))

    services = limited_services(
        inputs.profile,
        (
            (postgres_definition, postgres),
            (open_webui_definition, open_webui),
            (qdrant_definition, qdrant),
            (OpensearchService(), opensearch),
            (ApiService(), api),
            (worker_definition, worker),
            *parse_blocks,
        ),
        overrides=memory_overrides,
    )
    services.update(
        relay.relay_service(inputs, target, row.service_name, row.target_host, row.target_port, row.networks)
        for row in relays
    )

    return {
        "name": CI_PROJECT,
        "services": services,
        "networks": {
            NETWORK_NAME: {},
            INTEGRATION_NETWORK_NAME: {
                "external": True,
                "name": integration_network_name(),
            },
            INTERNAL_NETWORK_NAME: {
                "external": True,
                "name": network_name(INTERNAL_NETWORK_NAME),
            },
        },
        "secrets": secret_entries(services, _ci_secret_file),
    }


def ci_env_file(inputs: RenderInputs) -> str:
    """Render the sibling's Open WebUI env file without directory settings."""

    return owui_env_file_text(
        owui_secret_environment(inputs, directory=False, empty_key_fix=CI_EXTRACTION_KEY_FIX)
    )


def ci_instruction(inputs: RenderInputs) -> str:
    """Render the instruction mounted by the sibling API service."""

    return general_instruction_text(inputs)


def ci_manifest(inputs: RenderInputs) -> str:
    """Render the sibling's desired Open WebUI state."""

    return ApplyManifestArtifact().emit(inputs)
