"""Compose rendering contracts for the backup drill project."""

import unittest
from collections.abc import Mapping
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from test_render import FIXTURE_CASES, DirHost, inputs, trial_inputs
from test_render_ci import RelaySocket

from gideon.host import nogpu
from gideon.host.cas import ROOT as CAS_ROOT
from gideon.host.images import parse_registry
from gideon.host.models import GIGABYTE
from gideon.host.render.api import (
    API_EMBED_URL_ENV,
    API_ENGINE_URL_ENV,
    API_RERANK_URL_ENV,
)
from gideon.host.render.compose import (
    NETWORK_NAME,
    SWAP_CEILING_BYTES,
    container_name,
    network_name,
)
from gideon.host.render.drill import (
    DRILL_EMBED_RELAY_SERVICE_NAME,
    DRILL_ENGINE_RELAY_SERVICE_NAME,
    DRILL_PROJECT,
    DRILL_PROTECTED_ROOT,
    DRILL_RERANK_RELAY_SERVICE_NAME,
    DRILL_ROOT,
    drill_compose_document,
    drill_relays,
    drill_service_names,
)
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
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
from gideon.host.render.pgbackrest import REPOSITORY_PATH
from gideon.host.render.qdrant import QDRANT_SNAPSHOTS_MOUNT, QDRANT_STORAGE_MOUNT
from gideon.host.render.relay import (
    RELAY_CONTAINER_PATH,
    RELAY_MEMORY_LIMIT,
    RELAY_SOURCE,
    RelayRow,
)
from gideon.host.render.services.api import ApiService
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.opensearch import OpensearchService
from gideon.host.render.services.postgres import (
    POSTGRES_LOG_SETTINGS,
    POSTGRES_SERVER_SETTINGS,
    PostgresService,
)
from gideon.host.render.services.qdrant import QdrantService
from gideon.host.render.yamlout import dump


