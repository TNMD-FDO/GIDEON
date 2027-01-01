"""The queue worker's identity, Compose block, and recreate boundary."""

import hashlib
import re
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from test_render import (
    EXAMPLE,
    ROOT,
    SECOND,
    DirHost,
    artifact_source_files,
    declared_source_files,
    inputs,
    trial_inputs,
)

from gideon.casecite.found import CITE_FORMS
from gideon.evaluation import judgments, record
from gideon.host import cas, weights
from gideon.host.corpus.sources import source_by_name
from gideon.host.images import parse_registry, reference
from gideon.host.index import header, sample
from gideon.host.models import EMBEDDING_SPACE_ID, GIGABYTE
from gideon.host.render import parse, render_all, worker
from gideon.host.render.api import (
    API_IMAGE_NAME,
    API_MOUNT_TARGET,
    API_WORKING_DIRECTORY,
)
from gideon.host.render.command import (
    AppliedManifest,
    compose_digests,
    gather_source_digests,
    recreate_judgment,
)
from gideon.host.render.compose import service_blocks, service_names
from gideon.host.render.egress import (
    INTERNAL_NETWORK_NAME,
    egress_proxy_url,
)
from gideon.host.render.engine import EMBED, EMBED_SECRET_NAME
from gideon.host.render.grafana import PUBLIC_REPOSITORY_URL
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_REST_PORT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_USER,
)
from gideon.host.render.qdrant import QDRANT_SECRET_NAME, qdrant_rest_url
from gideon.host.render.services import SERVICES, image_pin
from gideon.host.render.services.worker import (
    WORKER_HEALTHCHECK,
    WORKER_SOURCES_DIGEST_LABEL,
    WorkerService,
)
from gideon.host.secrets import SECRET_REGISTRY
from gideon.host.stores import DATABASE_SPECS, OWUI_READER_ROLE, ROLE_SPECS
from gideon.worker import (
    agreement,
    anchors,
    binding,
    caselaw,
    citations,
    dense,
    dupes,
    fetch,
    lexical,
    metrics,
    opiniontext,
    overruled,
    reconcile,
    sections,
    settings,
    staging,
    tasks,
    treatment,
    upload,
)
from gideon.worker.pipeline import PIPELINE_VERSION, PIPELINES


