"""The upload-fed generation's identity, store layout, and host boundary."""

import ast
import hashlib
import json
import os
import subprocess
import sys
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal
from unittest.mock import patch

from derivedstores_fake import (
    LayoutStores,
    empty_store_secrets,
    matters_generation,
    matters_record_result,
)
from forms_harness import command_form
from test_host_import_boundary import absolute_targets, iter_imports, violations
from test_index_record import row_for

from gideon.host import backupset, models, report, site
from gideon.host.index import bindingcheck, guards, matters, matterslayout, record, room
from gideon.host.render import worker
from gideon.host.render.opensearch import OPENSEARCH_SERVICE_NAME
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.services.worker import WorkerService
from gideon.host.sysio import Command, PathLike, RealHost
from gideon.turn.generation import matters_generation_name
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
        self.fail_event: str | None = None
        self.asked = 0
        self.bindings: list[list[object]] = []
        self.figures: list[dict[str, int]] = []
        self.reserved = 0

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        name = os.fspath(path)
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        if self.files.pop(os.fspath(path), None) is None and not missing_ok:
            raise FileNotFoundError(path)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None and env is None
        if self.race_live is not None and "LOCK TABLE public.index_generations" in input:
            self.rows[self.race_live.gen_id] = self.race_live
            self.race_live = None
        reply: subprocess.CompletedProcess[str] | None
        if "RETURNING row_to_json(generation)" in input:
            name = input.splitlines()[0].removeprefix("\\set v_name '").removesuffix("'")
            row = self.rows[name]
            if "fill_begun" in input:
                clear = input.splitlines()[1] == "\\set v_clear 'true'"
                begun = 0 if clear else row.counts.get("fill_begun", 0) + 1
                row = replace(row, counts={**row.counts, "fill_begun": begun})
                self.stores.events.append("clear pass" if clear else "begin pass")
            elif "fill_checked_at" in input:
                figures = json.loads(input.splitlines()[1].removeprefix("\\set v_figures '").removesuffix("'"))
                self.figures.append(figures)
                row = replace(row, counts={**row.counts, **figures, "fill_checked_at": 42})
                self.stores.events.append("record fill")
            else:
                assert row.state == "building"
                row = replace(matters_generation(row.embedding_space, "built"), counts=row.counts)
                self.stores.events.append("record built")
            self.rows[name] = row
            reply = subprocess.CompletedProcess(list(argv), 0, json.dumps(asdict(row)), "")
        elif "/points/count HTTP/" in input and "filter" not in input:
            self.stores.events.append("point count")
            body = json.dumps({"result": {"count": len(self.stores.points)}})
            response = f"HTTP/1.0 200 OK\r\ncontent-length: {len(body)}\r\n\r\n{body}"
            reply = subprocess.CompletedProcess(list(argv), 0, response, "")
        elif "FROM public.search_room" in input:
            self.stores.events.append("room read")
            snapshot = {"reserved_chunks": self.reserved, "release_count": 0, "holds": []}
            reply = subprocess.CompletedProcess(list(argv), 0, json.dumps(snapshot), "")
        elif "SELECT count(*) FROM (" in input and "procrastinate_jobs" in input:
            self.stores.events.append("outstanding")
            reply = subprocess.CompletedProcess(list(argv), 0, "0", "")
        elif "promotion_outcome" in input:
            payload = json.loads(input.splitlines()[0].removeprefix("\\set v_payload '").removesuffix("'"))
            name = payload["name"]
            assert payload["collection"] == matterslayout.COLLECTION_NAME and self.rows[name].state == "built"
            retired = [row.gen_id for row in self.rows.values() if row.state == "live" and row.collection == payload["collection"]]
            for old in retired:
                self.rows[old] = replace(self.rows[old], state="retired", retired_at=self.rows[old].created_at)
            live = matters_generation(self.rows[name].embedding_space, "live")
            self.rows[name] = replace(live, counts=self.rows[name].counts)
            self.stores.events.append("record switch")
            reply = subprocess.CompletedProcess(list(argv), 0, json.dumps({"promoted_at": live.promoted_at, "retired": retired}), "")
        elif "binding_switch_asks" in input:
            self.stores.events.append("switch ask")
            reply = subprocess.CompletedProcess(list(argv), 0, str(self.asked), "")
        elif "binding_fill(" in input:
            self.stores.events.append("ask fill")
            reply = subprocess.CompletedProcess(list(argv), 0, "1", "")
        else:
            reply = matters_record_result(argv, input, RENDERED, rows=self.rows, events=self.stores.events)
        if reply is None:
            reply = self.stores.result(argv, input, RENDERED, files=self.files)
        assert reply is not None, argv
        if self.stores.events[-1] == self.fail_event:
            reply.returncode = 3
            reply.stderr = "fictitious private record error"
        elif self.stores.events[-1] == "record bindings":
            reply.stdout = "".join(json.dumps(row) + "\n" for row in self.bindings)
        elif self.stores.events[-1] == "record ask":
            reply.stdout = f"{self.asked}\n"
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
        self.profile = profile
        self.space = profile.embedding_space
        self.name = matters.generation_name(self.space.id)
        self.collection = matterslayout.COLLECTION_NAME
        self.lexical_read = f"{OPENSEARCH_SERVICE_NAME} GET /{self.name}/_mapping"
        self.dense_read = f"{QDRANT_SERVICE_NAME} GET /collections/{self.name}"
        self.dense_create = f"{QDRANT_SERVICE_NAME} PUT /collections/{self.name}"
        self.payload_create = f"{QDRANT_SERVICE_NAME} PUT /collections/{self.name}/index?wait=true"

    def ensure(self, host: MattersHost, *, carry_check: bool = False) -> matters.EnsureResult:
        return matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, command_path="apply", carry_check=carry_check)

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

    def test_whole_pass_records_figures_before_the_guard_and_clears_after_the_flip(self) -> None:
        host = self.ready("built")
        host.stores.aliases.clear()
        host.bindings = [["fictitious-tenant", "c" * 64, "indexed", 1]]
        host.stores.points = [{"kb_id": "fictitious-tenant", "doc_id": "c" * 64}]
        host.stores.documents = host.stores.points.copy()

        def proceed() -> Literal["proceed"]:
            self.assertEqual(host.rows[self.name].state, "built")
            self.assertEqual(host.rows[self.name].counts["fill_whole"], 1)
            self.assertEqual(host.rows[self.name].counts["fill_begun"], 1)
            host.stores.events.append("corpus check")
            return "proceed"

        result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unattended=True, before_guard=proceed)
        self.assertEqual(result.outcome, "switched", result.problem)
        self.assertEqual(host.rows[self.name].counts["fill_begun"], 0)
        events = host.stores.events
        record_events = [event for event in events if not event.startswith((OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME))]
        self.assertEqual(record_events, [
            "record read", "outstanding", "begin pass", "record bindings", "record jobs", "record fill",
            "corpus check", "record read", "room read", "point count", "record switch", "clear pass", "switch ask",
        ])
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.assertEqual(host.stores.aliases[store][self.collection], (self.name,))

    def test_short_candidate_asks_once_and_leaves_the_old_targets_in_place(self) -> None:
        host = self.ready("built")
        previous = matters_generation("fictional-previous-space", "live")
        host.rows[previous.gen_id] = previous
        self.seed_live_objects(host, previous.gen_id)
        for aliases in host.stores.aliases.values():
            aliases[self.collection] = (previous.gen_id,)
        original = {store: entries.copy() for store, entries in host.stores.aliases.items()}
        host.bindings = [["fixture-tenant", "c" * 64, "indexed", 1]]
        result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unattended=True, before_guard=self.fail)
        self.assertEqual((result.outcome, result.reason), ("filling", "work"), result.problem)
        self.assertEqual(host.rows[self.name].state, "built")
        self.assertEqual(host.rows[self.name].counts["fill_begun"], 0)
        self.assertEqual(host.rows[self.name].counts["fill_asked"], 1)
        self.assertEqual(host.rows[previous.gen_id], previous)
        self.assertEqual(host.stores.aliases, original)
        self.assertNotIn("switch ask", host.stores.events)
        self.assertNotIn("room read", host.stores.events)

    def test_unattended_leaves_the_restore_and_the_first_build_to_apply(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        for state, marked in (("live", True), ("building", True), ("building", False)):
            with self.subTest(state=state, marked=marked):
                row = matters_generation(self.space.id, state)
                host = MattersHost([row])
                if marked:
                    host.files[str(marker)] = "restored"
                result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unattended=True, unchecked_marker=marker)
                self.assertEqual(result.outcome, "apply", result.problem)
                self.assertIn("apply", result.clause)
                self.assertEqual(host.exists(marker), marked)
                self.assertEqual(host.stores.events, ["record read"])
                self.assertEqual(host.rows, {self.name: row})
                manual = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unchecked_marker=marker)
                self.assertEqual(manual.outcome, "made-live", manual.problem)
                self.assertFalse(host.exists(marker))
                self.assert_live(host)
                self.assertIn("record make live", host.stores.events)
                self.assertEqual("record hold" in host.stores.events, state == "live")

    def test_missing_store_objects_require_apply_until_a_person_creates_them(self) -> None:
        for absent in ("opensearch", "qdrant", "payload"):
            with self.subTest(absent=absent):
                host = self.ready("built")
                if absent == "opensearch":
                    del host.stores.indices[self.name]
                elif absent == "qdrant":
                    del host.stores.collections[self.name]
                else:
                    host.stores.collections[self.name]["payload_schema"] = {}
                result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unattended=True)
                assert result.problem is not None
                self.assertIn(absent, result.problem.problem)
                self.assertIn("apply", result.problem.fix)
                self.assertFalse(host.stores.writes)
                self.assertEqual(host.rows[self.name].state, "built")
                self.assertEqual(host.rows[self.name].counts["fill_begun"], 1)
                manual = self.ensure(host)
                self.assertEqual(manual.outcome, "switched", manual.problem)
                self.assertTrue(host.stores.writes)
                self.assertEqual(host.rows[self.name].counts["fill_begun"], 0)

    def test_first_creation_checks_tenant_schema_before_make_live_and_aliases(self) -> None:
        base = row_for()
        corpus = replace(
            base, state="live", dense_built_at=base.lexical_built_at,
            built_at=base.lexical_built_at, promoted_at=base.lexical_built_at,
        )
        host = MattersHost([corpus])
        result = self.ensure(host)
        points = bindingcheck.summarize(bindingcheck.Judgement({}, 0, 0))
        self.assertEqual(result, matters.EnsureResult(self.name, "created", points=points))
        self.assertIn(self.name, result.clause)
        self.assertIn("created and live", result.clause)
        self.assertEqual(result.clause, f"matters {self.name}: created and live; {bindingcheck.binding_clause(points)}")
        self.assert_live(host)
        self.assertEqual(host.rows[corpus.gen_id], corpus)
        self.assertEqual(host.stores.events, [
            "record read", "record insert", self.lexical_read, self.dense_read,
            f"{OPENSEARCH_SERVICE_NAME} PUT /{self.name}", self.dense_create, self.dense_read,
            *[self.payload_create for _ in matterslayout.PAYLOAD_INDEXES], self.dense_read,
            f"{QDRANT_SERVICE_NAME} POST /collections/{self.name}/points/scroll",
            f"{OPENSEARCH_SERVICE_NAME} POST /{self.name}/_refresh",
            f"{OPENSEARCH_SERVICE_NAME} POST /{self.name}/_search",
            "record bindings", "record jobs", "record make live",
            f"{OPENSEARCH_SERVICE_NAME} GET /_alias/{self.collection}", f"{QDRANT_SERVICE_NAME} GET /aliases",
            f"{OPENSEARCH_SERVICE_NAME} POST /_aliases", f"{QDRANT_SERVICE_NAME} POST /collections/aliases",
            "record ask",
        ])
        self.assertEqual(host.stores.writes[:2], [
            (OPENSEARCH_SERVICE_NAME, "PUT", f"/{self.name}", matterslayout.INDEX_BODY),
            (QDRANT_SERVICE_NAME, "PUT", f"/collections/{self.name}", matterslayout.collection_body(self.space.dimensions)),
        ])
        self.assertEqual([body for _, _, path, body in host.stores.writes if path.endswith("/index?wait=true")], [
            {"field_name": field, "field_schema": schema} for field, schema in matterslayout.PAYLOAD_INDEXES.items()
        ])

    def test_standing_build_repairs_points_before_promotion_then_reports_the_live_ask(self) -> None:
        host = MattersHost([matters_generation(self.space.id)])
        private = "a" * 64
        host.stores.points = [{"kb_id": "fictitious-matter", "doc_id": private}]
        host.stores.documents = list(host.stores.points)
        host.asked = 2
        result = self.ensure(host)
        self.assert_live(host)
        self.assertEqual(result.outcome, "made-live")
        self.assertIsNone(result.problem)
        self.assertIsNone(result.held_problem)
        assert result.points is not None
        self.assertEqual((result.points.unbound, result.points.dense_deleted, result.points.lexical_deleted), (1, 1, 1))
        self.assertEqual(result.points.asked, host.asked)
        self.assertEqual(result.clause, f"matters {self.name}: made live; {bindingcheck.binding_clause(result.points)}")
        self.assertNotIn(private, repr(result))
        self.assertEqual((host.stores.points, host.stores.documents), ([], []))
        promoted = host.stores.events.index("record make live")
        self.assertEqual(host.stores.events[promoted - 2:promoted], [
            f"{QDRANT_SERVICE_NAME} POST /collections/{self.name}/points/count",
            f"{OPENSEARCH_SERVICE_NAME} POST /{self.name}/_count",
        ])
        self.assertEqual(host.stores.events[-3:], [
            f"{OPENSEARCH_SERVICE_NAME} POST /_aliases", f"{QDRANT_SERVICE_NAME} POST /collections/aliases", "record ask",
        ])

    def test_failed_check_refuses_or_is_held_and_the_rerun_finishes_the_same_row(self) -> None:
        for carry in (False, True):
            with self.subTest(carry=carry):
                host = MattersHost()
                host.fail_event = "record jobs"
                result = self.ensure(host, carry_check=carry)
                self.assertEqual(host.rows[self.name].state, "building")
                self.assertIsNone(result.points)
                self.assertFalse(any(host.stores.aliases.values()))
                self.assertEqual(host.stores.events[-1], "record jobs")
                self.assertNotIn("record make live", host.stores.events)
                self.assertFalse(any("_alias" in event or "record ask" in event for event in host.stores.events))
                if carry:
                    self.assertEqual(result.outcome, "held")
                    self.assertEqual(result.clause, f"matters {self.name}: held, points unchecked")
                    self.assertIsNone(result.problem)
                    problem = result.held_problem
                else:
                    self.assertEqual(result.outcome, "refused")
                    self.assertIsNone(result.held_problem)
                    problem = result.problem
                assert isinstance(problem, report.Problem)
                self.assertIn(report.command("apply"), problem.fix)
                self.assertNotIn("fictitious private record error", repr(result))
                host.fail_event = None
                resumed = self.ensure(host, carry_check=carry)
                self.assertEqual(resumed.outcome, "made-live")
                self.assert_live(host)
                self.assertEqual(host.stores.events.count("record bindings"), 2)
                for event in ("record insert", "record make live", "record ask"):
                    self.assertEqual(host.stores.events.count(event), 1)

    def test_alias_failure_after_promotion_does_not_ask_or_carry_the_refusal(self) -> None:
        host = MattersHost()
        host.fail_event = f"{QDRANT_SERVICE_NAME} POST /collections/aliases"
        result = self.ensure(host, carry_check=True)
        self.assertEqual(result.outcome, "refused")
        self.assertIsInstance(result.problem, report.Problem)
        self.assertIsNone(result.held_problem)
        self.assertEqual(host.rows[self.name].state, "live")
        self.assertEqual(host.stores.events[-1], host.fail_event)
        self.assertNotIn("record ask", host.stores.events)
        # A retried apply would find the row live and skip the check and the ask.
        assert result.problem is not None
        self.assertIn(report.command("index level --repair"), result.problem.fix)
        self.assertTrue(result.problem.fix.endswith(f"Then run {report.command('apply')} again."))

    def test_failed_ask_refuses_with_repair_after_promotion_even_when_carrying_checks(self) -> None:
        for installed in (True, False):
            with self.subTest(installed=installed), command_form(installed):
                host = MattersHost()
                host.fail_event = "record ask"
                result = self.ensure(host, carry_check=True)
                self.assert_live(host)
                self.assertEqual(result.outcome, "refused")
                self.assertIsNone(result.held_problem)
                self.assertIsNotNone(result.points)
                assert result.problem is not None
                self.assertIn(report.command("index level --repair"), result.problem.fix)
                self.assertTrue(result.problem.fix.endswith(f"Then run {report.command('apply')} again."))
                self.assertNotIn("fictitious private record error", repr(result))
                host.fail_event = None
                host.stores.events.clear()
                self.assertEqual(self.ensure(host), matters.EnsureResult(self.name, "live"))
                self.assertNotIn("record ask", host.stores.events)
                self.assertNotIn("record bindings", host.stores.events)

    def test_unchecked_mark_holds_a_live_row_checks_it_and_clears_the_mark(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        host = self.ready()
        host.files[str(marker)] = "restore\n"
        result = matters.ensure_generation(
            host, RENDERED, ROOT, SITE_PATH, command_path="apply", carry_check=True, unchecked_marker=marker,
        )
        self.assertEqual(result.outcome, "made-live", result.problem)
        self.assert_live(host)
        steps = ["record hold", "record bindings", "record make live", "record ask"]
        self.assertEqual([event for event in host.stores.events if event in steps], steps)
        self.assertNotIn(str(marker), host.files)
        host.stores.events.clear()
        again = matters.ensure_generation(
            host, RENDERED, ROOT, SITE_PATH, command_path="apply", carry_check=True, unchecked_marker=marker,
        )
        self.assertEqual(again, matters.EnsureResult(self.name, "live"))
        self.assertNotIn("record hold", host.stores.events)

    def test_mark_holds_another_layouts_live_row_and_refuses_unchecked(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        name = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{self.space.id}"
        foreign = replace(matters_generation(self.space.id, "live"), gen_id=name, inputs_hash="0" * 64)
        host = MattersHost([foreign])
        host.files[str(marker)] = "restore\n"
        host.fail_event = "record bindings"
        with patch.object(guards, "read_resident", return_value=guards.Residents((), 0, {})):
            result = matters.ensure_generation(
                host, RENDERED, ROOT, SITE_PATH, command_path="apply", carry_check=True, unchecked_marker=marker,
            )
        self.assertEqual(result.outcome, "refused")
        assert result.problem is not None
        self.assertIn("binding read failed", result.problem.problem)
        self.assertEqual(host.rows[name].state, "building")
        self.assertIn("record bindings", host.stores.events)
        self.assertNotIn("record make live", host.stores.events)
        self.assertIn(str(marker), host.files)

    def test_failed_check_under_the_mark_keeps_the_mark_and_the_hold(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        host = self.ready()
        host.files[str(marker)] = "restore\n"
        host.fail_event = "record bindings"
        result = matters.ensure_generation(
            host, RENDERED, ROOT, SITE_PATH, command_path="apply", carry_check=True, unchecked_marker=marker,
        )
        self.assertEqual(result.outcome, "held")
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertIn(str(marker), host.files)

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
            store: {self.collection: (old.gen_id,)} for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME)
        }
        host.bindings = [["fixture-tenant", "a" * 64, "indexed", 2]]
        residents = guards.Residents((guards.ResidentCollection(old.gen_id, 17, "live", reserved=91),), 8, {old.gen_id: 17})
        with (
            patch.object(guards, "read_resident", return_value=residents),
            patch.object(room, "admit_build", return_value="held") as admit,
        ):
            result = self.ensure(host)
        self.assertEqual(result.outcome, "filling", result.problem)
        self.assertIsNone(result.problem)
        self.assertIsNotNone(result.candidate)
        self.assertIn("0 of 1 indexed", result.clause)
        self.assertIn("1 fills asked", result.clause)
        self.assertIn(report.command(f"index promote {self.name}"), result.clause)
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertEqual(host.rows[self.name].counts["fill_short"], 1)
        self.assertEqual(host.rows[self.name].counts["fill_asked"], 1)
        self.assertEqual(host.stores.events[-2:], ["ask fill", "record fill"])
        limits = self.profile.chunk_guards
        ceiling, refusal = limits.serving_ceiling_chunks, limits.build_refusal_chunks
        held = (residents.store_points[old.gen_id] * ceiling + refusal - 1) // refusal
        admit.assert_called_once_with(host, RENDERED, self.name, held, ceiling, residents.store_points, residents.release_count,
                                      command_path="apply")
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            self.assertEqual(host.stores.aliases[store][self.collection], (old.gen_id,))
        self.assertNotIn("record make live", host.stores.events)
        self.assertNotIn("record ask", host.stores.events)
        self.assertNotIn("switch ask", host.stores.events)

    def test_whole_candidate_switches_before_aliases_and_asks_then_clears_the_mark(self) -> None:
        """The serving commit precedes the aliases, asks and marker removal."""
        marker = backupset.UNCHECKED_MATTERS_MARKER
        held = matters_generation("fixture-held-space")
        host = MattersHost([held])
        host.files[str(marker)] = "restore\n"
        host.asked = 3
        room_row = guards.ResidentCollection(self.collection, 0, "unrecorded", reserved=13)
        sampled = guards.Residents((room_row,), 2, {})
        with (
            patch.object(guards, "read_resident", return_value=sampled) as sample,
            patch.object(room, "admit_build", return_value="held") as admit,
        ):
            result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, unchecked_marker=marker)
        self.assertEqual(result.outcome, "switched", result.problem)
        self.assertEqual(result.name, matters_generation_name(self.space.id))
        assert result.candidate is not None
        self.assertEqual(result.candidate.report.asked, host.asked)
        self.assertIn("switched", result.clause)
        self.assert_live(host)
        self.assertEqual(host.rows[held.gen_id].state, "building")
        self.assertNotIn(str(marker), host.files)
        self.assertEqual(sample.call_count, 2)
        self.assertEqual(admit.call_count, 1)
        limits = self.profile.chunk_guards
        expected = guards.judge_guard(guards.ChunkProjection(1, 1, 13, 13), limits, sampled.rows, candidate=self.name)
        self.assertEqual(admit.call_args.args[3], expected.chunks_to_hold)
        events = host.stores.events
        self.assertLess(events.index("record fill"), events.index("record built"))
        self.assertLess(events.index("record built"), events.index("record switch"))
        self.assertEqual(events[-3:], [
            f"{OPENSEARCH_SERVICE_NAME} POST /_aliases", f"{QDRANT_SERVICE_NAME} POST /collections/aliases", "switch ask",
        ])

    def test_zero_room_needs_no_hold_and_alias_failure_converges_by_promotion_retry(self) -> None:
        old = matters_generation("fixture-other-space", "live")
        host = MattersHost([old])
        self.seed_live_objects(host, old.gen_id)
        host.fail_event = f"{QDRANT_SERVICE_NAME} POST /collections/aliases"
        residents = guards.Residents((guards.ResidentCollection(old.gen_id, 0, "live"),), 1, {old.gen_id: 0})
        with patch.object(guards, "read_resident", return_value=residents), patch.object(room, "admit_build") as admit:
            result = self.ensure(host)
            admit.assert_not_called()
        self.assertEqual(result.outcome, "refused")
        assert result.problem is not None
        self.assertIn(report.command(f"index promote {self.name}"), result.problem.fix)
        self.assertEqual(host.rows[self.name].state, "live")
        self.assertEqual(host.rows[old.gen_id].state, "retired")
        self.assertNotIn("switch ask", host.stores.events)
        host.fail_event = None
        self.assertEqual(self.ensure(host).outcome, "live")
        self.assertNotIn("switch ask", host.stores.events)
        for _ in range(2):
            result = matters.ensure_generation(host, RENDERED, ROOT, SITE_PATH, command_path="index promote", finish_switch=True)
            self.assertEqual(result.outcome, "live", result.problem)
        self.assertEqual(host.stores.events.count("switch ask"), 2)
        self.assertEqual(host.stores.events.count("record switch"), 1)
        self.assert_live(host)

    def test_switch_ask_failure_keeps_the_mark_and_names_the_sibling_retry(self) -> None:
        marker = backupset.UNCHECKED_MATTERS_MARKER
        host = self.ready("built")
        host.files[str(marker)] = "restore\n"
        host.fail_event = "switch ask"
        with patch.object(guards, "read_resident", return_value=guards.Residents((), 0, {})):
            result = matters.ensure_generation(
                host, RENDERED, ROOT, SITE_PATH, unchecked_marker=marker,
                retry_command="tools.cistack up", repair_fix="Rebuild the fixture sample.",
            )
        self.assertEqual(result.outcome, "refused")
        assert result.problem is not None
        self.assertEqual(result.problem.fix, f"Run {report.command(f'index promote {self.name} --stack ci')} again.")
        self.assert_live(host)
        self.assertIn(str(marker), host.files)
        host.fail_event = None
        retry = matters.ensure_generation(
            host, RENDERED, ROOT, SITE_PATH, command_path="index promote", finish_switch=True,
            retry_command="tools.cistack up", repair_fix="Rebuild the fixture sample.",
        )
        self.assertEqual(retry.outcome, "live", retry.problem)
        self.assertEqual(host.stores.events.count("record switch"), 1)
        self.assertEqual(host.stores.events.count("switch ask"), 2)

    def test_built_retry_skips_admission_and_build_write_but_counts_the_candidate(self) -> None:
        host = self.ready("built")
        over = self.profile.chunk_guards.serving_ceiling_chunks + 1
        residents = guards.Residents((guards.ResidentCollection(self.name, over, "built"),), 2, {self.name: over})
        with (
            patch.object(guards, "read_resident", side_effect=[residents, guards.Residents((), 3, {})]),
            patch.object(room, "admit_build") as admit,
        ):
            result = self.ensure(host)
            self.assertEqual(result.outcome, "filling", result.problem)
            self.assertEqual(host.rows[self.name].counts["fill_room_refused"], 1)
            self.assertEqual(host.rows[self.name].state, "built")
            self.assertEqual(self.ensure(host).outcome, "switched")
            admit.assert_not_called()
        self.assert_live(host)
        self.assertEqual(host.stores.events.count("record bindings"), 2)
        self.assertNotIn("record built", host.stores.events)

    def test_room_refusal_with_a_held_layout_records_the_reason_and_words_the_stack_fix(self) -> None:
        """Room refusal holds the candidate before any fill request."""
        old = matters_generation("fixture-held-space")
        retired = matters_generation("fixture-retired-space", "retired")
        ceiling = self.profile.chunk_guards.serving_ceiling_chunks
        rows = (
            guards.ResidentCollection(old.gen_id, ceiling, "building"),
            guards.ResidentCollection(retired.gen_id, 13, "retired"),
            guards.ResidentCollection(self.collection, 0, "unrecorded", reserved=9),
        )
        residents = guards.Residents(rows, 3, {old.gen_id: ceiling, retired.gen_id: 13})
        for ci in (False, True):
            host = MattersHost([old, retired])
            with (
                self.subTest(ci=ci), patch.object(guards, "read_resident", return_value=residents),
                patch.object(guards, "matters_fix", return_value="Matters by KB id: fixture. "),
                patch.object(room, "admit_build") as admit,
            ):
                result = matters.ensure_generation(
                    host, RENDERED, ROOT, SITE_PATH, retry_command="tools.cistack up" if ci else None,
                    repair_fix="Run tools.cistack down --wipe, then tools.cistack up and rebuild and promote the sample." if ci else None,
                )
                self.assertEqual(result.outcome, "filling", result.problem)
                self.assertIsNone(result.problem)
                assert result.held_problem is not None
                reason = result.held_problem
                self.assertIn(old.gen_id, reason.problem)
                self.assertIn(retired.gen_id, reason.problem)
                self.assertIn("Matters by KB id", reason.fix)
                self.assertIn("larger", reason.fix)
                self.assertEqual(host.figures, [bindingcheck.fill_figures(None, room_refused=True)])
                self.assertNotIn("record bindings", host.stores.events)
                admit.assert_not_called()
                if ci:
                    self.assertIn(report.command("index gc --stack ci"), reason.fix)
                    self.assertIn("tools.cistack down --wipe", reason.fix)
                    self.assertIn("tools.cistack up", reason.fix)
                    self.assertIn("--stack ci", result.clause)
                    self.assertNotIn("upgrade", reason.fix)
                    self.assertNotIn("backup-restore", reason.fix)
                    self.assertNotIn(report.command("index gc"), reason.fix.replace(report.command("index gc --stack ci"), ""))
                else:
                    self.assertIn(report.command("index gc"), reason.fix)
                    self.assertIn(report.command("upgrade --rollback"), reason.fix)
                    self.assertIn("backup-restore.md §4", reason.fix)

    def test_another_build_job_defers_the_check_but_a_failed_room_read_refuses(self) -> None:
        old = matters_generation("fixture-held-space")
        for busy in (True, False):
            host = MattersHost([old])
            problem = report.Problem("fixture: dense job 7 is queued or running" if busy else "room read failed", "Restore the record.")
            with self.subTest(busy=busy), patch.object(guards, "read_resident", return_value=problem):
                result = self.ensure(host)
                if busy:
                    self.assertEqual(result.outcome, "filling")
                    self.assertIn(problem.problem, result.clause)
                    self.assertEqual(host.figures, [bindingcheck.fill_figures(None, build_busy=True)])
                else:
                    self.assertEqual(result.outcome, "refused")
                    self.assertFalse(host.figures)
                self.assertNotIn("record bindings", host.stores.events)

    def test_room_move_recounts_once_and_uses_the_new_release_counter(self) -> None:
        old = matters_generation("fixture-held-space")
        first = guards.Residents((guards.ResidentCollection(self.collection, 0, "unrecorded", reserved=7),), 3, {})
        second = guards.Residents((replace(first.rows[0], reserved=13),), 4, {})
        for reply in ("renewed", "moved"):
            host = MattersHost([old])
            host.bindings = [["fixture-tenant", "a" * 64, "indexed", 1]]
            with (
                self.subTest(reply=reply), patch.object(guards, "read_resident", side_effect=[first, second]),
                patch.object(room, "admit_build", side_effect=["moved", reply]) as admit,
            ):
                result = self.ensure(host)
                self.assertEqual(result.outcome, "filling" if reply == "renewed" else "refused")
                self.assertEqual([call.args[6] for call in admit.call_args_list], [first.release_count, second.release_count])
                self.assertGreater(admit.call_args_list[1].args[3], admit.call_args_list[0].args[3])
                self.assertEqual("ask fill" in host.stores.events, reply == "renewed")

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
        result = self.ensure(host)
        self.assertEqual(result.outcome, "building")
        self.assertIsNotNone(result.points)
        self.assertNotIn("record ask", host.stores.events)
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertEqual(host.rows[other.gen_id].state, "live")
        self.assertFalse(any(host.stores.aliases.values()))

    def test_retired_failed_and_multiple_live_rows_refuse_before_store_requests(self) -> None:
        for state in ("retired", "failed"):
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
        self.assertEqual(self.ensure(host).outcome, "made-live")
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
                self.assertEqual(self.ensure(host).outcome, "made-live")
                self.assert_live(host)
                self.assertEqual([
                    body for _, method, _, body in host.stores.writes if method == "PUT"
                ], [
                    {"field_name": field, "field_schema": schema}
                    for field, schema in matterslayout.PAYLOAD_INDEXES.items() if field not in present
                ])
                scroll = host.stores.events.index(f"{QDRANT_SERVICE_NAME} POST /collections/{self.name}/points/scroll")
                self.assertEqual(host.stores.events[scroll - 1], self.dense_read)
                self.assertLess(scroll, host.stores.events.index("record make live"))

    def test_completed_payload_write_without_tenant_readback_refuses_promotion(self) -> None:
        host = MattersHost()
        host.stores.unconfirmed_fields.add("kb_id")
        self.assert_refused(host, "payload index kb_id could not be confirmed")
        self.assertEqual(host.rows[self.name].state, "building")
        self.assertNotIn("record make live", host.stores.events)
        self.assertFalse(any(host.stores.aliases.values()))
        host.stores.unconfirmed_fields.clear()
        host.stores.writes.clear()
        self.assertEqual(self.ensure(host).outcome, "made-live")
        self.assert_live(host)
        self.assertEqual([body for _, method, _, body in host.stores.writes if method == "PUT"], [
            {"field_name": "kb_id", "field_schema": matterslayout.PAYLOAD_INDEXES["kb_id"]},
        ])