def _production_secrets(services: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    return {
        name: {"file": f"/etc/gideon/secrets/{name}"}
        for block in services.values()
        for name in cast(list[str], block.get("secrets", []))
    }


class Compose(unittest.TestCase):
    def test_repository_source_moves_only_the_host_half_of_the_read_only_mount(self) -> None:
        base = inputs()
        self.assertEqual(DRILL_PROTECTED_ROOT, f"{DRILL_ROOT}/protected")
        source = f"{DRILL_PROTECTED_ROOT}/fictitious-repository"
        default = dump(drill_compose_document(base))
        self.assertEqual(default, dump(drill_compose_document(base, repository_source=REPOSITORY_PATH)))
        mount = f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro"
        self.assertEqual(default.count(mount), 1)
        self.assertEqual(
            dump(drill_compose_document(base, repository_source=source)),
            default.replace(mount, f"{source}:{REPOSITORY_PATH}:ro"),
        )

    def test_postgres_inherits_env_file_and_mounts_repository_read_only(self) -> None:
        for fixture, site_path, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(fixture=fixture):
                base = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                target = parse_registry(base.site.registry)
                assert target is not None
                production = PostgresService().block(base, target)
                services = cast(Mapping[str, Mapping[str, object]], drill_compose_document(base)["services"])
                postgres = services[PostgresService.name]
                self.assertEqual(postgres["env_file"], production["env_file"])
                self.assertIn(f"{REPOSITORY_PATH}:{REPOSITORY_PATH}:ro", cast(list[str], postgres["volumes"]))

    def test_service_names_cover_the_rendered_services_in_both_directions(self) -> None:
        gpu = inputs()
        projection = drill_service_names()
        rendered: set[str] = set()
        for host_kind, render_inputs in (
            ("with reranker", gpu), ("without reranker", trial_inputs()), ("no GPU", replace(gpu, no_gpu=True)),
        ):
            with self.subTest(host_kind=host_kind):
                names = cast(Mapping[str, object], drill_compose_document(render_inputs)["services"])
                self.assertEqual(tuple(names), tuple(name for name in projection if name in names))
                rendered.update(names)
        self.assertCountEqual(projection, rendered)

    def test_gpu_stores_follow_their_definitions_with_drill_mounts_and_network(self) -> None:
        for fixture, site_path, no_gpu, build_box in FIXTURE_CASES:
            if no_gpu:
                continue
            with self.subTest(fixture=fixture):
                rendered_inputs = inputs(site_path, build_box=build_box)
                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                document = drill_compose_document(rendered_inputs)
                services = cast(Mapping[str, Mapping[str, object]], document["services"])
                command = cast(list[str], services[PostgresService.name]["command"])
                expected_settings = {**POSTGRES_LOG_SETTINGS, **POSTGRES_SERVER_SETTINGS}
                self.assertEqual(command[0], "postgres")
                self.assertEqual(command[1::2], ["-c"] * len(expected_settings))
                self.assertEqual(
                    command[2::2],
                    [f"{name}={value}" for name, value in expected_settings.items()],
                )
                cases = (
                    (QdrantService(), QDRANT_STORAGE_MOUNT, QDRANT_SNAPSHOTS_MOUNT),
                    (OpensearchService(), OPENSEARCH_DATA_MOUNT, OPENSEARCH_SNAPSHOTS_MOUNT),
                )
                for definition, data_mount, snapshots_mount in cases:
                    with self.subTest(service=definition.name):
                        name = definition.name
                        production = definition.block(rendered_inputs, target)
                        production_volumes = cast(list[str], production["volumes"])
                        configuration_mounts = [
                            volume for volume in production_volumes if volume.endswith(":ro")
                        ]
                        row = rendered_inputs.profile.memory_row(name)
                        assert row is not None
                        limit = row.gb * GIGABYTE
                        self.assertEqual(
                            services[name],
                            {
                                **production,
                                "networks": [NETWORK_NAME],
                                "volumes": [
                                    f"{DRILL_ROOT}/{name}:{data_mount}",
                                    f"{DRILL_ROOT}/{name}-snapshots:{snapshots_mount}",
                                    *configuration_mounts,
                                ],
                                "mem_limit": limit,
                                "memswap_limit": limit + SWAP_CEILING_BYTES,
                            },
                        )

    def test_gpu_api_and_relays_join_only_their_required_networks(self) -> None:
        fixtures = [
            (fixture, inputs(site_path, build_box=build_box))
            for fixture, site_path, no_gpu, build_box in FIXTURE_CASES if not no_gpu
        ]
        fixtures.append(("trial", trial_inputs()))
        integration_networks = (NETWORK_NAME, INTEGRATION_NETWORK_NAME)
        internal_networks = (NETWORK_NAME, INTERNAL_NETWORK_NAME)
        engine = RelayRow(
            DRILL_ENGINE_RELAY_SERVICE_NAME, ENGINE_SERVICE_NAME, ENGINE_PORT, integration_networks,
        )
        embed = RelayRow(
            DRILL_EMBED_RELAY_SERVICE_NAME, container_name(EMBED.service_name), EMBED.port, internal_networks,
        )
        rerank = RelayRow(
            DRILL_RERANK_RELAY_SERVICE_NAME, container_name(RERANK.service_name), RERANK.port, internal_networks,
        )

        for fixture, rendered_inputs in fixtures:
            with self.subTest(fixture=fixture):
                pinned = rendered_inputs.profile.model(RERANK.role) is not None
                rows = (engine, embed, rerank) if pinned else (engine, embed)
                self.assertEqual(drill_relays(rendered_inputs), rows)
                document = drill_compose_document(rendered_inputs)
                services = cast(Mapping[str, Mapping[str, object]], document["services"])
                self.assertEqual(set(services), {
                    PostgresService.name, OpenWebuiService.name, QdrantService.name,
                    OpensearchService.name, ApiService.name, *(row.service_name for row in rows),
                })
                self.assertEqual(document["networks"], {
                    NETWORK_NAME: {},
                    INTEGRATION_NETWORK_NAME: {
                        "external": True, "name": network_name(INTEGRATION_NETWORK_NAME),
                    },
                    INTERNAL_NETWORK_NAME: {
                        "external": True, "name": network_name(INTERNAL_NETWORK_NAME),
                    },
                })
                self.assertEqual(document["secrets"], _production_secrets(services))

                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                production_api = ApiService().block(rendered_inputs, target)
                environment = {
                    **cast(Mapping[str, str], production_api["environment"]),
                    API_ENGINE_URL_ENV: f"http://{engine.service_name}:{engine.target_port}/v1",
                    API_EMBED_URL_ENV: f"http://{embed.service_name}:{embed.target_port}",
                }
                if pinned:
                    environment[API_RERANK_URL_ENV] = f"http://{rerank.service_name}:{rerank.target_port}"
                memory = rendered_inputs.profile.memory_row(ApiService.name)
                assert memory is not None
                volumes = cast(list[str], production_api["volumes"])
                self.assertIn(f"{CAS_ROOT}:{CAS_ROOT}", volumes)
                self.assertEqual(services[ApiService.name], {
                    **production_api, "environment": environment,
                    "volumes": [
                        f"{CAS_ROOT}:{CAS_ROOT}:ro" if mount == f"{CAS_ROOT}:{CAS_ROOT}" else mount
                        for mount in volumes
                    ],
                    "networks": [NETWORK_NAME], "mem_limit": memory.gb * GIGABYTE,
                })
                for row in rows:
                    with self.subTest(relay=row.service_name):
                        self._assert_relay(services[row.service_name], row, rendered_inputs.checkout)

    def _assert_relay(self, block: Mapping[str, object], row: RelayRow, checkout: str) -> None:
        environment = {
            "RELAY_TARGET": f"{row.target_host}:{row.target_port}",
            "RELAY_PORT": str(row.target_port),
        }
        self.assertEqual(block["environment"], environment)
        self.assertEqual(block["networks"], list(row.networks))
        self.assertEqual(block["volumes"], [f"{checkout}/{RELAY_SOURCE}:{RELAY_CONTAINER_PATH}:ro"])
        self.assertEqual(block["entrypoint"], ["python3", RELAY_CONTAINER_PATH])
        self.assertEqual(block["mem_limit"], RELAY_MEMORY_LIMIT)
        self.assertNotIn("ports", block)
        self.assertNotIn("secrets", block)

        healthcheck = cast(Mapping[str, object], block["healthcheck"])
        command = cast(list[str], healthcheck["test"])
        self.assertEqual(command[:3], ["CMD", "python3", "-c"])
        sockets = RelaySocket(None)
        with patch.dict("sys.modules", {"socket": sockets, "os": SimpleNamespace(environ=environment)}):
            exec(command[3], {})
        endpoints = [("127.0.0.1", row.target_port), (row.target_host, row.target_port)]
        self.assertEqual(sockets.connected, endpoints)
        self.assertEqual(sockets.closed, endpoints)

    def test_no_gpu_marker_keeps_the_two_service_document_byte_equal(self) -> None:
        host = DirHost({str(nogpu.NO_GPU_PATH): "fictitious no-GPU marker"})
        rendered_inputs = inputs()
        gpu_document = drill_compose_document(rendered_inputs)
        gpu_services = cast(Mapping[str, Mapping[str, object]], gpu_document["services"])
        services = {name: gpu_services[name] for name in ("postgres", "open-webui")}
        expected = {
            "name": DRILL_PROJECT,
            "services": services,
            "networks": {NETWORK_NAME: {}},
            "secrets": _production_secrets(services),
        }
        no_gpu_inputs = replace(rendered_inputs, no_gpu=nogpu.is_no_gpu_host(host))
        self.assertEqual(drill_relays(no_gpu_inputs), ())
        document = drill_compose_document(no_gpu_inputs)
        self.assertEqual(dump(document).encode("utf-8"), dump(expected).encode("utf-8"))