class WorkerIdentity(unittest.TestCase):
    def test_reader_matches_the_store_grants_and_reconcile_schedule(self) -> None:
        self.assertEqual(worker.READER_ROLE, OWUI_READER_ROLE)
        role = next(spec for spec in ROLE_SPECS if spec.name == worker.READER_ROLE)
        self.assertEqual(worker.READER_SECRET_NAME, role.secret_name)
        self.assertEqual(
            [spec.name for spec in DATABASE_SPECS if role.name in spec.connect_roles],
            [worker.READER_DATABASE_NAME],
        )
        for name in ("RECONCILE_TASK", "RECONCILE_QUEUE", "RECONCILE_CRON"):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(reconcile, name))

    def test_binding_identity_matches_the_worker(self) -> None:
        for name in (
            "BIND_TASK", "UNBIND_TASK", "DROP_HOMES_TASK", "FILL_TASK", "BINDING_QUEUE", "BINDING_PRIORITY", "FILL_PRIORITY",
            "BINDING_STATES", "BINDING_FAILURE_REASONS", "TENANT_PATTERN",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(binding, name))

    def test_upload_identity_matches_the_worker(self) -> None:
        self.assertEqual((worker.UPLOAD_TASK, worker.UPLOAD_QUEUE), (upload.UPLOAD_TASK, upload.UPLOAD_QUEUE))
        self.assertEqual(worker.UPLOAD_STORE_ROOT_ENV, settings.UPLOAD_STORE_ROOT_ENV)

    def test_metrics_reader_and_source_ids_match_their_existing_consumers(self) -> None:
        self.assertEqual(worker.METRICS_ROLE, record.METRICS_ROLE)
        role = next(role for role in ROLE_SPECS if role.name == worker.METRICS_ROLE)
        self.assertEqual(worker.METRICS_SECRET_NAME, role.secret_name)
        secret = next(secret for secret in SECRET_REGISTRY if secret.name == role.secret_name)
        self.assertEqual(secret.kind, "password")
        self.assertEqual(secret.rotation, "role")
        self.assertEqual(sample.SOURCE_ID_PATTERN, judgments.SOURCE_ID_PATTERN.pattern)

    def test_generation_grammar_accepts_only_one_optional_sample_tail(self) -> None:
        name = f"{worker.COLLECTION_NAMES[0]}__corpus-2099-01-03__fictitious-embedding"
        for value in (name, f"{name}__{worker.SAMPLE_SUFFIX}"):
            with self.subTest(value=value):
                self.assertIsNotNone(re.fullmatch(worker.GENERATION_PATTERN, value))
                self.assertIsNotNone(re.fullmatch(lexical.GENERATION_PATTERN, value))
        for suffix in ("__unknown", "__SAMPLE", "__sample__sample", "__sample-extra", "__sample\n"):
            with self.subTest(suffix=suffix):
                self.assertIsNone(re.fullmatch(worker.GENERATION_PATTERN, name + suffix))

    def test_dense_identity_matches_the_worker(self) -> None:
        for name in (
            "DENSE_TASK", "DENSE_QUEUE", "DENSE_LOCK_PREFIX", "DENSE_LOCK_SUFFIX",
            "DENSE_FAILURE_REASONS", "DENSE_COUNT_KEYS", "SERVED_MODEL_PATTERN", "DIMENSIONS_MAX",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(dense, name))
        for name in ("QDRANT_URL_ENV", "QDRANT_KEY_FILE_ENV", "EMBED_URL_ENV", "EMBED_KEY_FILE_ENV"):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(settings, name))

    def test_embed_identity_grammars_match_the_dense_client_and_profile(self) -> None:
        self.assertEqual(settings.SERVED_MODEL_PATTERN, dense.SERVED_MODEL_PATTERN)
        self.assertEqual(settings.DIMENSIONS_MAX, dense.DIMENSIONS_MAX)
        self.assertEqual(settings.EMBEDDING_SPACE_ID, EMBEDDING_SPACE_ID)

    def test_overruled_identity_matches_the_worker(self) -> None:
        for name in (
            "OVERRULED_TASK", "OVERRULED_QUEUE", "OVERRULED_SOURCE", "OVERRULED_COURT",
            "OVERRULED_FAILURE_NAME", "OVERRULED_LOCK_NAME", "OVERRULED_FAILURE_REASONS",
            "OVERRULED_RESOLUTIONS", "OVERRULED_WORK_DIRECTORY",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(overruled, name))
        self.assertEqual(worker.QUALIFIERS, overruled.QUALIFIERS)
        definition = source_by_name(worker.OVERRULED_SOURCE)
        assert definition is not None
        self.assertEqual(definition.captured_file, overruled.INPUT_NAME)

    def test_clustering_shared_names_and_generation_reasons(self) -> None:
        self.assertEqual(worker.DUPES_TASK, "gideon.worker.tasks.dupes")
        self.assertEqual(worker.DUPES_QUEUE, worker.LEXICAL_QUEUE)
        self.assertEqual(worker.DUPES_LOCK_PREFIX, "dupes-")
        self.assertEqual(worker.DUPES_LOCK_SUFFIX, ".dupes.lock")
        self.assertEqual(worker.DUPES_FAILURE_REASONS, frozenset({
            "invalid", "database", "local", "busy", "text-mismatch", "missing-text",
            "generation-mismatch", "cluster-budget",
        }))
        self.assertEqual(
            worker.GENERATION_FAILURE_REASONS,
            worker.LEXICAL_FAILURE_REASONS | worker.DENSE_FAILURE_REASONS | worker.DUPES_FAILURE_REASONS,
        )
        self.assertEqual(worker.DUPES_COUNT_KEYS, (
            "cluster_chunks", "cluster_texts", "cluster_documents", "cluster_clusters",
            "cluster_members", "cluster_grouped", "cluster_boilerplate", "cluster_flagged",
            "cluster_later_copies", "cluster_seconds", "cluster_reused",
        ))
        self.assertEqual(worker.CLUSTER_BUDGET_SECONDS, 60 * 60)

    def test_clustering_identity_matches_the_worker(self) -> None:
        for name in (
            "DUPES_TASK", "DUPES_QUEUE", "DUPES_LOCK_PREFIX", "DUPES_LOCK_SUFFIX",
            "DUPES_FAILURE_REASONS", "DUPES_COUNT_KEYS", "CLUSTER_BUDGET_SECONDS",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(dupes, name))

    def test_lexical_identity_matches_the_worker(self) -> None:
        for name in (
            "LEXICAL_TASK", "LEXICAL_QUEUE", "LEXICAL_FAILURE_REASONS", "GENERATION_STATES",
            "GENERATION_PATTERN", "COLLECTION_NAMES", "LEXICAL_MAPPING_VERSION",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(worker, name), getattr(lexical, name))

    def test_pipeline_identity_matches_the_worker_registry(self) -> None:
        self.assertEqual(worker.PIPELINE_VERSION, PIPELINE_VERSION)
        self.assertEqual(
            worker.PIPELINE_CHUNK_SIZES,
            {version: (entry.chunk_target, entry.chunk_maximum, entry.chunk_minimum)
             for version, entry in PIPELINES.items()},
        )

    def test_metrics_identity_matches_the_worker_listener(self) -> None:
        self.assertEqual(worker.WORKER_METRICS_PORT, metrics.METRICS_PORT)
        self.assertEqual(worker.WORKER_METRICS_PATH, metrics.METRICS_PATH)
        self.assertEqual(
            worker.worker_metrics_target(),
            f"{worker.WORKER_SERVICE_NAME}:{worker.WORKER_METRICS_PORT}",
        )

    def test_fetch_identity_and_grammars_match_the_worker(self) -> None:
        self.assertEqual(
            (
                worker.FETCH_TASK, worker.FETCH_QUEUE, worker.SNAPSHOTS_ROOT,
                worker.DIR_MODE, worker.RESOLVE_DIR, worker.KEPT_FORM,
                worker.FRESH_FORM, worker.SEEDED_FORM, worker.RECORD_SUFFIX, worker.FAILURE_SUFFIX,
                worker.RESERVED_SUFFIXES, worker.LANE_COUNT,
                worker.SEGMENT_PATTERN, worker.SOURCE_PATTERN, worker.DNS_PATTERN,
                worker.URL_MAX_LENGTH, worker.FAILURE_REASONS,
            ),
            (
                fetch.FETCH_TASK, fetch.FETCH_QUEUE, fetch.SNAPSHOTS_ROOT,
                fetch.DIR_MODE, fetch.RESOLVE_DIR, fetch.KEPT_FORM,
                fetch.FRESH_FORM, fetch.SEEDED_FORM, fetch.RECORD_SUFFIX, fetch.FAILURE_SUFFIX,
                fetch.RESERVED_SUFFIXES, fetch.LANE_COUNT,
                fetch.SEGMENT_PATTERN, fetch.SOURCE_PATTERN, fetch.DNS_PATTERN,
                fetch.URL_MAX_LENGTH, fetch.FAILURE_REASONS,
            ),
            "Fix: keep the host fetch identity equal to the worker's grammar and names.",
        )
        self.assertEqual(
            fetch.PUBLIC_REPOSITORY_URL, PUBLIC_REPOSITORY_URL,
            "Fix: keep the fetch agent's repository address equal to the rendered card.",
        )

    def test_stage_identity_and_grammars_match_the_worker(self) -> None:
        self.assertEqual(
            (
                worker.STAGE_TASK, worker.STAGE_QUEUE, worker.WORK_ROOT,
                worker.PARTIAL_SUFFIX, worker.STAGE_RECORD_NAME,
                worker.STAGE_FAILURE_NAME, worker.STAGE_TABLES,
                worker.COURT_PATTERN, worker.STAGE_FAILURE_REASONS,
            ),
            (
                staging.STAGE_TASK, staging.STAGE_QUEUE, staging.WORK_ROOT,
                staging.PARTIAL_SUFFIX, staging.STAGE_RECORD_NAME,
                staging.STAGE_FAILURE_NAME, staging.STAGE_TABLES,
                staging.COURT_PATTERN, staging.STAGE_FAILURE_REASONS,
            ),
            "Fix: keep the host stage identity equal to the worker's grammar and names.",
        )

    def test_caselaw_identity_and_values_match_the_worker(self) -> None:
        self.assertEqual(
            (
                worker.CASELAW_TASK, worker.CASELAW_QUEUE,
                worker.CASELAW_FAILURE_NAME, worker.CASELAW_FAILURE_REASONS,
                worker.DOCUMENT_FAILURE_REASONS, worker.TEXT_SOURCES,
                worker.PRECEDENTIAL_VALUES, worker.CASELAW_LIMIT_MAX,
            ),
            (
                caselaw.CASELAW_TASK, caselaw.CASELAW_QUEUE,
                caselaw.CASELAW_FAILURE_NAME, caselaw.CASELAW_FAILURE_REASONS,
                caselaw.DOCUMENT_FAILURE_REASONS, opiniontext.TEXT_SOURCES,
                caselaw.PRECEDENTIAL_VALUES, caselaw.LIMIT_MAX,
            ),
            "Fix: keep the rendered caselaw identity equal to the worker's values.",
        )
        self.assertEqual(worker.SECTION_TYPES, sections.SECTION_TYPES)
        self.assertEqual(worker.SECTION_TYPED_BY, sections.TYPED_BY)
        self.assertIn("slide", worker.ANCHOR_KINDS)
        self.assertEqual(worker.ANCHOR_KINDS[-1], "tr_time")
        self.assertEqual(
            worker.ANCHOR_KINDS, anchors.ANCHOR_KINDS,
            "Fix: keep the rendered anchor kinds in the worker's order.",
        )
        self.assertEqual(worker.CITE_TYPES, citations.CITE_TYPES)
        self.assertEqual(worker.PICK_COURTS, citations.PICK_COURTS)
        self.assertEqual(worker.CITE_FORMS, CITE_FORMS)
        self.assertEqual(worker.PATTERN_SET_ID, treatment.PATTERN_SET_ID)
        self.assertEqual(worker.SIGNAL_PATTERN, treatment.SIGNAL_PATTERN)
        self.assertEqual(worker.TREATMENT_SIGNALS, treatment.TREATMENT_SIGNALS)
        self.assertEqual(worker.QUALIFIERS, treatment.QUALIFIERS)
        self.assertEqual(worker.SIGNAL_SOURCES, treatment.SIGNAL_SOURCES)
        self.assertEqual(worker.TREATMENT_STATES, treatment.TREATMENT_STATES)
        self.assertEqual(worker.NO_STATE_REASONS, treatment.NO_STATE_REASONS)

    def test_agreement_identity_matches_the_worker(self) -> None:
        self.assertEqual(
            (
                worker.AGREEMENT_TASK, worker.AGREEMENT_QUEUE,
                worker.AGREEMENT_TABLE, worker.AGREEMENT_MAP_DIRECTORY,
                worker.AGREEMENT_MAP_RECORD_NAME, worker.AGREEMENT_RECORD_NAME,
                worker.AGREEMENT_FAILURE_NAME, worker.AGREEMENT_FAILURE_REASONS,
            ),
            (
                agreement.AGREEMENT_TASK, agreement.AGREEMENT_QUEUE,
                agreement.AGREEMENT_TABLE, agreement.AGREEMENT_MAP_DIRECTORY,
                agreement.AGREEMENT_MAP_RECORD_NAME, agreement.AGREEMENT_RECORD_NAME,
                agreement.AGREEMENT_FAILURE_NAME, agreement.AGREEMENT_FAILURE_REASONS,
            ),
            "Fix: keep the host agreement names equal to the worker's values.",
        )

    def test_role_matches_the_store_and_runtime_names_match_the_render(self) -> None:
        role = next(spec for spec in ROLE_SPECS if spec.name == worker.WORKER_ROLE)
        self.assertEqual(
            role.secret_name, worker.WORKER_SECRET_NAME,
            "Fix: render the secret assigned to the worker database role.",
        )
        self.assertEqual(
            (
                worker.DATABASE_HOST_ENV,
                worker.DATABASE_PORT_ENV,
                worker.DATABASE_NAME_ENV,
                worker.DATABASE_ROLE_ENV,
                worker.PASSWORD_FILE_ENV,
                worker.CORPUS_DATABASE_HOST_ENV,
                worker.CORPUS_DATABASE_PORT_ENV,
                worker.CORPUS_DATABASE_NAME_ENV,
                worker.CORPUS_DATABASE_ROLE_ENV,
                worker.CORPUS_PASSWORD_FILE_ENV,
                worker.READER_DATABASE_HOST_ENV,
                worker.READER_DATABASE_PORT_ENV,
                worker.READER_DATABASE_NAME_ENV,
                worker.READER_DATABASE_ROLE_ENV,
                worker.READER_PASSWORD_FILE_ENV,
                worker.CONCURRENCY_ENV,
                worker.OPENSEARCH_URL_ENV,
                worker.OPENSEARCH_USER_ENV,
                worker.OPENSEARCH_PASSWORD_FILE_ENV,
                worker.QDRANT_URL_ENV,
                worker.QDRANT_KEY_FILE_ENV,
                worker.SERVING_CEILING_CHUNKS_ENV,
                worker.EMBED_URL_ENV,
                worker.EMBED_MODEL_ENV,
                worker.EMBED_SPACE_ENV,
                worker.EMBED_DIMENSIONS_ENV,
                worker.EMBED_KEY_FILE_ENV,
                worker.PARSE_SOCKETS_ENV,
                worker.PARSE_CLIENT_DIRECTORY_ENV,
            ),
            (
                settings.DATABASE_HOST_ENV,
                settings.DATABASE_PORT_ENV,
                settings.DATABASE_NAME_ENV,
                settings.DATABASE_ROLE_ENV,
                settings.PASSWORD_FILE_ENV,
                settings.CORPUS_DATABASE_HOST_ENV,
                settings.CORPUS_DATABASE_PORT_ENV,
                settings.CORPUS_DATABASE_NAME_ENV,
                settings.CORPUS_DATABASE_ROLE_ENV,
                settings.CORPUS_PASSWORD_FILE_ENV,
                settings.READER_DATABASE_HOST_ENV,
                settings.READER_DATABASE_PORT_ENV,
                settings.READER_DATABASE_NAME_ENV,
                settings.READER_DATABASE_ROLE_ENV,
                settings.READER_PASSWORD_FILE_ENV,
                settings.CONCURRENCY_ENV,
                settings.OPENSEARCH_URL_ENV,
                settings.OPENSEARCH_USER_ENV,
                settings.OPENSEARCH_PASSWORD_FILE_ENV,
                settings.QDRANT_URL_ENV,
                settings.QDRANT_KEY_FILE_ENV,
                settings.SERVING_CEILING_CHUNKS_ENV,
                settings.EMBED_URL_ENV,
                settings.EMBED_MODEL_ENV,
                settings.EMBED_SPACE_ENV,
                settings.EMBED_DIMENSIONS_ENV,
                settings.EMBED_KEY_FILE_ENV,
                settings.PARSE_SOCKETS_ENV,
                settings.PARSE_CLIENT_DIRECTORY_ENV,
            ),
            "Fix: keep the rendered environment names equal to worker settings.",
        )
        self.assertEqual(
            (
                worker.WORKER_RECOVERY_TASK,
                worker.WORKER_RECOVERY_QUEUE,
                worker.WORKER_RECOVERY_CRON,
            ),
            (tasks.RECOVERY_TASK, tasks.RECOVERY_QUEUE, tasks.RECOVERY_CRON),
            "Fix: keep the recovery identity equal to the registered task.",
        )
        self.assertEqual(
            worker.WORKER_VERIFY_TASK, "gideon.worker.tasks.verify",
            "Fix: keep the host command's verify task name at the worker's entry.",
        )
        self.assertEqual(
            worker.WORKER_VERIFY_QUEUE, "verify",
            "Fix: send the host's verify job to its worker queue.",
        )
        self.assertEqual(
            worker.WORKER_MIGRATION_STEM, "0007_procrastinate_queue",
            "Fix: point the host command at the installed queue migration.",
        )
        self.assertEqual(
            worker.WORKER_CONCURRENCY, 4,
            "Fix: restore the worker's starting concurrency.",
        )
        self.assertEqual(
            (
                worker.WORKER_DATABASE_HOST,
                worker.WORKER_DATABASE_PORT,
                worker.WORKER_DATABASE_NAME,
            ),
            ("postgres", 5432, "gideon"),
            "Fix: connect the worker to the rendered database endpoint.",
        )


