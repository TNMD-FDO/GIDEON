"""The upload-fed generation's identity, store layout, and host boundary."""

import ast
import hashlib
import json
import os
import subprocess
import sys
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from derivedstores_fake import (
    LayoutStores,
    empty_store_secrets,
    matters_generation,
    matters_record_result,
)
from test_host_import_boundary import absolute_targets, iter_imports, violations
from test_index_record import row_for

from gideon.host import models, report, site
from gideon.host.index import matters, matterslayout, record
from gideon.host.render import worker
from gideon.host.render.opensearch import OPENSEARCH_SERVICE_NAME
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.services.worker import WorkerService
from gideon.host.sysio import Command, PathLike, RealHost
from gideon.worker import lexical

SPACE = "fixture-embedding-space"
DIMENSIONS = 123  # Fictitious profile width.
ROOT = Path(__file__).resolve().parent.parent
SITE_PATH = ROOT / "config/site.example.yaml"
RENDERED = "/fictitious-rendered"


class Layout(unittest.TestCase):
    def test_layout_number_holds_all_store_bodies(self) -> None:
        digests = {
            1: "718d29a870ab7c7777c4dc244d9b4e7e63cf75d19bdd57bb0c6c88874711e15f",
        }
        canonical = json.dumps(
            [matterslayout.INDEX_BODY, matterslayout.collection_body(DIMENSIONS), matterslayout.PAYLOAD_INDEXES],
            sort_keys=True, separators=(",", ":"),
        )
        self.assertEqual(
            hashlib.sha256(canonical.encode()).hexdigest(), digests[matterslayout.LAYOUT_NUMBER],
            "Move the layout number when any store body changes.",
        )

    def test_lexical_mapping_is_strict_and_uses_the_worker_citation_analyzer(self) -> None:
        body = matterslayout.INDEX_BODY
        self.assertEqual(body["settings"]["analysis"], lexical.INDEX_SETTINGS["analysis"])
        mapping = body["mappings"]
        self.assertEqual(mapping["dynamic"], "strict")
        self.assertEqual(mapping["_meta"], {"layout_number": matterslayout.LAYOUT_NUMBER})
        expected = {
            "text": {"type": "text", "analyzer": "citation"},
            **{key: {"type": "keyword"} for key in (
                "kb_id", "chunk_id", "doc_id", "content_hash",
                "doc_type", "profile", "section_type", "dupe_cluster",
            )},
            **{key: {"type": "integer"} for key in ("ordinal", "char_start", "char_end", "token_count")},
            "boilerplate": {"type": "boolean"},
        }
        self.assertEqual(mapping["properties"], expected)

    def test_vector_width_and_tenant_payload_indexes(self) -> None:
        for dimensions in (DIMENSIONS, DIMENSIONS + 1):
            body = matterslayout.collection_body(dimensions)
            self.assertEqual(body["vectors"], {
                "size": dimensions, "distance": "Cosine", "datatype": "float16", "on_disk": True,
            })
            self.assertEqual(body["hnsw_config"]["m"], 0)
            self.assertGreater(body["hnsw_config"]["payload_m"], 0)
            self.assertEqual(body["quantization_config"], {"scalar": {"type": "int8", "always_ram": True}})
        self.assertEqual(matterslayout.PAYLOAD_INDEXES, {
            "kb_id": {"type": "keyword", "is_tenant": True},
            **dict.fromkeys(("doc_id", "doc_type", "profile", "section_type", "dupe_cluster"), "keyword"),
        })

    def test_field_tuples_follow_the_store_bodies(self) -> None:
        self.assertEqual(matterslayout.LEXICAL_FIELDS, tuple(matterslayout.INDEX_BODY["mappings"]["properties"]))
        self.assertEqual(matterslayout.PAYLOAD_KEYS, (*matterslayout.PAYLOAD_INDEXES, "chunk_id", "boilerplate"))

    def test_layout_is_a_stdlib_only_worker_source(self) -> None:
        path = Path(matterslayout.__file__).resolve()
        self.assertIn(path.relative_to(ROOT).as_posix(), WorkerService.sources)
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in iter_imports(tree, module_level_only=False):
            for name in absolute_targets(node, path):
                self.assertIn(name.partition(".")[0], sys.stdlib_module_names)

    def test_host_import_boundary(self) -> None:
        self.assertEqual(violations(frozenset({Path(matters.__file__).resolve()}), module_level_only=False), [])


