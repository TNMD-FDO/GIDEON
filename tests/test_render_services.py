"""Behavior of the ordered Compose service definitions."""

import ast
import hashlib
import json
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from test_apply import (
    PS,
    ApplyHost,
    apply,
    argv_calls,
    base_files,
    done,
    healthy_commands,
    ps_rows,
    running_rows,
)
from test_no_self_update import check_self_update_service_names
from test_render import (
    EXAMPLE,
    FIXTURE_CASES,
    FIXTURES,
    ROOT,
    SECOND,
    DirHost,
    inputs,
    trial_inputs,
)
from test_render_egress import assert_no_proxy_matches_internal_peers

from gideon.host import apply as apply_module
from gideon.host import secrets
from gideon.host.images import RegistryTarget, parse_registry, reference
from gideon.host.models import GIGABYTE, MemoryRow
from gideon.host.render import RenderedFile, RenderedSet, RenderInputs
from gideon.host.render.api import (
    API_IMAGE_NAME,
    API_SECRET_NAME,
    API_SERVICE_NAME,
    EXTRACTION_SECRET_NAME,
    TURN_READER_SECRET_NAME,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.ci import (
    EMBED_RELAY_SERVICE_NAME,
    RECORD_RELAY_SERVICE_NAME,
    RELAY_SERVICE_NAME,
    ci_compose_document,
)
from gideon.host.render.command import (
    AppliedManifest,
    ComposeDigests,
    compose_digests,
    gather_source_digests,
    manifest_document,
    recreate_judgment,
)
from gideon.host.render.compose import (
    NETWORK_NAME,
    PROJECT_NAME,
    STORE_SERVICES,
    TURN_PATH_SERVICES,
    ComposeArtifact,
    compose_top_level,
    container_name,
    network_members,
    service_blocks,
    service_images,
    service_names,
)
from gideon.host.render.consumers import secret_consumers
from gideon.host.render.drill import drill_compose_document
from gideon.host.render.egress import EGRESS_SERVICE_NAME, INTERNAL_NETWORK_NAME
from gideon.host.render.engine import (
    EMBED,
    EMBED_SECRET_NAME,
    EMBED_SERVICE_NAME,
    ENGINE_SECRET_NAME,
    ENGINE_SERVICE_NAME,
    GENERATOR,
    RERANK,
)
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
)
from gideon.host.render.parse import parse_service_names
from gideon.host.render.services import (
    SERVICES,
    ServiceDefinition,
    all_service_names,
    applying_services,
    declared_sources,
    image_pin,
    internal_members,
    slow_start_services,
    source_digest,
    store_services,
    turn_path_services,
)
from gideon.host.render.services.api import ApiService
from gideon.host.render.services.caddy import CaddyService
from gideon.host.render.services.dcgm_exporter import DcgmExporterService
from gideon.host.render.services.embed import EmbedService
from gideon.host.render.services.generator import GeneratorService
from gideon.host.render.services.loki import LokiService
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.opensearch import OpensearchService
from gideon.host.render.services.postgres import (
    POSTGRES_LOG_SETTINGS,
    POSTGRES_SERVER_SETTINGS,
    PostgresService,
)
from gideon.host.render.services.qdrant import QdrantService
from gideon.host.render.services.rerank import RerankService
from gideon.host.render.services.searxng import SearxngService
from gideon.host.render.services.worker import WorkerService
from gideon.host.render.worker import WORKER_SERVICE_NAME


def host_inputs() -> tuple[RenderInputs, ...]:
    return (inputs(EXAMPLE), inputs(SECOND), inputs(EXAMPLE, no_gpu=True))


def assert_applying_definitions_match_rendered_blocks(
    case: unittest.TestCase, rendered_inputs: RenderInputs
) -> None:
    definitions = applying_services(rendered_inputs)
    case.assertEqual(
        tuple(definition.name for definition in definitions),
        service_names(rendered_inputs),
    )
    target = parse_registry(rendered_inputs.site.registry)
    assert target is not None
    blocks = service_blocks(rendered_inputs)
    for definition in definitions:
        with case.subTest(service=definition.name):
            block = blocks[definition.name]
            case.assertIsInstance(block, Mapping)
            assert isinstance(block, Mapping)
            rendered_block = dict(block)
            del rendered_block["mem_limit"]
            rendered_block.pop("memswap_limit", None)
            case.assertEqual(definition.block(rendered_inputs, target), rendered_block)