class WorkerBlock(unittest.TestCase):
    def test_parse_settings_reach_every_socket_through_the_single_spool_mount(self) -> None:
        blocks = service_blocks(inputs())
        block = blocks[worker.WORKER_SERVICE_NAME]
        assert isinstance(block, Mapping)
        mounts = [volume.split(":") for volume in block["volumes"]]
        self.assertEqual(
            [mount for mount in mounts if Path(mount[1]).is_relative_to(parse.PARSE_SPOOL_ROOT)],
            [[str(parse.PARSE_SPOOL_ROOT), str(parse.PARSE_SPOOL_ROOT)]],
        )
        sockets = []
        for name in parse.parse_service_names():
            parsed = blocks[name]
            assert isinstance(parsed, Mapping)
            source, = [
                Path(mount.split(":")[0]) for mount in parsed["volumes"]
                if mount.split(":")[1] == str(parse.PARSE_SPOOL_MOUNT)
            ]
            socket = Path(parsed["environment"][parse.SOCKET_ENV]).relative_to(parse.PARSE_SPOOL_MOUNT)
            sockets.append(str(source / socket))
        environment = block["environment"]
        self.assertEqual(environment[worker.PARSE_SOCKETS_ENV].split(","), sockets)
        self.assertEqual(Path(environment[worker.PARSE_CLIENT_DIRECTORY_ENV]), parse.PARSE_CLIENT_DIRECTORY)
        self.assertTrue(Path(environment[worker.PARSE_CLIENT_DIRECTORY_ENV]).is_relative_to(parse.PARSE_SPOOL_ROOT))

    def test_production_corpus_connection_uses_the_queue_coordinates(self) -> None:
        for rendered_inputs in (inputs(EXAMPLE), inputs(SECOND), inputs(EXAMPLE, no_gpu=True)):
            with self.subTest(site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu):
                block = service_blocks(rendered_inputs)[worker.WORKER_SERVICE_NAME]
                assert isinstance(block, Mapping)
                environment = block["environment"]
                assert isinstance(environment, Mapping)
                for corpus, queue in (
                    (worker.CORPUS_DATABASE_HOST_ENV, worker.DATABASE_HOST_ENV),
                    (worker.CORPUS_DATABASE_PORT_ENV, worker.DATABASE_PORT_ENV),
                    (worker.CORPUS_DATABASE_NAME_ENV, worker.DATABASE_NAME_ENV),
                    (worker.CORPUS_DATABASE_ROLE_ENV, worker.DATABASE_ROLE_ENV),
                    (worker.CORPUS_PASSWORD_FILE_ENV, worker.PASSWORD_FILE_ENV),
                ):
                    self.assertEqual(environment[corpus], environment[queue])

    def test_definition_and_block_on_each_host_kind(self) -> None:
        self.assertEqual(caselaw.MODELS_ROOT, weights.MODELS_ROOT)
        definition = next(
            service for service in SERVICES if service.name == worker.WORKER_SERVICE_NAME
        )
        self.assertIsInstance(
            definition, WorkerService,
            "Fix: register the worker's service definition.",
        )
        self.assertEqual(
            definition.sources,
            (
                "gideon/worker", "gideon/parse", "gideon/host/cas.py", "gideon/host/sysio.py",
                "gideon/host/report.py", "gideon/casecite", "gideon/extraction",
                "gideon/host/index/sample.py", "gideon/host/index/header.py",
                "gideon/host/index/matterslayout.py",
                "gideon/host/owuitables.py", "gideon/host/owuifeedbackshapes.py",
            ),
            "Fix: declare the worker package and its store dependencies.",
        )
        self.assertFalse(
            definition.store, "Fix: start the worker after store convergence."
        )
        self.assertTrue(definition.swap, "Fix: retain the worker's default swap policy.")
        self.assertIsNone(
            definition.slow_start_seconds,
            "Fix: leave worker startup to the healthcheck's start period.",
        )
        for rendered_inputs in (inputs(), inputs(SECOND), inputs(no_gpu=True), trial_inputs()):
            with self.subTest(
                site=rendered_inputs.site.hostname,
                profile=rendered_inputs.profile.name,
                no_gpu=rendered_inputs.no_gpu,
            ):
                self.assertTrue(
                    definition.applies(rendered_inputs),
                    "Fix: render the worker on every host kind.",
                )
                self.assertIn(
                    worker.WORKER_SERVICE_NAME, service_names(rendered_inputs),
                    "Fix: include the worker in each rendered Compose project.",
                )
                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                blocks = service_blocks(rendered_inputs)
                block = blocks[worker.WORKER_SERVICE_NAME]
                assert isinstance(block, Mapping)
                row = rendered_inputs.profile.memory_row(worker.WORKER_SERVICE_NAME)
                assert row is not None
                internal_peers = tuple(
                    name for name, candidate in blocks.items()
                    if name != worker.WORKER_SERVICE_NAME and isinstance(candidate, Mapping)
                    and INTERNAL_NETWORK_NAME in candidate.get("networks", ())
                )
                self.assertIn("prometheus", internal_peers)
                space = rendered_inputs.profile.embedding_space
                embed = rendered_inputs.profile.model(EMBED.role)
                assert space is not None and embed is not None
                self.assertEqual(
                    block,
                    {
                        "image": reference(
                            target, image_pin(rendered_inputs, API_IMAGE_NAME)
                        ),
                        "restart": "unless-stopped",
                        "command": ["python", "-m", "gideon.worker"],
                        "working_dir": API_WORKING_DIRECTORY,
                        "volumes": [
                            f"{rendered_inputs.checkout}/gideon:{API_MOUNT_TARGET}:ro",
                            f"{worker.SNAPSHOTS_ROOT}:{worker.SNAPSHOTS_ROOT}",
                            f"{worker.WORK_ROOT}:{worker.WORK_ROOT}",
                            f"{cas.ROOT}:{cas.ROOT}",
                            f"{weights.MODELS_ROOT}:{weights.MODELS_ROOT}:ro",
                            f"{parse.PARSE_SPOOL_ROOT}:{parse.PARSE_SPOOL_ROOT}",
                        ],
                        "read_only": True,
                        "group_add": [str(rendered_inputs.facts.service_gid)],
                        "secrets": [
                            worker.WORKER_SECRET_NAME, OPENSEARCH_PASSWORD_SECRET_NAME,
                            QDRANT_SECRET_NAME, EMBED_SECRET_NAME, worker.READER_SECRET_NAME,
                        ],
                        "environment": {
                            worker.DATABASE_HOST_ENV: worker.WORKER_DATABASE_HOST,
                            worker.DATABASE_PORT_ENV: str(worker.WORKER_DATABASE_PORT),
                            worker.DATABASE_NAME_ENV: worker.WORKER_DATABASE_NAME,
                            worker.DATABASE_ROLE_ENV: worker.WORKER_ROLE,
                            worker.PASSWORD_FILE_ENV: (
                                f"/run/secrets/{worker.WORKER_SECRET_NAME}"
                            ),
                            worker.CORPUS_DATABASE_HOST_ENV: worker.WORKER_DATABASE_HOST,
                            worker.CORPUS_DATABASE_PORT_ENV: str(worker.WORKER_DATABASE_PORT),
                            worker.CORPUS_DATABASE_NAME_ENV: worker.WORKER_DATABASE_NAME,
                            worker.CORPUS_DATABASE_ROLE_ENV: worker.WORKER_ROLE,
                            worker.CORPUS_PASSWORD_FILE_ENV: (
                                f"/run/secrets/{worker.WORKER_SECRET_NAME}"
                            ),
                            worker.READER_DATABASE_HOST_ENV: worker.WORKER_DATABASE_HOST,
                            worker.READER_DATABASE_PORT_ENV: str(worker.WORKER_DATABASE_PORT),
                            worker.READER_DATABASE_NAME_ENV: worker.READER_DATABASE_NAME,
                            worker.READER_DATABASE_ROLE_ENV: worker.READER_ROLE,
                            worker.READER_PASSWORD_FILE_ENV: f"/run/secrets/{worker.READER_SECRET_NAME}",
                            worker.CONCURRENCY_ENV: str(worker.WORKER_CONCURRENCY),
                            worker.UPLOAD_STORE_ROOT_ENV: str(cas.ROOT),
                            worker.OPENSEARCH_URL_ENV: f"http://{OPENSEARCH_SERVICE_NAME}:{OPENSEARCH_REST_PORT}",
                            worker.OPENSEARCH_USER_ENV: OPENSEARCH_USER,
                            worker.OPENSEARCH_PASSWORD_FILE_ENV: f"/run/secrets/{OPENSEARCH_PASSWORD_SECRET_NAME}",
                            worker.QDRANT_URL_ENV: qdrant_rest_url(),
                            worker.QDRANT_KEY_FILE_ENV: f"/run/secrets/{QDRANT_SECRET_NAME}",
                            worker.SERVING_CEILING_CHUNKS_ENV: str(
                                rendered_inputs.profile.chunk_guards.serving_ceiling_chunks
                            ),
                            worker.EMBED_URL_ENV: f"http://{EMBED.service_name}:{EMBED.port}",
                            worker.EMBED_KEY_FILE_ENV: f"/run/secrets/{EMBED_SECRET_NAME}",
                            worker.EMBED_MODEL_ENV: embed.serve.served_name,
                            worker.EMBED_SPACE_ENV: header.embedding_space(space.id, header.RELEASE_HEADER),
                            worker.EMBED_DIMENSIONS_ENV: str(space.dimensions),
                            worker.PARSE_SOCKETS_ENV: ",".join(
                                str(path / parse.PARSE_SOCKET_NAME) for path in parse.parse_spool_paths()
                            ),
                            worker.PARSE_CLIENT_DIRECTORY_ENV: str(parse.PARSE_CLIENT_DIRECTORY),
                            "HTTPS_PROXY": egress_proxy_url(),
                            "HTTP_PROXY": egress_proxy_url(),
                            "NO_PROXY": ",".join(internal_peers),
                            "TZ": rendered_inputs.site.office.timezone,
                        },
                        "labels": {
                            WORKER_SOURCES_DIGEST_LABEL: rendered_inputs.source_digests[
                                worker.WORKER_SERVICE_NAME
                            ]
                        },
                        "stop_grace_period": "20s",
                        "healthcheck": dict(WORKER_HEALTHCHECK),
                        "networks": [INTERNAL_NETWORK_NAME],
                        "mem_limit": row.gb * GIGABYTE,
                    },
                    "Fix: restore the worker's reviewed Compose block.",
                )
                self.assertEqual(
                    block["healthcheck"],
                    {
                        "test": ["CMD", "python", "-m", "gideon.worker.health"],
                        "interval": "30s",
                        "timeout": "10s",
                        "retries": 3,
                        "start_period": "30s",
                    },
                    "Fix: run the worker heartbeat probe with its reviewed bounds.",
                )
                for absent in ("ports", "depends_on", "user", "tmpfs", "memswap_limit"):
                    self.assertNotIn(
                        absent, block,
                        f"Fix: remove {absent} from the worker's Compose block.",
                    )

    def test_embed_identity_absent_without_space_or_model(self) -> None:
        base = inputs(no_gpu=True)
        target = parse_registry(base.site.registry)
        assert target is not None
        for profile in (
            replace(base.profile, embedding_space=None),
            replace(base.profile, models=tuple(model for model in base.profile.models if model.role != EMBED.role)),
        ):
            with self.subTest(profile=profile):
                block = WorkerService().block(replace(base, profile=profile), target)
                environment = block["environment"]
                assert isinstance(environment, Mapping)
                self.assertEqual(
                    environment[worker.SERVING_CEILING_CHUNKS_ENV],
                    str(profile.chunk_guards.serving_ceiling_chunks),
                )
                for name in (worker.EMBED_MODEL_ENV, worker.EMBED_SPACE_ENV, worker.EMBED_DIMENSIONS_ENV):
                    self.assertNotIn(name, environment)

    def test_worker_source_change_recreates_only_the_worker(self) -> None:
        files = {**declared_source_files(), **artifact_source_files()}
        previous_digests = gather_source_digests(DirHost(files), ROOT)
        previous_inputs = replace(inputs(), source_digests=previous_digests)
        previous = render_all(previous_inputs)
        previous_compose = compose_digests(previous_inputs)
        applied = AppliedManifest(
            files={
                rendered_file.relative_path: {
                    "sha256": hashlib.sha256(rendered_file.content.encode()).hexdigest(),
                    "owners": list(rendered_file.owners),
                }
                for rendered_file in previous.files
            },
            services=previous_compose.services,
            top_level=previous_compose.top_level,
            top_level_parts=previous_compose.top_level_parts,
        )
        changed_files = dict(files)
        changed_files[str(ROOT / "gideon/worker/__init__.py")] += "\n# fixture change\n"
        current_digests = gather_source_digests(DirHost(changed_files), ROOT)
        current_inputs = replace(previous_inputs, source_digests=current_digests)
        judgment = recreate_judgment(
            render_all(current_inputs),
            applied,
            service_names(current_inputs),
            compose_digests(current_inputs),
        )
        self.assertEqual(
            judgment.services,
            (worker.WORKER_SERVICE_NAME,),
            "Fix: label the worker block with only its declared source digest.",
        )
        self.assertEqual(
            judgment.reasons(),
            (("changed compose block", (worker.WORKER_SERVICE_NAME,)),),
            "Fix: recreate the worker for its source digest change alone.",
        )


if __name__ == "__main__":
    unittest.main()