class Identity(unittest.TestCase):
    def test_name_and_hash_use_collection_layout_and_space(self) -> None:
        collection = matterslayout.COLLECTION_NAME
        self.assertEqual(collection, worker.UPLOAD_COLLECTION_NAMES[0])
        self.assertEqual(matters.generation_name(SPACE), f"{collection}__m{matterslayout.LAYOUT_NUMBER}__{SPACE}")
        canonical = f"{collection}\n{matterslayout.LAYOUT_NUMBER}\n{SPACE}\n"
        digest = matters.inputs_hash(SPACE)
        self.assertEqual(digest, hashlib.sha256(canonical.encode()).hexdigest())
        self.assertNotEqual(digest, matters.inputs_hash("another-fixture-space"))
        with patch.object(matters, "LAYOUT_NUMBER", matterslayout.LAYOUT_NUMBER + 1):
            self.assertNotEqual(digest, matters.inputs_hash(SPACE))

    def test_invalid_space_and_byte_limit(self) -> None:
        prefix = matters.generation_name("x").removesuffix("x")
        boundary = "x" * (254 - len(prefix.encode()))
        self.assertEqual(len(matters.generation_name(boundary).encode()), 254)
        for space in ("", "UPPER", "fixture__sample", "fixture--space", "fixture\n", boundary + "x"):
            with self.subTest(space=space), self.assertRaisesRegex(ValueError, "Fix:"):
                matters.generation_name(space)


class MattersHost(RealHost):
    """Answer record and store statements with persistent in-memory state."""

    def __init__(self, rows: Sequence[record.GenerationRow] = ()) -> None:
        self.rows = {row.gen_id: row for row in rows}
        self.stores = LayoutStores()
        self.files = dict(empty_store_secrets())
        self.files.update({
            str(SITE_PATH): SITE_PATH.read_text(),
            str(ROOT / "models.lock"): (ROOT / "models.lock").read_text(),
        })
        self.kill_after: str | None = None
        self.race_live: record.GenerationRow | None = None

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        name = os.fspath(path)
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None and env is None
        if self.race_live is not None and "LOCK TABLE public.index_generations" in input:
            self.rows[self.race_live.gen_id] = self.race_live
            self.race_live = None
        reply = matters_record_result(argv, input, RENDERED, rows=self.rows, events=self.stores.events)
        if reply is None:
            reply = self.stores.result(argv, input, RENDERED, files=self.files)
        assert reply is not None, argv
        if self.kill_after == self.stores.events[-1]:
            self.kill_after = None
            raise KeyboardInterrupt
        return reply