class Registry(unittest.TestCase):
    def test_postgres_log_settings_in_all_three_documents(self) -> None:
        expected = {
            "log_min_error_statement": "panic",
            "log_error_verbosity": "terse",
        }
        self.assertEqual(POSTGRES_LOG_SETTINGS, expected)
        self.assertTrue(expected.keys().isdisjoint(POSTGRES_SERVER_SETTINGS))

        for fixture, site_path, no_gpu, build_box in FIXTURE_CASES:
            rendered_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
            for stack, document in (
                ("production", yaml.safe_load(ComposeArtifact().emit(rendered_inputs))),
                ("drill", drill_compose_document(rendered_inputs)),
                ("sibling", ci_compose_document(rendered_inputs)),
            ):
                with self.subTest(fixture=fixture, stack=stack):
                    services = cast(Mapping[str, Mapping[str, object]], document["services"])
                    command = cast(list[str], services[PostgresService.name]["command"])
                    self.assertEqual(command[0], "postgres")
                    pairs = list(zip(command[1::2], command[2::2], strict=True))
                    for name, value in expected.items():
                        self.assertEqual(
                            [pair for pair in pairs if pair[1].partition("=")[0] == name],
                            [("-c", f"{name}={value}")],
                        )
                    if stack == "sibling":
                        self.assertEqual(
                            pairs, [("-c", f"{name}={value}") for name, value in expected.items()]
                        )

    def test_sibling_relays_are_absent_from_every_production_host(self) -> None:
        relays = {RELAY_SERVICE_NAME, RECORD_RELAY_SERVICE_NAME, EMBED_RELAY_SERVICE_NAME}
        for rendered_inputs in host_inputs():
            with self.subTest(site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu):
                self.assertTrue(relays.isdisjoint(service_names(rendered_inputs)))

    def test_container_names_use_the_default_or_explicit_compose_project(self) -> None:
        service = "fictitious-service"
        self.assertEqual(container_name(service), f"{PROJECT_NAME}-{service}-1")
        self.assertEqual(container_name(service, project="fictitious-project"),
                         f"fictitious-project-{service}-1")

    def test_projection_names_the_mounted_service_sources(self) -> None:
        self.assertEqual(
            declared_sources(),
            {
                API_SERVICE_NAME: (
                    "gideon/api", "gideon/guardrail", "gideon/turn", "gideon/extraction", "gideon/casecite",
                    "gideon/parse/allowlist.py",
                    "gideon/host/index/serving.py", "gideon/host/cas.py", "gideon/host/sysio.py", "gideon/host/report.py",
                    "gideon/host/querytemplate.py",
                ),
                WORKER_SERVICE_NAME: (
                    "gideon/worker", "gideon/parse", "gideon/host/cas.py", "gideon/host/sysio.py",
                    "gideon/host/report.py", "gideon/casecite", "gideon/extraction",
                    "gideon/host/index/sample.py", "gideon/host/index/header.py",
                    "gideon/host/index/matterslayout.py",
                    "gideon/host/owuitables.py", "gideon/host/owuifeedbackshapes.py",
                ),
                **dict.fromkeys(parse_service_names(), ("gideon/parse",)),
                EGRESS_SERVICE_NAME: ("gideon/egress",),
            },
        )

    def test_declaring_definitions_label_their_blocks_and_own_checkout_mounts(self) -> None:
        sources = declared_sources()
        distinct = {
            name: f"sha256:{index:064x}"
            for index, name in enumerate(sources, start=1)
        }
        for base in host_inputs():
            rendered_inputs = replace(base, source_digests=distinct)
            with self.subTest(site=base.site.hostname, no_gpu=base.no_gpu):
                blocks = service_blocks(rendered_inputs)
                for definition in applying_services(rendered_inputs):
                    with self.subTest(service=definition.name):
                        block = blocks[definition.name]
                        assert isinstance(block, Mapping)
                        labels = block.get("labels", {})
                        assert isinstance(labels, Mapping)
                        digest_labels = [
                            value for value in labels.values() if value in distinct.values()
                        ]
                        self.assertEqual(
                            digest_labels,
                            [distinct[definition.name]] if definition.sources else [],
                        )
                        volumes = block.get("volumes", ())
                        assert isinstance(volumes, (list, tuple))
                        if any(
                            isinstance(volume, str)
                            and Path(volume.split(":", 1)[0]).is_relative_to(
                                rendered_inputs.checkout
                            )
                            for volume in volumes
                        ):
                            self.assertTrue(definition.sources)

    def test_two_services_recreate_only_for_declared_changes_and_record_both_digests(self) -> None:
        class FirstService(ServiceDefinition):
            name = "example-first"
            sources = ("example/first", "example/shared.py")

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {
                    "image": "example.invalid/first",
                    "labels": {"org.example.sources-digest": source_digest(inputs, self.name)},
                }

        class SecondService(ServiceDefinition):
            name = "example-second"
            sources = ("example/second", "example/shared.py")

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {
                    "image": "example.invalid/second",
                    "labels": {"org.example.sources-digest": source_digest(inputs, self.name)},
                }

        files = {
            str(ROOT / "example/first/__init__.py"): "first\n",
            str(ROOT / "example/second/__init__.py"): "second\n",
            str(ROOT / "example/shared.py"): "shared\n",
            str(ROOT / "example/outside.py"): "outside\n",
            str(ROOT / "example/first/__pycache__/cached.py"): "cache\n",
        }
        base = inputs()
        gb = base.profile.memory[0].gb
        profile = replace(
            base.profile,
            memory=(
                MemoryRow(FirstService.name, gb, None),
                MemoryRow(SecondService.name, gb, None),
            ),
        )
        with patch("gideon.host.render.services.SERVICES", [FirstService(), SecondService()]):
            gathered = gather_source_digests(DirHost(files), ROOT)
            self.assertEqual(tuple(gathered), (FirstService.name, SecondService.name))
            self.assertNotEqual(gathered[FirstService.name], gathered[SecondService.name])
            rendered_inputs = replace(base, profile=profile, source_digests=gathered)
            artifact = ComposeArtifact()
            previous = RenderedSet(
                (RenderedFile(artifact.relative_path, artifact.emit(rendered_inputs), artifact.mode, artifact.owners),)
            )
            previous_digests = compose_digests(rendered_inputs)
            applied = AppliedManifest(
                files={
                    artifact.relative_path: {
                        "sha256": hashlib.sha256(previous.files[0].content.encode()).hexdigest(),
                        "owners": list(artifact.owners),
                    }
                },
                services=previous_digests.services,
                top_level=previous_digests.top_level,
                top_level_parts=previous_digests.top_level_parts,
            )
            manifest = yaml.safe_load(
                manifest_document(
                    previous,
                    rendered_inputs,
                    site_text="site",
                    lock_text="host lock",
                    models_lock_text="models lock",
                    egress_text="fictitious egress allowlist",
                )
            )
            self.assertEqual(manifest["inputs"]["source_digests"], gathered)
            self.assertEqual(
                tuple(manifest["inputs"]["source_digests"]),
                (FirstService.name, SecondService.name),
            )

            for changed_path, expected in (
                ("example/first/__init__.py", (FirstService.name,)),
                ("example/shared.py", (FirstService.name, SecondService.name)),
                ("example/outside.py", ()),
                ("example/first/__pycache__/cached.py", ()),
            ):
                with self.subTest(changed_path=changed_path):
                    changed_files = dict(files)
                    changed_files[str(ROOT / changed_path)] += "changed\n"
                    current_digests = gather_source_digests(DirHost(changed_files), ROOT)
                    current_inputs = replace(rendered_inputs, source_digests=current_digests)
                    current = RenderedSet(
                        (RenderedFile(artifact.relative_path, artifact.emit(current_inputs), artifact.mode, artifact.owners),)
                    )
                    judgment = recreate_judgment(
                        current,
                        applied,
                        tuple(declared_sources()),
                        compose_digests(current_inputs),
                    )
                    self.assertEqual(judgment.services, expected)
                    self.assertEqual(
                        judgment.reasons(),
                        (("changed compose block", expected),) if expected else (),
                    )

    def test_declared_secrets_equal_rendered_mounts_on_each_host(self) -> None:
        """Declarations include every mount and no orphan."""

        for rendered_inputs in host_inputs():
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                blocks = service_blocks(rendered_inputs)
                mounted: set[str] = set()
                for block in blocks.values():
                    assert isinstance(block, Mapping)
                    names = block.get("secrets", ())
                    assert isinstance(names, (list, tuple))
                    mounted.update(names)
                declared = compose_top_level(rendered_inputs)["secrets"]
                assert isinstance(declared, Mapping)
                self.assertEqual(set(declared), mounted)

    def test_store_password_is_mounted_by_the_store_then_the_worker(self) -> None:
        for rendered_inputs in host_inputs():
            with self.subTest(site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu):
                self.assertEqual(
                    secret_consumers(rendered_inputs)[OPENSEARCH_PASSWORD_SECRET_NAME].mounts,
                    (OPENSEARCH_SERVICE_NAME, WORKER_SERVICE_NAME),
                )

    def test_declared_secrets_match_consumer_order_and_files(self) -> None:
        """Each mounted secret uses its production file path."""

        for rendered_inputs in host_inputs():
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                declared = compose_top_level(rendered_inputs)["secrets"]
                assert isinstance(declared, Mapping)
                mounted = tuple(
                    name
                    for name, consumers in secret_consumers(rendered_inputs).items()
                    if consumers.mounts
                )
                self.assertEqual(tuple(declared), mounted)
                self.assertEqual(
                    dict(declared),
                    {
                        name: {"file": f"/etc/gideon/secrets/{name}"}
                        for name in mounted
                    },
                )

    def test_no_gpu_omits_gpu_only_secrets(self) -> None:
        """Skipped service mounts make no declarations."""

        declared = compose_top_level(inputs(EXAMPLE, no_gpu=True))["secrets"]
        assert isinstance(declared, Mapping)
        for name in (
            ENGINE_SECRET_NAME,
            API_SECRET_NAME,
            "postgres_gideon_audit_password",
            TURN_READER_SECRET_NAME,
            EXTRACTION_SECRET_NAME,
            UPLOAD_SECRET_NAME,
        ):
            with self.subTest(secret=name):
                self.assertNotIn(name, declared)
        self.assertIn(EMBED_SECRET_NAME, declared)
        self.assertEqual(
            declared[OPENSEARCH_TURN_SECRET_NAME],
            {"file": f"/etc/gideon/secrets/{OPENSEARCH_TURN_SECRET_NAME}"},
        )

    def test_substituted_registry_derives_secrets_from_applying_blocks(self) -> None:
        """A credential joins through its rendered block alone."""

        class FirstService(ServiceDefinition):
            name = "example-first"

            def applies(self, inputs: RenderInputs) -> bool:
                return not inputs.no_gpu

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {
                    "image": "example.invalid/first",
                    "secrets": ["example-shared", "example-first-secret"],
                }

        class SecondService(ServiceDefinition):
            name = "example-second"

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {
                    "image": "example.invalid/second",
                    "secrets": ["example-second-secret", "example-shared"],
                }

        base = inputs()
        gb = base.profile.memory[0].gb
        profile = replace(
            base.profile,
            memory=(
                MemoryRow(FirstService.name, gb, None),
                MemoryRow(SecondService.name, gb, None),
            ),
        )
        gpu = replace(base, profile=profile)
        no_gpu = replace(gpu, no_gpu=True)
        with patch(
            "gideon.host.render.services.SERVICES", [FirstService(), SecondService()]
        ):
            for rendered_inputs, expected in (
                (
                    gpu,
                    ("example-shared", "example-first-secret", "example-second-secret"),
                ),
                (no_gpu, ("example-second-secret", "example-shared")),
            ):
                with self.subTest(no_gpu=rendered_inputs.no_gpu):
                    declared = compose_top_level(rendered_inputs)["secrets"]
                    assert isinstance(declared, Mapping)
                    self.assertEqual(tuple(declared), expected)
                    self.assertEqual(
                        dict(declared),
                        {
                            name: {"file": f"/etc/gideon/secrets/{name}"}
                            for name in expected
                        },
                    )

    def test_secret_joining_or_leaving_a_block_names_its_mounter(self) -> None:
        """The changed block and secret entry select their one mounter."""

        secret_name = "example_secret"

        class FirstService(ServiceDefinition):
            name = "example-first"

            def __init__(self, mounts_secret: bool) -> None:
                self.mounts_secret = mounts_secret

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                block: dict[str, object] = {"image": "example.invalid/first"}
                if self.mounts_secret:
                    block["secrets"] = [secret_name]
                return block

        class SecondService(ServiceDefinition):
            name = "example-second"

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {"image": "example.invalid/second"}

        base = inputs()
        gb = base.profile.memory[0].gb
        profile = replace(
            base.profile,
            memory=(
                MemoryRow(FirstService.name, gb, None),
                MemoryRow(SecondService.name, gb, None),
            ),
        )
        rendered_inputs = replace(base, profile=profile)

        def state(mounts_secret: bool) -> tuple[RenderedSet, ComposeDigests]:
            with patch(
                "gideon.host.render.services.SERVICES",
                [FirstService(mounts_secret), SecondService()],
            ):
                artifact = ComposeArtifact()
                rendered = RenderedSet(
                    (
                        RenderedFile(
                            artifact.relative_path,
                            artifact.emit(rendered_inputs),
                            artifact.mode,
                            artifact.owners,
                        ),
                    )
                )
                return rendered, compose_digests(rendered_inputs)

        for before, after in ((False, True), (True, False)):
            with self.subTest(joining=after):
                previous_rendered, previous_digests = state(before)
                current_rendered, current_digests = state(after)
                applied = AppliedManifest(
                    files={
                        "compose.yaml": {
                            "sha256": hashlib.sha256(
                                previous_rendered.by_path["compose.yaml"].content.encode()
                            ).hexdigest(),
                            "owners": [],
                        }
                    },
                    services=previous_digests.services,
                    top_level=previous_digests.top_level,
                    top_level_parts=previous_digests.top_level_parts,
                )
                judgment = recreate_judgment(
                    current_rendered,
                    applied,
                    tuple(current_digests.services),
                    current_digests,
                )
                self.assertEqual(judgment.services, (FirstService.name,))
                self.assertEqual(judgment.block, (FirstService.name,))
                self.assertEqual(judgment.secrets, (FirstService.name,))
                self.assertEqual(judgment.top_level, ())
                self.assertEqual(judgment.changed_entries, (secret_name,))
                self.assertEqual(judgment.files, ())
                source_parts = (
                    current_digests.top_level_parts
                    if after
                    else previous_digests.top_level_parts
                )
                self.assertEqual(
                    source_parts.secrets[secret_name].mounts, (FirstService.name,)
                )

    def test_names_are_unique_and_nonempty(self) -> None:
        names = all_service_names()
        self.assertTrue(names)
        self.assertTrue(all(names))
        self.assertEqual(len(names), len(set(names)))

    def test_applying_definitions_match_rendered_blocks_on_each_host(self) -> None:
        for rendered_inputs in (*host_inputs(), trial_inputs()):
            with self.subTest(
                site=rendered_inputs.site.hostname,
                profile=rendered_inputs.profile.name,
                no_gpu=rendered_inputs.no_gpu,
            ):
                assert_applying_definitions_match_rendered_blocks(self, rendered_inputs)

    def test_service_arrival_moves_the_render_and_trips_the_literal_table(self) -> None:
        """A service arrival updates the render and the worker's peer list."""

        class FixtureService(ServiceDefinition):
            name = "fictitious-arrival"
            internal = True

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {
                    "image": reference(target, image_pin(inputs, API_IMAGE_NAME)),
                    "networks": self.networks(),
                }

        arrival = FixtureService()
        position = all_service_names().index(EGRESS_SERVICE_NAME)
        preceding = SERVICES[:position]
        registry = [*preceding, arrival, *SERVICES[position:]]
        # Compared with the unpatched registry's errors, so an arrival already
        # under way trips the tripwire alone and leaves this test green.
        before = set(check_self_update_service_names(all_service_names()))
        with patch("gideon.host.render.services.SERVICES", registry):
            errors = set(check_self_update_service_names(all_service_names())) - before
            self.assertEqual({error.partition(":")[0] for error in errors}, {arrival.name})

            for fixture, site_path, no_gpu, build_box in FIXTURE_CASES:
                with self.subTest(fixture=fixture):
                    base = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                    worker_row = base.profile.memory_row(WORKER_SERVICE_NAME)
                    assert worker_row is not None
                    row = replace(worker_row, service=arrival.name)
                    profile = replace(base.profile, memory=(*base.profile.memory, row))
                    rendered_inputs = replace(base, profile=profile)
                    preceding_on_host = tuple(
                        definition for definition in preceding if definition.applies(rendered_inputs)
                    )

                    rendered = ComposeArtifact().emit(rendered_inputs)
                    committed = (FIXTURES / fixture / "compose.yaml").read_text()
                    self.assertNotEqual(rendered, committed)
                    blocks = yaml.safe_load(rendered)["services"]
                    self.assertEqual(tuple(blocks).index(arrival.name), len(preceding_on_host))
                    self.assertEqual(blocks[arrival.name]["mem_limit"], row.gb * GIGABYTE)
                    self.assertEqual(
                        blocks[arrival.name]["networks"], [NETWORK_NAME, INTERNAL_NETWORK_NAME]
                    )

                    preceding_peers = sum(
                        definition.internal and definition.name != WORKER_SERVICE_NAME
                        for definition in preceding_on_host
                    )
                    no_proxy = blocks[WORKER_SERVICE_NAME]["environment"]["NO_PROXY"].split(",")
                    self.assertEqual(no_proxy.index(arrival.name), preceding_peers)

                    assert_applying_definitions_match_rendered_blocks(self, rendered_inputs)
                    assert_no_proxy_matches_internal_peers(self, rendered_inputs)

    def test_internal_members_match_rendered_blocks_on_each_host(self) -> None:
        for rendered_inputs in (*host_inputs(), trial_inputs()):
            with self.subTest(
                site=rendered_inputs.site.hostname,
                profile=rendered_inputs.profile.name,
                no_gpu=rendered_inputs.no_gpu,
            ):
                self.assertEqual(
                    internal_members(rendered_inputs),
                    network_members(rendered_inputs, INTERNAL_NETWORK_NAME),
                )

    def test_compose_does_not_assign_internal_network_name(self) -> None:
        source = (ROOT / "gideon/host/render/compose.py").read_text()
        assignments = [
            node.lineno
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store)
            and node.id == "INTERNAL_NETWORK_NAME"
        ]
        self.assertEqual(assignments, [])

    def test_render_modules_do_not_embed_the_production_secrets_directory(self) -> None:
        production_directory = str(secrets.PRODUCTION_SECRETS_DIR)
        render_root = ROOT / "gideon/host/render"
        offenders = sorted(
            path.relative_to(ROOT)
            for path in render_root.rglob("*.py")
            if production_directory in path.read_text(encoding="utf-8")
        )
        self.assertEqual(offenders, [])

    def test_generator_module_has_no_aliased_imports_or_top_level_functions(self) -> None:
        source = (ROOT / "gideon/host/render/services/generator.py").read_text()
        module = ast.parse(source)
        aliased_imports = [
            node.name for node in ast.walk(module)
            if isinstance(node, ast.alias) and node.asname is not None
        ]
        functions = [
            node.name for node in module.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        self.assertEqual(aliased_imports, [])
        self.assertEqual(functions, [])

    def test_store_members_apply_on_every_host(self) -> None:
        stores = store_services()
        self.assertEqual(stores, tuple(definition.name for definition in SERVICES if definition.store))
        self.assertEqual(stores, STORE_SERVICES)
        for rendered_inputs in host_inputs():
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                applying = {
                    definition.name for definition in applying_services(rendered_inputs)
                }
                self.assertTrue(set(stores) <= applying)

    def test_store_definitions_declare_the_store_tier(self) -> None:
        for definition in (PostgresService, QdrantService, OpensearchService):
            with self.subTest(service=definition.name):
                self.assertTrue(definition.store)

    def test_loki_uses_the_default_service_flags(self) -> None:
        self.assertFalse(LokiService.store)
        self.assertFalse(LokiService.turn_path)
        self.assertFalse(LokiService.internal)
        self.assertTrue(LokiService.swap)
        self.assertIsNone(LokiService.slow_start_seconds)

    def test_turn_path_services_are_projected_in_registry_order(self) -> None:
        for definition in (
            CaddyService, PostgresService, QdrantService, OpensearchService,
            OpenWebuiService, GeneratorService, EmbedService, RerankService,
            ApiService, SearxngService,
        ):
            with self.subTest(service=definition.name):
                self.assertTrue(definition.turn_path)
        expected = tuple(definition.name for definition in SERVICES if definition.turn_path)
        self.assertEqual(turn_path_services(), expected)
        self.assertEqual(TURN_PATH_SERVICES, expected)
        self.assertFalse(ServiceDefinition.turn_path)

    def test_slow_starters_have_positive_allowances_and_matching_healthchecks(
        self,
    ) -> None:
        rendered_inputs = inputs()
        target = parse_registry(rendered_inputs.site.registry)
        assert target is not None
        allowances = slow_start_services()
        self.assertEqual(
            allowances,
            {
                ENGINE_SERVICE_NAME: GENERATOR.ready_seconds,
                EMBED_SERVICE_NAME: EMBED.ready_seconds,
                RERANK.service_name: RERANK.ready_seconds,
            },
        )
        for name, seconds in allowances.items():
            with self.subTest(service=name):
                self.assertGreater(seconds, 0)
                definition = next(
                    definition for definition in SERVICES if definition.name == name
                )
                healthcheck = definition.block(rendered_inputs, target)["healthcheck"]
                self.assertIsInstance(healthcheck, Mapping)
                assert isinstance(healthcheck, Mapping)
                self.assertEqual(healthcheck["start_period"], f"{seconds}s")

    def test_names_equal_the_committed_profile_memory_table(self) -> None:
        self.assertEqual(
            set(all_service_names()),
            {row.service for row in inputs().profile.memory},
        )

    def test_rendered_images_match_committed_lock_pins(self) -> None:
        hosts = host_inputs()
        pin_names = {pin.name for pin in hosts[0].images.images}
        matched_pin_names: set[str] = set()
        for rendered_inputs in hosts:
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                pin_names_by_reference = {
                    reference(target, pin): pin.name
                    for pin in rendered_inputs.images.images
                }
                for image in service_images(rendered_inputs):
                    self.assertIn(image, pin_names_by_reference, f"unpinned image {image}")
                    matched_pin_names.add(pin_names_by_reference[image])
        self.assertEqual(
            matched_pin_names,
            pin_names,
            f"orphan pin: {', '.join(sorted(pin_names - matched_pin_names))}",
        )

    def test_conditional_definitions_apply_on_their_hosts(self) -> None:
        hosts = host_inputs()
        for definition, expected in (
            (GeneratorService(), (True, True, False)),
            (EmbedService(), (True, True, False)),
            (ApiService(), (True, True, False)),
            (WorkerService(), (True, True, True)),
            (DcgmExporterService(), (True, True, False)),
            (SearxngService(), (True, False, True)),
        ):
            with self.subTest(service=definition.name):
                self.assertEqual(
                    tuple(definition.applies(rendered_inputs) for rendered_inputs in hosts),
                    expected,
                )

    def test_substituted_registry_orders_and_skips_blocks(self) -> None:
        class FirstService(ServiceDefinition):
            name = "example-first"

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                return {"image": "example.invalid/first"}

        class SecondService(ServiceDefinition):
            name = "example-second"

            def applies(self, inputs: RenderInputs) -> bool:
                return not inputs.no_gpu

            def block(
                self, inputs: RenderInputs, target: RegistryTarget
            ) -> Mapping[str, object]:
                if inputs.no_gpu:
                    raise AssertionError("a skipped service built its block")
                return {"image": "example.invalid/second"}

        base = inputs()
        gb = base.profile.memory[0].gb
        profile = replace(
            base.profile,
            memory=(
                MemoryRow(SecondService.name, gb, None),
                MemoryRow(FirstService.name, gb, None),
            ),
        )
        gpu = replace(base, profile=profile)
        no_gpu = replace(gpu, no_gpu=True)
        with patch(
            "gideon.host.render.services.SERVICES", [SecondService(), FirstService()]
        ):
            self.assertEqual(
                service_names(gpu), (SecondService.name, FirstService.name)
            )
            self.assertEqual(
                tuple(service_blocks(gpu)), (SecondService.name, FirstService.name)
            )
            self.assertEqual(service_names(no_gpu), (FirstService.name,))
            self.assertEqual(tuple(service_blocks(no_gpu)), (FirstService.name,))

    def test_no_gpu_render_does_not_need_the_exporter_pin(self) -> None:
        rendered_inputs = inputs(no_gpu=True)
        images = replace(
            rendered_inputs.images,
            images=tuple(
                pin
                for pin in rendered_inputs.images.images
                if pin.name != "dcgm-exporter"
            ),
        )
        blocks = service_blocks(replace(rendered_inputs, images=images))
        self.assertNotIn("dcgm-exporter", blocks)


class Verify(unittest.TestCase):
    def test_two_slow_starters_share_the_longer_health_wait(self) -> None:
        sleep_seconds = int(apply_module._VERIFY_SLEEP_SECONDS)
        short_allowance = 2 * sleep_seconds
        long_allowance = 5 * sleep_seconds
        attempts = long_allowance // sleep_seconds

        def rows_with_unhealthy(name: str) -> str:
            rows = [json.loads(line) for line in running_rows().splitlines()]
            for row in rows:
                if row["Service"] == name:
                    row["Health"] = "starting"
            return ps_rows(*rows)

        commands = healthy_commands()
        commands[PS] = [
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
            done(PS, stdout=rows_with_unhealthy(EMBED_SERVICE_NAME)),
            *(
                done(PS, stdout=rows_with_unhealthy(EMBED_SERVICE_NAME))
                for _ in range(attempts - 2)
            ),
            done(PS, stdout=rows_with_unhealthy(ENGINE_SERVICE_NAME)),
            done(PS, stdout=running_rows()),
            done(PS, stdout=running_rows()),
        ]
        host = ApplyHost(commands, base_files())
        with patch.object(
            apply_module,
            "slow_start_services",
            return_value={
                ENGINE_SERVICE_NAME: short_allowance,
                EMBED_SERVICE_NAME: long_allowance,
            },
        ):
            code, out, _ = apply(host)
            refused_commands = healthy_commands()
            refused_commands[PS] = [
                done(PS, stdout=running_rows()),
                done(PS, stdout=running_rows()),
                *(
                    done(PS, stdout=rows_with_unhealthy(EMBED_SERVICE_NAME))
                    for _ in range(attempts + 1)
                ),
            ]
            refused_host = ApplyHost(refused_commands, base_files())
            refused_code, refused_out, _ = apply(refused_host)

        self.assertEqual(code, 0, out)
        self.assertIn("model servers healthy", out)
        self.assertEqual(argv_calls(host).count(PS), attempts + 4)
        self.assertEqual(refused_code, 1)
        self.assertIn(f"logs {EMBED_SERVICE_NAME}", refused_out)
        self.assertEqual(argv_calls(refused_host).count(PS), attempts + 3)