class Ensure(unittest.TestCase):
    def setUp(self) -> None:
        loaded_site = site.load_site(SITE_PATH)
        loaded_models = models.load_models_lock(ROOT / "models.lock")
        assert loaded_site.config is not None and loaded_models.lock is not None
        profile = models.select_profile(loaded_models.lock, loaded_site.config.hardware_profile)
        assert isinstance(profile, models.HardwareProfile) and profile.embedding_space is not None
        self.space = profile.embedding_space
        self.name = matters.generation_name(self.space.id)
        self.collection = matterslayout.COLLECTION_NAME
        self.lexical_read = f"{OPENSEARCH_SERVICE_NAME} GET /{self.name}/_mapping"
        self.dense_read = f"{QDRANT_SERVICE_NAME} GET /collections/{self.name}"
        self.dense_create = f"{QDRANT_SERVICE_NAME} PUT /collections/{self.name}"
        self.payload_create = f"{QDRANT_SERVICE_NAME} PUT /collections/{self.name}/index?wait=true"

    def ensure(self, host: MattersHost) -> matters.EnsureResult:
        return matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, command_path="apply")

    def assert_refused(self, host: MattersHost, problem: str, fix: str = "index report") -> None:
        result = self.ensure(host)
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(result.name, self.name)
        self.assertIn(self.name, result.clause)
        assert result.problem is not None
        self.assertIn(problem, result.problem.problem)
        self.assertIn(fix, result.problem.fix)
        self.assertIn(report.command("apply"), result.problem.fix)

    def assert_live(self, host: MattersHost) -> None:
        self.assertEqual(host.rows[self.name].state, "live")
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.assertEqual(host.stores.aliases[store][self.collection], (self.name,))
        self.assertEqual(host.stores.indices[self.name], matterslayout.INDEX_BODY)
        info = host.stores.collections[self.name]
        vector = matterslayout.collection_body(self.space.dimensions)
        self.assertEqual(info["config"]["params"]["vectors"], vector["vectors"])
        for field, schema in matterslayout.PAYLOAD_INDEXES.items():
            entry = info["payload_schema"][field]
            if isinstance(schema, str):
                self.assertEqual(entry["data_type"], schema)
            else:
                self.assertEqual(entry["data_type"], schema["type"])
                self.assertEqual(entry["params"], schema)

    def ready(self, state: str = "live") -> MattersHost:
        host = MattersHost()
        self.assertEqual(self.ensure(host).outcome, "created")
        host.rows[self.name] = matters_generation(self.space.id, state)
        host.stores.events.clear()
        host.stores.writes.clear()
        return host

    def test_first_creation_checks_tenant_schema_before_make_live_and_aliases(self) -> None:
        base = row_for()
        corpus = replace(
            base, state="live", dense_built_at=base.lexical_built_at,
            built_at=base.lexical_built_at, promoted_at=base.lexical_built_at,
        )
        host = MattersHost([corpus])
        result = self.ensure(host)
        self.assertEqual(result, matters.EnsureResult(self.name, "created"))
        self.assertIn(self.name, result.clause)
        self.assertIn("created and live", result.clause)
        self.assert_live(host)
        self.assertEqual(host.rows[corpus.gen_id], corpus)
        self.assertEqual(host.stores.events, [
            "record read", "record insert", self.lexical_read, self.dense_read,
            f"{OPENSEARCH_SERVICE_NAME} PUT /{self.name}", self.dense_create, self.dense_read,
            *[self.payload_create for _ in matterslayout.PAYLOAD_INDEXES], self.dense_read, "record make live",
            f"{OPENSEARCH_SERVICE_NAME} GET /_alias/{self.collection}", f"{QDRANT_SERVICE_NAME} GET /aliases",
            f"{OPENSEARCH_SERVICE_NAME} POST /_aliases", f"{QDRANT_SERVICE_NAME} POST /collections/aliases",
        ])
        self.assertEqual(host.stores.writes[:2], [
            (OPENSEARCH_SERVICE_NAME, "PUT", f"/{self.name}", matterslayout.INDEX_BODY),
            (QDRANT_SERVICE_NAME, "PUT", f"/collections/{self.name}", matterslayout.collection_body(self.space.dimensions)),
        ])
        self.assertEqual([body for _, _, path, body in host.stores.writes if path.endswith("/index?wait=true")], [
            {"field_name": field, "field_schema": schema} for field, schema in matterslayout.PAYLOAD_INDEXES.items()
        ])

    def test_live_rerun_writes_nothing_and_converges_stale_aliases(self) -> None:
        host = self.ready()
        result = self.ensure(host)
        self.assertEqual(result, matters.EnsureResult(self.name, "live"))
        self.assertIn("aliases converged", result.clause)
        self.assertEqual(host.stores.writes, [])
        self.assertEqual(host.stores.events, [
            "record read", self.lexical_read, self.dense_read,
            f"{OPENSEARCH_SERVICE_NAME} GET /_alias/{self.collection}", f"{QDRANT_SERVICE_NAME} GET /aliases",
        ])
        host.stores.aliases = {
            OPENSEARCH_SERVICE_NAME: {self.collection: ("fictitious-old-generation",)},
        }
        host.stores.events.clear()
        self.assertEqual(self.ensure(host).outcome, "live")
        self.assert_live(host)
        self.assertEqual([method for _, method, _, _ in host.stores.writes], ["POST", "POST"])
        self.assertNotIn("record make live", host.stores.events)

    def test_live_absence_in_either_store_refuses_without_creating(self) -> None:
        for lexical_present, dense_present in ((False, True), (True, False), (False, False)):
            with self.subTest(lexical=lexical_present, dense=dense_present):
                host = self.ready()
                if not lexical_present:
                    del host.stores.indices[self.name]
                if not dense_present:
                    del host.stores.collections[self.name]
                self.assert_refused(host, "live generation absent", "restore")
                self.assertEqual(host.stores.writes, [])
                self.assertEqual(host.rows[self.name].state, "live")

    @staticmethod
    def seed_live_objects(host: "MattersHost", name: str) -> None:
        host.stores.indices[name] = matterslayout.INDEX_BODY
        host.stores.collections[name] = {"config": {}, "payload_schema": {}}

    def test_another_live_generation_leaves_the_new_one_building(self) -> None:
        old = matters_generation("fictitious-older-space", "live")
        host = MattersHost([old])
        self.seed_live_objects(host, old.gen_id)
        host.stores.aliases = {
            store: {self.collection: ()} for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME)
        }
        for first in (True, False):
            with self.subTest(first=first):
                result = self.ensure(host)
                self.assertEqual(result, matters.EnsureResult(self.name, "building"))
                self.assertIn("another generation is live", result.clause)
                self.assertEqual(host.rows[self.name].state, "building")
                self.assertIn(self.name, host.stores.indices)
                self.assertEqual(set(host.stores.collections[self.name]["payload_schema"]), set(matterslayout.PAYLOAD_INDEXES))
                for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
                    self.assertEqual(host.stores.aliases[store][self.collection], (old.gen_id,))
                self.assertNotIn("record make live", host.stores.events)
                if not first:
                    self.assertEqual(host.stores.writes, [])
                host.stores.writes.clear()

    def test_another_live_generation_absent_from_a_store_refuses_before_any_alias(self) -> None:
        old = matters_generation("fictitious-older-space", "live")
        for absent in ("indices", "collections"):
            with self.subTest(absent=absent):
                host = MattersHost([old])
                self.seed_live_objects(host, old.gen_id)
                del getattr(host.stores, absent)[old.gen_id]
                result = self.ensure(host)
                self.assertEqual(result.outcome, "refused")
                assert result.problem is not None
                store = "opensearch" if absent == "indices" else "qdrant"
                self.assertEqual(result.problem.problem, f"{old.gen_id}: live generation absent in {store}")
                self.assertIn("docs/runbooks/backup-restore.md §4", result.problem.fix)
                self.assertNotIn("--from staging", result.problem.fix)
                self.assertEqual(host.rows[self.name].state, "building")
                self.assertFalse(any("_aliases" in event for event in host.stores.events))

    def test_lost_make_live_race_reports_building_without_pointing_aliases(self) -> None:
        host = MattersHost()
        other = matters_generation("fictitious-racing-space", "live")
        host.race_live = other
        self.assertEqual(self.ensure(host), matters.EnsureResult(self.name, "building"))
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertEqual(host.rows[other.gen_id].state, "live")
        self.assertFalse(any(host.stores.aliases.values()))

    def test_retired_failed_and_multiple_live_rows_refuse_before_store_requests(self) -> None:
        for state in ("retired", "failed", "built"):
            host = MattersHost([matters_generation(self.space.id, state)])
            self.assert_refused(host, f"generation is {state}")
            self.assertEqual(host.stores.events, ["record read"])
        host = MattersHost([
            matters_generation(self.space.id, "live"), matters_generation("fixture-other-space", "live"),
        ])
        self.assert_refused(host, "multiple live generations")
        self.assertEqual(host.stores.events, ["record read"])

    def test_bad_profile_and_mismatched_identity_refuse_before_store_requests(self) -> None:
        host = MattersHost()
        del host.files[str(ROOT / "models.lock")]
        result = self.ensure(host)
        self.assertEqual(result.outcome, "refused")
        self.assertIsNone(result.name)
        assert result.problem is not None
        self.assertIn("models.lock", result.problem.problem)
        self.assertIn(report.command("apply"), result.problem.fix)
        self.assertEqual(host.stores.events, [])

        row = matters_generation(self.space.id)
        for invalid in (
            replace(row, inputs_hash=matters.inputs_hash("fixture-other-space")),
            replace(row, embedding_space="fixture-other-space"),
            replace(row, gen_id=matters.generation_name("fixture-other-space")),
        ):
            with self.subTest(row=invalid):
                host = MattersHost([invalid])
                self.assert_refused(host, "generation identity differs")
                self.assertEqual(host.stores.events, ["record read"])

    def test_different_layout_or_configuration_refuses_without_overwrite(self) -> None:
        for state in ("building", "live"):
            for section, key in (
                ("params", "vectors"), ("hnsw_config", "payload_m"), ("quantization_config", "scalar"),
            ):
                with self.subTest(state=state, section=section, key=key):
                    host = self.ready(state)
                    host.stores.collections[self.name]["config"][section][key] = "fictitious-different-value"
                    self.assert_refused(host, "qdrant configuration differs")
                    self.assertEqual(host.stores.writes, [])
                    self.assertNotIn("record make live", host.stores.events)
            host = self.ready(state)
            host.stores.indices[self.name]["mappings"]["_meta"]["layout_number"] = matterslayout.LAYOUT_NUMBER + 1
            self.assert_refused(host, "opensearch layout number differs")
            self.assertEqual(host.stores.writes, [])

    def test_missing_live_indexes_and_different_indexes_refuse_without_writes(self) -> None:
        for field in matterslayout.PAYLOAD_INDEXES:
            with self.subTest(field=field):
                host = self.ready()
                del host.stores.collections[self.name]["payload_schema"][field]
                self.assert_refused(host, field)
                self.assertEqual(host.stores.writes, [])
        for state in ("building", "live"):
            for change in ({"data_type": "integer"}, {"params": {"type": "keyword", "is_tenant": False}},
                           {"params": {"type": "keyword"}}, {"params": {"type": "keyword", "is_tenant": 1}}):
                with self.subTest(state=state, change=change):
                    host = self.ready(state)
                    host.stores.collections[self.name]["payload_schema"]["kb_id"].update(change)
                    self.assert_refused(host, "payload index kb_id differs")
                    self.assertEqual(host.stores.writes, [])

    def test_kill_after_record_insert_resumes_the_building_row(self) -> None:
        host = MattersHost()
        host.kill_after = "record insert"
        with self.assertRaises(KeyboardInterrupt):
            self.ensure(host)
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertEqual(host.stores.writes, [])
        self.assertEqual(self.ensure(host).outcome, "created")
        self.assert_live(host)
        self.assertEqual(host.stores.events.count("record insert"), 1)

    def test_kills_after_collection_creation_or_one_payload_index_resume_missing_indexes(self) -> None:
        for kill_after in (self.dense_create, self.payload_create):
            with self.subTest(kill_after=kill_after):
                host = MattersHost()
                host.kill_after = kill_after
                with self.assertRaises(KeyboardInterrupt):
                    self.ensure(host)
                self.assertEqual(host.rows[self.name].state, "building")
                self.assertIn(self.name, host.stores.indices)
                self.assertIn(self.name, host.stores.collections)
                present = set(host.stores.collections[self.name]["payload_schema"])
                self.assertEqual(len(present), int(kill_after == self.payload_create))
                host.stores.writes.clear()
                host.stores.events.clear()
                self.assertEqual(self.ensure(host).outcome, "created")
                self.assert_live(host)
                self.assertEqual([
                    body for _, method, _, body in host.stores.writes if method == "PUT"
                ], [
                    {"field_name": field, "field_schema": schema}
                    for field, schema in matterslayout.PAYLOAD_INDEXES.items() if field not in present
                ])
                promoted = host.stores.events.index("record make live")
                self.assertEqual(host.stores.events[promoted - 1], self.dense_read)

    def test_completed_payload_write_without_tenant_readback_refuses_promotion(self) -> None:
        host = MattersHost()
        host.stores.unconfirmed_fields.add("kb_id")
        self.assert_refused(host, "payload index kb_id could not be confirmed")
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertNotIn("record make live", host.stores.events)
        self.assertFalse(any(host.stores.aliases.values()))
        host.stores.unconfirmed_fields.clear()
        host.stores.writes.clear()
        self.assertEqual(self.ensure(host).outcome, "created")
        self.assert_live(host)
        self.assertEqual([body for _, method, _, body in host.stores.writes if method == "PUT"], [
            {"field_name": "kb_id", "field_schema": matterslayout.PAYLOAD_INDEXES["kb_id"]},
        ])
