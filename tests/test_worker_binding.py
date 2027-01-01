"""Matter binding jobs over fake stores, a record, and a temporary canonical object."""

import hashlib
import re
import tempfile
import unittest
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import astuple, replace
from pathlib import Path
from unittest.mock import patch

import httpx
import psycopg
from test_worker_caselaw import _CapturedConnection
from test_worker_lexical import configuration

from gideon.host import cas
from gideon.host.index import header, matterslayout
from gideon.host.render import worker
from gideon.worker import binding, chunker, dense, lexical, upload
from gideon.worker.pipeline import PIPELINE_VERSION

ROOT = Path(__file__).resolve().parents[1]
DOC_ID = hashlib.sha256(b"fictitious document").hexdigest()
DROP_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "fictitious-drop.invalid"))
TENANT = "fictitious-tenant"
OTHER = "session:fictitious-chat"
SPACE = "fictitious-embedding-space"
NAME = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER}__{SPACE}"
CANDIDATE = binding.Generation(NAME, SPACE, "building")
PREVIOUS = binding.Generation(f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}", SPACE, "live")
JOB_ID = 17
SLICES = ("FICTITIOUS_CHUNK_SENTINEL", "FICTITIOUS_CHUNK_SENTINEL", "Fictitious third chunk")
TEXT = "\n".join(SLICES)
DIGEST = hashlib.sha256(TEXT.encode()).hexdigest()


def chunks_for() -> tuple[chunker.NewChunk, ...]:
    chunks = []
    start = 0
    for ordinal, text in enumerate(SLICES):
        chunks.append(chunker.NewChunk(
            hashlib.sha256(f"fictitious chunk {ordinal}".encode()).hexdigest(), DOC_ID, PIPELINE_VERSION,
            ordinal, "a" * 64, "unknown", start, start + len(text), hashlib.sha256(text.encode()).hexdigest(), 4,
        ))
        start += len(text) + 1
    return tuple(chunks)


class FakeVectorStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.rows: dict[tuple[str, str], dense.Point] = {}
        self.upserts = 0
        self.fail_upsert: int | None = None
        self.retrievals: list[tuple[str, tuple[str, ...]]] = []

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]:
        self.events.append("present")
        return dict.fromkeys(identifier for identifier in ids if (name, identifier) in self.rows)

    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]:
        self.events.append("retrieve")
        self.retrievals.append((name, tuple(ids)))
        return {identifier: self.rows[name, identifier].vector for identifier in ids if (name, identifier) in self.rows}

    def upsert(self, name: str, points: Sequence[dense.Point]) -> None:
        self.upserts += 1
        if self.upserts == self.fail_upsert:
            raise dense.DenseFailure("store", error="FICTITIOUS_STORE_ERROR")
        self.events.append("upsert")
        self.rows.update({(name, point.id): point for point in points})

    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int:
        self.events.append("dense count")
        return sum(gen == name and all(point.payload.get(key) == value for key, value in terms.items())
                   for (gen, _), point in self.rows.items())

    def keyless_ids(self, name: str, doc_id: str, *, absent: bool = False) -> dict[str, str | None]:
        self.events.append("list homes")
        if not absent and not any(gen == name for gen, _ in self.rows):
            raise dense.DenseFailure("store")
        points: dict[str, str | None] = {}
        for (gen, identifier), point in self.rows.items():
            if gen == name and point.payload.get("doc_id") == doc_id and "kb_id" not in point.payload:
                digest = point.payload.get("dupe_cluster")
                points[identifier] = digest if isinstance(digest, str) and binding.HASH_PATTERN.fullmatch(digest) else None
        return points

    def delete_ids(self, name: str, ids: Sequence[str], *, absent: bool = False) -> None:
        self.events.append("delete homes")
        for identifier in ids:
            self.rows.pop((name, identifier), None)

    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None:
        self.events.append("dense delete")
        for key, point in list(self.rows.items()):
            if key[0] == name and all(point.payload.get(field) == value for field, value in terms.items()):
                del self.rows[key]

    def close(self) -> None:
        pass


class FakeLexicalStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.rows: dict[tuple[str, str], Mapping[str, object]] = {}

    def bulk_index(self, name: str, documents: Sequence[tuple[str, Mapping[str, object]]]) -> int:
        self.events.append("lexical index")
        self.rows.update({(name, identifier): fields for identifier, fields in documents})
        return len(documents)

    def count(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> int:
        self.events.append("lexical count")
        return sum(gen == name and all(fields.get(key) == value for key, value in terms.items())
                   for (gen, _), fields in self.rows.items())

    def delete_matching(self, name: str, terms: Mapping[str, str], *, absent: bool = False) -> None:
        self.events.append("lexical delete")
        for key, fields in list(self.rows.items()):
            if key[0] == name and all(fields.get(field) == value for field, value in terms.items()):
                del self.rows[key]

    def close(self) -> None:
        pass


class FakeRecord:
    def __init__(self, vector_store: FakeVectorStore, events: list[str]) -> None:
        self.events = events
        self.vector_store = vector_store
        self.states = {(TENANT, DOC_ID): "pending", (OTHER, DOC_ID): "pending"}
        self.document_row: binding.Document | None = binding.Document("ready", DIGEST)
        self.chunk_rows = chunks_for()
        self.generation_rows = [binding.Generation(NAME, SPACE, "live")]
        self.writer: str | None = None
        self.owed: dict[tuple[str, str], tuple[str, ...]] = {}
        self.settled: list[str] = []
        self.homes = {NAME: (matterslayout.COLLECTION_NAME, SPACE)}
        self.ledger: dict[tuple[str, str, str], dense.LedgerRow] = {}
        self.ledger_reads: list[tuple[str, tuple[dense.EmbeddingKey, ...]]] = []
        self.commits: list[tuple[tuple[dense.LedgerRow, ...], tuple[dense.LedgerRow, ...]]] = []

    def state(self, kb_id: str, doc_id: str) -> str | None:
        self.events.append("state")
        return self.states.get((kb_id, doc_id))

    def document(self, doc_id: str) -> binding.Document | None:
        self.events.append("document")
        return self.document_row

    def chunks(self, doc_id: str) -> tuple[chunker.NewChunk, ...]:
        self.events.append("chunks")
        return self.chunk_rows

    def generations(self) -> tuple[binding.Generation, ...]:
        self.events.append("generations")
        return tuple(self.generation_rows)

    def ledger_rows(self, space: str, pairs: Sequence[dense.EmbeddingKey]) -> tuple[dense.LedgerRow, ...]:
        self.events.append("ledger read")
        self.ledger_reads.append((space, tuple(pairs)))
        return tuple(row for pair in pairs if (row := self.ledger.get((space, *pair))) is not None
                     and self.homes[row.gen_id][0] == matterslayout.COLLECTION_NAME)

    def write_ledger(self, inserts: Sequence[dense.LedgerRow], rehomes: Sequence[dense.LedgerRow]) -> None:
        self.events.append("ledger commit")
        self.commits.append((tuple(inserts), tuple(rehomes)))
        for row in (*inserts, *rehomes):
            assert (row.gen_id, row.point_id) in self.vector_store.rows
        for row in inserts:
            space = self.homes[row.gen_id][1]
            self.ledger.setdefault((space, row.content_hash, row.header_hash), row)
        for row in rehomes:
            space = self.homes[row.gen_id][1]
            key = (space, row.content_hash, row.header_hash)
            current = self.ledger.get(key)
            if current is not None and self.homes[current.gen_id] == (matterslayout.COLLECTION_NAME, space):
                self.ledger[key] = row

    def settle_homes(self, homes: binding.ListedHomes, target: binding.Generation, copies: Mapping[str, str]) -> None:
        self.events.append("settle homes")
        for key, row in list(self.ledger.items()):
            if row.header_hash != header.BARE_HEADER_HASH or homes.get(row.gen_id, {}).get(row.point_id) != row.content_hash:
                continue
            if key[0] == target.embedding_space and row.content_hash in copies:
                self.ledger[key] = replace(row, gen_id=target.gen_id, point_id=copies[row.content_hash])
            else:
                del self.ledger[key]

    def wait_for_writer(self, doc_id: str) -> None:
        self.events.append("wait writer")

    def lock_writer(self, doc_id: str) -> None:
        self.events.append("lock writer")
        self.writer = doc_id

    def read_drop(self, doc_id: str, drop_id: str) -> tuple[str, ...] | None:
        assert self.writer == doc_id
        self.events.append("read drop")
        return self.owed.get((doc_id, drop_id))

    def delete_homes(self, homes: binding.ListedHomes) -> None:
        assert self.writer is not None
        self.settle_homes(homes, self.generation_rows[0], {})
        self.events.append("ledger delete commit")

    def settle_drop(self, doc_id: str, drop_id: str) -> None:
        assert self.writer == doc_id
        self.events.append("settle drop")
        self.owed.pop((doc_id, drop_id), None)

    def mark_indexed(self, kb_id: str, doc_id: str) -> bool:
        self.events.append("mark")
        key = (kb_id, doc_id)
        if self.states.get(key) != "pending":
            return False
        self.states[key] = "indexed"
        return True

    def settle(
        self, space: str, kb_id: str, doc_id: str, chunks: Sequence[chunker.NewChunk],
        homes: binding.ListedHomes | None = None,
    ) -> bool:
        self.settled.append(space)
        self.events.append("survivors")
        holders = sorted((tenant, state) for (tenant, document), state in self.states.items()
                         if document == doc_id and tenant != kb_id and state in ("pending", "indexed"))
        survivors = [tenant for tenant, state in holders if state == "indexed"]
        departing = {binding.point_id(chunk.chunk_id, kb_id): chunk.chunk_id for chunk in chunks}
        for key, row in list(self.ledger.items()):
            if (key[0] != space or row.header_hash != header.BARE_HEADER_HASH
                    or self.homes[row.gen_id] != (matterslayout.COLLECTION_NAME, space)
                    or row.point_id not in departing):
                continue
            if survivors:
                survivor_id = binding.point_id(departing[row.point_id], survivors[0])
                self.ledger[key] = replace(row, point_id=survivor_id)
            else:
                del self.ledger[key]
        last = homes is not None and not holders
        if homes and last:
            for key, row in list(self.ledger.items()):
                if row.header_hash == header.BARE_HEADER_HASH and homes.get(row.gen_id, {}).get(row.point_id) == row.content_hash:
                    del self.ledger[key]
        self.events.append("settle commit")
        return last

    def delete_binding(self, kb_id: str, doc_id: str) -> bool:
        self.events.append("delete binding")
        key = (kb_id, doc_id)
        if self.states.get(key) != "removing":
            return False
        del self.states[key]
        return True

    def close(self) -> None:
        if self.writer is not None:
            self.events.append("release writer")
            self.writer = None


class FakeEmbedder:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls: list[tuple[str, ...]] = []

    def embed(self, texts: Sequence[str]) -> dense.EmbedReply:
        self.events.append("embed")
        self.calls.append(tuple(texts))
        return dense.EmbedReply(tuple((0.1, 0.2, 0.3) for _ in texts), len(texts))

    def close(self) -> None:
        pass


class Identity(unittest.TestCase):
    def test_home_word_is_outside_the_tenant_grammar_and_ids_follow_distinct_texts(self) -> None:
        self.assertIsNone(re.fullmatch(binding.TENANT_PATTERN, binding.HOME_WORD))
        chunks = chunks_for()
        ids = binding.home_point_ids(DOC_ID, chunks)
        self.assertEqual(len(ids), len(set(SLICES)))
        for chunk in chunks:
            key = hashlib.sha256(f"{DOC_ID}\n{chunk.content_hash}\n{binding.HOME_WORD}".encode()).hexdigest()
            self.assertEqual(binding.home_point_key(DOC_ID, chunk.content_hash), key)
            self.assertEqual(ids[chunk.content_hash], str(uuid.UUID(hex=key[:32])))

    def test_queue_identity_and_document_lock_match_the_migration(self) -> None:
        sql = (ROOT / "migrations" / f"{worker.BINDING_MIGRATION_STEM}.sql").read_text()
        rows = re.findall(r"ROW\('([^']+)', '([^']+)', (\d+), (\w+), (\w+), v_args, NULL\)", sql)
        self.assertEqual(rows, [
            (binding.BINDING_QUEUE, task, str(binding.BINDING_PRIORITY), "p_doc_id", "NULL")
            for task in (binding.BIND_TASK, binding.UNBIND_TASK)
        ])
        self.assertEqual(re.findall(r"p_kb_id !~ '([^']+)'", sql), [f"^{binding.TENANT_PATTERN}$"] * len(rows))
        self.assertEqual(re.findall(r"p_doc_id !~ '([^']+)'", sql), [f"^{binding.HASH_PATTERN.pattern}$"] * len(rows))

    def test_store_reasons_map_into_the_binding_vocabulary(self) -> None:
        for failure_class, reasons in ((dense.DenseFailure, dense.DENSE_FAILURE_REASONS),
                                       (lexical.LexicalFailure, lexical.LEXICAL_FAILURE_REASONS)):
            for reason in reasons:
                with self.subTest(failure=failure_class, reason=reason):
                    expected = {"busy": "local", "generation-mismatch": "not-live"}.get(reason, reason)
                    if expected not in binding.BINDING_FAILURE_REASONS:
                        expected = "store"
                    failure = binding.store_failure(failure_class(reason, error="FICTITIOUS_PRIVATE_DETAIL"))
                    self.assertEqual(failure.reason, expected)
                    self.assertEqual(str(failure), expected)


class BindJob(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        password = root / "password"
        password.write_text("fictitious-password")
        self.configuration = replace(configuration(password), upload_store_root=root / "cas", embed_model="fictitious-embed",
                                     embed_dimensions=3, embed_space=SPACE)
        self.path = cas.object_path(DIGEST, self.configuration.upload_store_root)
        self.path.parent.mkdir(parents=True)
        self.path.write_text(TEXT, encoding="utf-8")
        self.events: list[str] = []
        self.vectors = FakeVectorStore(self.events)
        self.lexical = FakeLexicalStore(self.events)
        self.record = FakeRecord(self.vectors, self.events)
        self.embedder = FakeEmbedder(self.events)

    def run_bind(self, kb_id: str = TENANT, doc_id: str = DOC_ID) -> binding.BindingCounts | None:
        return binding.bind(self.configuration, kb_id, doc_id, JOB_ID, self.record, self.vectors, self.lexical, self.embedder)

    def run_fill(self, kb_id: str = TENANT) -> binding.BindingCounts | None:
        return binding.fill(self.configuration, kb_id, DOC_ID, JOB_ID, self.record, self.vectors, self.lexical, self.embedder)

    def start_build(self) -> None:
        self.record.generation_rows = [PREVIOUS, CANDIDATE]
        self.record.homes[PREVIOUS.gen_id] = (matterslayout.COLLECTION_NAME, SPACE)

    def start_build_with_indexed_bindings(self) -> None:
        self.start_build()
        for tenant in (TENANT, OTHER):
            self.record.states[tenant, DOC_ID] = "indexed"
            binding.write_binding(PREVIOUS.gen_id, SPACE, tenant, DOC_ID, self.record.chunk_rows, TEXT,
                                  self.record, self.vectors, self.lexical, self.embedder)

    def run_unbind(self, kb_id: str = TENANT, doc_id: str = DOC_ID) -> bool | None:
        return binding.unbind(self.configuration, kb_id, doc_id, JOB_ID, self.record, self.vectors, self.lexical)

    def assert_refused(self, reason: str) -> None:
        with self.assertLogs(binding.logger.name, "INFO") as output, self.assertRaises(binding.BindingFailure) as raised:
            self.run_bind()
        self.assertEqual(raised.exception.reason, reason)
        self.assertEqual(self.record.states[TENANT, DOC_ID], "pending")
        self.assertEqual(len(output.output), 1)
        self.assertIn(f"reason={reason}", output.output[0])
        self.assertIn(f"job_id={JOB_ID} doc_id={DOC_ID}", output.output[0])
        for secret in (TENANT, SLICES[0], "FICTITIOUS_STORE_ERROR"):
            self.assertNotIn(secret, output.output[0])

    def plant_upload(self, name: str = NAME, space: str = SPACE, *, ledger: bool = True) -> None:
        self.record.homes[name] = (matterslayout.COLLECTION_NAME, space)
        for digest, identifier in binding.home_point_ids(DOC_ID, self.record.chunk_rows).items():
            payload: dict[str, str | bool] = {"doc_id": DOC_ID, "profile": "matter", "dupe_cluster": digest, "boilerplate": False}
            self.vectors.rows[name, identifier] = dense.Point(identifier, (0.7, 0.8, 0.9), payload)
            if ledger:
                self.record.ledger[space, digest, header.BARE_HEADER_HASH] = dense.LedgerRow(
                    digest, header.BARE_HEADER_HASH, name, identifier,
                )

    def assert_consumed(self) -> None:
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")
        self.assertEqual(self.vectors.keyless_ids(NAME, DOC_ID), {})
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))
        for chunk in self.record.chunk_rows:
            point = self.vectors.rows[NAME, binding.point_id(chunk.chunk_id, TENANT)]
            self.assertEqual(point.vector, (0.7, 0.8, 0.9))
            first = next(item for item in self.record.chunk_rows if item.content_hash == chunk.content_hash)
            row = self.record.ledger[SPACE, chunk.content_hash, header.BARE_HEADER_HASH]
            self.assertEqual((row.gen_id, row.point_id), (NAME, binding.point_id(first.chunk_id, TENANT)))

    def test_first_bind_consumes_the_uploaded_home_after_both_counts(self) -> None:
        self.plant_upload()
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded, counts.texts), (len(SLICES), 0, 0))
        self.assertFalse(self.embedder.calls)
        self.assertEqual(self.events[-7:], ["lexical count", "wait writer", "list homes", "settle homes", "delete homes", "list homes", "mark"])
        self.assert_consumed()

    def test_uncommitted_home_repairs_the_ledger_for_the_second_tenant(self) -> None:
        self.plant_upload(ledger=False)
        with patch.object(self.embedder, "embed", side_effect=dense.DenseFailure("embed")):
            for tenant in (TENANT, OTHER):
                counts = self.run_bind(tenant)
                assert counts is not None
                self.assertEqual((counts.copied, counts.embedded), (len(SLICES), 0))
                self.assert_consumed()
        self.assertEqual(self.vectors.retrievals[-1], (NAME, tuple(row.point_id for row in self.record.ledger.values())))
        self.assertLess(self.events.index("upsert"), self.events.index("ledger commit"))

    def test_home_by_id_replaces_a_missing_ledger_point_in_the_same_generation(self) -> None:
        self.plant_upload()
        chunk = self.record.chunk_rows[0]
        old = self.plant_home(chunk, NAME, matterslayout.COLLECTION_NAME)
        del self.vectors.rows[NAME, old.point_id]
        self.run_bind()
        self.assertEqual(self.record.commits, [((), (replace(old, point_id=binding.point_id(chunk.chunk_id, TENANT)),))])
        self.assertFalse(self.embedder.calls)
        self.assert_consumed()

    def test_retry_after_settlement_before_delete(self) -> None:
        self.plant_upload()
        with patch.object(self.vectors, "delete_ids", side_effect=dense.DenseFailure("store", error="FICTITIOUS_STORE_ERROR")):
            self.assert_refused("store")
        self.assertTrue(self.vectors.keyless_ids(NAME, DOC_ID))
        for row in self.record.ledger.values():
            self.assertEqual(self.vectors.rows[row.gen_id, row.point_id].payload["kb_id"], TENANT)
        self.run_bind()
        self.assertFalse(self.embedder.calls)
        self.assert_consumed()

    def test_retry_after_delete_before_mark(self) -> None:
        self.plant_upload()
        with patch.object(self.record, "mark_indexed", side_effect=binding.BindingFailure("database")):
            self.assert_refused("database")
        self.assertFalse(self.vectors.keyless_ids(NAME, DOC_ID))
        self.run_bind()
        self.assertFalse(self.embedder.calls)
        self.assert_consumed()

    def test_remaining_keyless_point_refuses_the_mark(self) -> None:
        self.plant_upload()
        with patch.object(self.vectors, "delete_ids"):
            self.assert_refused("count-mismatch")
        self.assertNotIn("mark", self.events)

    def test_unknown_hash_leaves_the_ledger_for_check_but_deletes_the_point(self) -> None:
        self.plant_upload()
        digest = hashlib.sha256(b"fictional unverifiable text").hexdigest()
        identifier = binding.home_point_id(DOC_ID, digest)
        self.vectors.rows[NAME, identifier] = dense.Point(identifier, (0.4, 0.5, 0.6), {"doc_id": DOC_ID})
        key = (SPACE, digest, header.BARE_HEADER_HASH)
        row = dense.LedgerRow(digest, header.BARE_HEADER_HASH, NAME, identifier)
        self.record.ledger[key] = row
        self.assertIsNotNone(self.run_bind())
        self.assertNotIn((NAME, identifier), self.vectors.rows)
        self.assertEqual(self.record.ledger[key], row)
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")

    def test_consume_discards_other_spaces_and_an_earlier_attempts_text(self) -> None:
        other_space = "fictional-old-space"
        old = replace(PREVIOUS, embedding_space=other_space, gen_id=PREVIOUS.gen_id.replace(SPACE, other_space), state="retired")
        self.record.generation_rows.extend((old, replace(PREVIOUS, state="retired")))
        self.plant_upload(old.gen_id, other_space)
        self.plant_upload()
        stale = hashlib.sha256(b"fictional earlier attempt").hexdigest()
        identifier = binding.home_point_id(DOC_ID, stale)
        self.vectors.rows[NAME, identifier] = dense.Point(identifier, (0.4, 0.5, 0.6), {"doc_id": DOC_ID, "dupe_cluster": stale})
        self.record.ledger[SPACE, stale, header.BARE_HEADER_HASH] = dense.LedgerRow(stale, header.BARE_HEADER_HASH, NAME, identifier)
        self.run_bind()
        self.assertEqual(self.events.count("delete homes"), 2)
        self.assertEqual(self.events.count("list homes"), len(self.record.generation_rows) + 1)
        self.assert_consumed()
        self.assertEqual(len(self.vectors.rows), len(SLICES))

    def test_two_tenants_have_distinct_points_and_embed_distinct_texts_once(self) -> None:
        self.record.states.pop((OTHER, DOC_ID))
        for tenant in (TENANT, OTHER):
            self.record.states.setdefault((tenant, DOC_ID), "pending")
            copied = len(SLICES) if tenant == OTHER else 0
            embedded = len(SLICES) - copied
            with self.subTest(tenant=tenant), self.assertLogs(binding.logger.name, "INFO") as output:
                counts = self.run_bind(tenant)
                assert counts is not None
                self.assertEqual((counts.chunks, counts.present, counts.copied, counts.embedded, counts.texts, counts.dense, counts.lexical),
                                 (len(SLICES), 0, copied, embedded, len(set(SLICES)) if embedded else 0, len(SLICES), len(SLICES)))
                self.assertEqual(self.record.states[tenant, DOC_ID], "indexed")
                terms = {"kb_id": tenant, "doc_id": DOC_ID}
                self.assertEqual(self.vectors.count(NAME, terms), len(SLICES))
                self.assertEqual(self.lexical.count(NAME, terms), len(SLICES))
                for chunk, text in zip(self.record.chunk_rows, SLICES, strict=True):
                    key = hashlib.sha256(f"{chunk.chunk_id}\n{tenant}".encode()).hexdigest()
                    identifier = str(uuid.UUID(hex=key[:32]))
                    point = self.vectors.rows[NAME, identifier]
                    expected_payload = {"kb_id": tenant, "chunk_id": chunk.chunk_id, "doc_id": DOC_ID, "profile": "matter",
                                        "section_type": chunk.section_type, "dupe_cluster": chunk.content_hash, "boilerplate": False}
                    self.assertEqual(point.payload, expected_payload)
                    self.assertEqual(set(point.payload), set(matterslayout.PAYLOAD_KEYS) - {"doc_type"})
                    document = self.lexical.rows[NAME, key]
                    self.assertEqual(document, {**expected_payload, "text": text, "content_hash": chunk.content_hash,
                                                "ordinal": chunk.ordinal, "char_start": chunk.char_start,
                                                "char_end": chunk.char_end, "token_count": chunk.token_count})
                    self.assertEqual(set(document), set(matterslayout.LEXICAL_FIELDS) - {"doc_type"})
                self.assertEqual(len(output.output), 1)
                self.assertIn(f"copied={copied} embedded={embedded}", output.output[0])
                for secret in (tenant, SLICES[0], self.record.chunk_rows[0].chunk_id, "(0.1, 0.2, 0.3)"):
                    self.assertNotIn(secret, output.output[0])
        self.assertEqual(len(self.vectors.rows), 2 * len(SLICES))
        self.assertEqual(len(self.lexical.rows), 2 * len(SLICES))
        self.assertEqual(self.embedder.calls, [tuple(dict.fromkeys(SLICES))])
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))
        self.assertEqual(self.events.count("generations"), 2)
        self.assertEqual(self.events.count("mark"), 2)
        self.assertEqual(self.events[:17], ["state", "document", "generations", "chunks", "present", "ledger read", "retrieve", "embed",
                                            "upsert", "ledger commit", "lexical index", "dense count", "lexical count",
                                            "wait writer", "list homes", "list homes", "mark"])
        pairs = tuple(dict.fromkeys((chunk.content_hash, header.BARE_HEADER_HASH) for chunk in self.record.chunk_rows))
        self.assertEqual(self.record.ledger_reads, [(SPACE, pairs)] * 2)
        self.assertEqual(self.vectors.retrievals, [(NAME, tuple(binding.home_point_ids(DOC_ID, self.record.chunk_rows).values())),
                                                   (NAME, tuple(row.point_id for row in self.record.ledger.values()))])
        for row in self.record.ledger.values():
            self.assertEqual(row.header_hash, header.BARE_HEADER_HASH)
            first = next(chunk for chunk in self.record.chunk_rows if chunk.content_hash == row.content_hash)
            self.assertEqual(row.point_id, binding.point_id(first.chunk_id, TENANT))

    def test_two_bindings_pending_before_either_job_runs_embed_once(self) -> None:
        self.assertEqual(self.record.states, {(TENANT, DOC_ID): "pending", (OTHER, DOC_ID): "pending"})
        self.assertIsNotNone(self.run_bind(TENANT))
        counts = self.run_bind(OTHER)
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded), (len(SLICES), 0))
        self.assertEqual(self.embedder.calls, [tuple(dict.fromkeys(SLICES))])
        self.assertEqual(self.record.states, {(TENANT, DOC_ID): "indexed", (OTHER, DOC_ID): "indexed"})

    def test_kill_after_upsert_before_ledger_commit_repairs_on_retry(self) -> None:
        class Killed(BaseException):
            pass

        with patch.object(self.record, "write_ledger", side_effect=Killed), self.assertRaises(Killed):
            self.run_bind()
        self.assertEqual(self.record.states[TENANT, DOC_ID], "pending")
        self.assertEqual(len(self.vectors.rows), len(SLICES))
        self.assertFalse(self.record.ledger)
        self.assertFalse(self.lexical.rows)
        self.events.clear()
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.present, counts.copied, counts.embedded), (len(SLICES), 0, 0))
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))
        self.assertNotIn("upsert", self.events)
        self.assertNotIn("embed", self.events)
        self.assertLess(self.events.index("ledger commit"), self.events.index("lexical index"))
        counts = self.run_bind(OTHER)
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded), (len(SLICES), 0))
        self.assertEqual(self.embedder.calls, [tuple(dict.fromkeys(SLICES))])

    def plant_home(self, chunk: chunker.NewChunk, home: str, collection: str, space: str = SPACE) -> dense.LedgerRow:
        self.record.homes[home] = (collection, space)
        identifier = binding.point_id(chunk.chunk_id, OTHER)
        row = dense.LedgerRow(chunk.content_hash, header.BARE_HEADER_HASH, home, identifier)
        self.record.ledger[space, row.content_hash, row.header_hash] = row
        self.vectors.rows[home, identifier] = dense.Point(identifier, (0.7, 0.8, 0.9), binding.payload_for(chunk, OTHER))
        return row

    def test_expanded_points_are_upserted_in_bounded_requests_before_their_ledger_commit(self) -> None:
        with patch.object(binding, "UPSERT_POINTS", 1):
            counts = self.run_bind()
            assert counts is not None
            self.assertEqual((counts.embedded, self.vectors.upserts), (len(SLICES), len(SLICES)))
            self.assertEqual(self.events.count("upsert"), len(SLICES))
            self.assertLess(max(i for i, event in enumerate(self.events) if event == "upsert"),
                            self.events.index("ledger commit"))
            # A second tenant's copies expand the same way.
            counts = self.run_bind(OTHER)
            assert counts is not None
            self.assertEqual((counts.copied, counts.embedded, self.vectors.upserts), (len(SLICES), 0, 2 * len(SLICES)))

    def test_present_point_whose_recorded_home_is_lost_is_rehomed_before_the_mark(self) -> None:
        self.assertIsNotNone(self.run_bind())
        chunk = self.record.chunk_rows[-1]
        lost_home = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}"
        self.record.homes[lost_home] = (matterslayout.COLLECTION_NAME, SPACE)
        key = (SPACE, chunk.content_hash, header.BARE_HEADER_HASH)
        self.record.ledger[key] = dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, lost_home, binding.point_id(chunk.chunk_id, OTHER),
        )
        # A retry after a kill between the acknowledged upsert and the re-home's commit.
        self.record.states[TENANT, DOC_ID] = "pending"
        self.events.clear()
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.present, counts.embedded, len(self.embedder.calls)), (len(SLICES), 0, 1))
        self.assertEqual(self.record.ledger[key], dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, NAME, binding.point_id(chunk.chunk_id, TENANT),
        ))
        self.assertLess(self.events.index("ledger commit"), self.events.index("mark"))
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")

    def test_dropped_home_embeds_and_rehomes_the_existing_row(self) -> None:
        chunk = self.record.chunk_rows[0]
        home = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}"
        old = self.plant_home(chunk, home, matterslayout.COLLECTION_NAME)
        del self.vectors.rows[home, old.point_id]
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded), (0, len(SLICES)))
        self.assertEqual(self.vectors.retrievals, [(home, (old.point_id,)),
                                                   (NAME, tuple(binding.home_point_ids(DOC_ID, self.record.chunk_rows).values()))])
        self.assertEqual(self.embedder.calls, [tuple(dict.fromkeys(SLICES))])
        new = replace(old, gen_id=NAME, point_id=binding.point_id(chunk.chunk_id, TENANT))
        self.assertEqual(self.record.ledger[SPACE, old.content_hash, old.header_hash], new)
        inserts, rehomes = self.record.commits[0]
        self.assertEqual(rehomes, (new,))
        self.assertNotIn(new, inserts)

    def test_copy_from_another_matters_generation_rehomes_each_text_once(self) -> None:
        home = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}"
        first_by_hash: dict[str, chunker.NewChunk] = {}
        for chunk in self.record.chunk_rows:
            first_by_hash.setdefault(chunk.content_hash, chunk)
        planted = [self.plant_home(chunk, home, matterslayout.COLLECTION_NAME) for chunk in first_by_hash.values()]
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded, counts.texts), (len(SLICES), 0, 0))
        self.assertFalse(self.embedder.calls)
        expected_rows = [replace(row, gen_id=NAME, point_id=binding.point_id(first_by_hash[row.content_hash].chunk_id, TENANT))
                         for row in planted]
        self.assertEqual(self.vectors.retrievals, [(home, tuple(row.point_id for row in planted))])
        self.assertEqual(self.record.commits, [((), tuple(expected_rows))])
        self.assertCountEqual(self.record.ledger.values(), expected_rows)
        for chunk in self.record.chunk_rows:
            self.assertEqual(self.vectors.rows[NAME, binding.point_id(chunk.chunk_id, TENANT)].vector, (0.7, 0.8, 0.9))
        self.assertLess(self.events.index("upsert"), self.events.index("ledger commit"))

    def test_corpus_home_is_never_read_or_rehomed_by_binding(self) -> None:
        chunk = self.record.chunk_rows[0]
        home = f"caselaw__corpus-2099-01-01__{SPACE}"
        row = self.plant_home(chunk, home, "caselaw")
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded), (0, len(SLICES)))
        self.assertEqual(self.vectors.retrievals, [(NAME, tuple(binding.home_point_ids(DOC_ID, self.record.chunk_rows).values()))])
        self.assertEqual(self.record.ledger[SPACE, row.content_hash, row.header_hash], row)
        self.assertEqual(self.record.commits[0][1], ())
        counts = self.run_bind(OTHER)
        assert counts is not None
        self.assertEqual((counts.copied, counts.embedded), (SLICES.count(SLICES[-1]), SLICES.count(SLICES[0])))
        self.assertEqual(self.embedder.calls, [tuple(dict.fromkeys(SLICES)), (SLICES[0],)])
        self.assertEqual(self.record.ledger[SPACE, row.content_hash, row.header_hash], row)
        self.assertTrue(all(generation != home for generation, _ in self.vectors.retrievals))

    def test_partly_held_text_copies_its_own_point_and_repair_rides_the_copy_commit(self) -> None:
        first, duplicate, copied = self.record.chunk_rows
        first_id = binding.point_id(first.chunk_id, TENANT)
        self.vectors.rows[NAME, first_id] = dense.Point(first_id, (0.1, 0.2, 0.3), binding.payload_for(first, TENANT))
        home = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}"
        old = self.plant_home(copied, home, matterslayout.COLLECTION_NAME)
        counts = self.run_bind()
        assert counts is not None
        # The duplicate's text survives in the first chunk's point, so nothing is embedded.
        self.assertEqual((counts.present, counts.copied, counts.embedded), (1, 2, 0))
        self.assertEqual(self.vectors.rows[NAME, binding.point_id(duplicate.chunk_id, TENANT)].vector, (0.1, 0.2, 0.3))
        repair = dense.LedgerRow(first.content_hash, header.BARE_HEADER_HASH, NAME, first_id)
        rehome = replace(old, gen_id=NAME, point_id=binding.point_id(copied.chunk_id, TENANT))
        self.assertEqual(self.record.commits, [((repair,), (rehome,))])
        self.assertLess(self.events.index("upsert"), self.events.index("ledger commit"))
        self.assertEqual(self.record.ledger[SPACE, repair.content_hash, repair.header_hash], repair)
        self.assertEqual(self.embedder.calls, [])

    def test_partly_held_text_with_a_lost_home_copies_its_own_point_and_rehomes_there(self) -> None:
        first, duplicate, _ = self.record.chunk_rows
        first_id = binding.point_id(first.chunk_id, TENANT)
        self.vectors.rows[NAME, first_id] = dense.Point(first_id, (0.1, 0.2, 0.3), binding.payload_for(first, TENANT))
        lost = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{SPACE}"
        old = self.plant_home(first, lost, matterslayout.COLLECTION_NAME)
        del self.vectors.rows[lost, old.point_id]
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual(self.vectors.rows[NAME, binding.point_id(duplicate.chunk_id, TENANT)].vector, (0.1, 0.2, 0.3))
        self.assertEqual(self.record.ledger[SPACE, old.content_hash, old.header_hash], replace(old, gen_id=NAME, point_id=first_id))
        self.assertNotIn((SLICES[first.ordinal],), self.embedder.calls)

    def test_invalid_arguments_refuse_before_read_and_never_log_raw_values(self) -> None:
        for tenant, document in (("FICTITIOUS PRIVATE TENANT", DOC_ID), (TENANT, "FICTITIOUS PRIVATE DOCUMENT"),
                                 ("session:", DOC_ID), ("x" * 129, DOC_ID), (TENANT, DOC_ID.upper())):
            with self.subTest(tenant=tenant, document=document), self.assertLogs(binding.logger.name, "INFO") as output, self.assertRaises(binding.BindingFailure) as raised:
                self.run_bind(tenant, document)
            self.assertEqual(raised.exception.reason, "invalid")
            self.assertNotIn("FICTITIOUS PRIVATE", output.output[0])
        self.assertEqual(self.events, [])

    def test_skip_states_and_not_ready_never_touch_the_stores(self) -> None:
        for state in (None, "indexed", "removing"):
            self.record.states.pop((TENANT, DOC_ID), None)
            if state is not None:
                self.record.states[TENANT, DOC_ID] = state
            self.events.clear()
            self.assertIsNone(self.run_bind())
            self.assertEqual(self.events, ["state"])
        self.record.states[TENANT, DOC_ID] = "pending"
        for document in (None, binding.Document("processing", None), binding.Document("failed", None), binding.Document("withdrawn", None)):
            self.record.document_row = document
            self.events.clear()
            self.assertIsNone(self.run_bind())
            self.assertEqual(self.events, ["state", "document"])
            self.assertEqual(self.record.states[TENANT, DOC_ID], "pending")
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)

    def test_missing_or_multiple_live_rows_and_layout_or_space_mismatch(self) -> None:
        for generations in ([], [CANDIDATE], [PREVIOUS], [PREVIOUS, PREVIOUS, CANDIDATE]):
            with self.subTest(generations=generations):
                self.record.generation_rows = generations
                self.assert_refused("not-live")
        self.record.generation_rows = [binding.Generation(NAME, "another-fictitious-space", "live")]
        self.assert_refused("space-mismatch")
        self.assertNotIn("chunks", self.events)

        self.start_build()
        self.assertIsNotNone(self.run_bind())
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")
        self.assertEqual({name for name, _ in self.vectors.rows}, {NAME})
        self.assertEqual({name for name, _ in self.lexical.rows}, {NAME})

    def test_fill_copies_every_indexed_binding_from_the_ledger_without_a_mark(self) -> None:
        """Reuses the prior layout's vectors for each tenant in the same space."""
        self.start_build_with_indexed_bindings()
        self.embedder.calls.clear()
        self.vectors.retrievals.clear()
        self.events.clear()
        for tenant in (TENANT, OTHER):
            with self.subTest(tenant=tenant), self.assertLogs(binding.logger, "INFO") as logs:
                counts = self.run_fill(tenant)
                assert counts is not None
                self.assertEqual((counts.copied, counts.embedded), (len(SLICES), 0))
                self.assertEqual(self.record.states[tenant, DOC_ID], "indexed")
                self.assertIn(f"fill job_id={JOB_ID} doc_id={DOC_ID}", logs.output[0])
                self.assertIn(f"copied={len(SLICES)}", logs.output[0])
                self.assertNotIn(tenant, logs.output[0])
                for chunk in self.record.chunk_rows:
                    point = binding.point_id(chunk.chunk_id, tenant)
                    key = binding.point_key(chunk.chunk_id, tenant)
                    self.assertEqual(self.vectors.rows[NAME, point], self.vectors.rows[PREVIOUS.gen_id, point])
                    self.assertEqual(self.lexical.rows[NAME, key], self.lexical.rows[PREVIOUS.gen_id, key])
        self.assertFalse(self.embedder.calls)
        self.assertNotIn("mark", self.events)
        for operation in ("list homes", "settle homes", "delete homes"):
            self.assertNotIn(operation, self.events)
        self.assertEqual([name for name, _ in self.vectors.retrievals], [PREVIOUS.gen_id, NAME])
        self.assertEqual({row.gen_id for row in self.record.ledger.values()}, {NAME})

    def test_fill_skips_stale_requests_before_reading_chunks(self) -> None:
        ready = self.record.document_row
        for state, document, target in (
            ("pending", ready, CANDIDATE), ("removing", ready, CANDIDATE),
            ("indexed", binding.Document("processing", None), CANDIDATE),
            ("indexed", ready, replace(CANDIDATE, state="live")),
        ):
            with self.subTest(state=state, document=document, target=target), self.assertLogs(binding.logger, "INFO") as logs:
                self.record.states[TENANT, DOC_ID] = state
                self.record.document_row = document
                self.record.generation_rows = [target]
                self.assertIsNone(self.run_fill())
                self.assertIn("fill job_id=", logs.output[0])
                self.assertEqual(self.record.states[TENANT, DOC_ID], state)
        self.assertNotIn("chunks", self.events)
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)

    def test_fill_needs_no_live_generation_and_can_resume_after_build(self) -> None:
        self.record.generation_rows = [replace(PREVIOUS, state="building"), CANDIDATE]
        self.record.states[TENANT, DOC_ID] = "indexed"
        counts = self.run_fill()
        assert counts is not None
        self.assertEqual((counts.embedded, counts.dense, counts.lexical), (len(SLICES),) * 3)
        self.record.generation_rows = [replace(CANDIDATE, state="built")]
        self.lexical.rows.clear()
        counts = self.run_fill()
        assert counts is not None
        self.assertEqual((counts.present, counts.lexical), (len(SLICES), len(SLICES)))
        self.assertNotIn("mark", self.events)

    def test_text_pipeline_and_chunk_bound_refusals(self) -> None:
        self.path.unlink()
        self.assert_refused("missing-text")
        self.path.write_text("Fictitious changed text", encoding="utf-8")
        self.assert_refused("text-mismatch")
        self.path.write_text(TEXT, encoding="utf-8")
        chunks = self.record.chunk_rows
        self.record.chunk_rows = (replace(chunks[0], pipeline="another-pipeline"), *chunks[1:])
        self.assert_refused("invalid")
        self.record.chunk_rows = (replace(chunks[0], content_hash="b" * 64), *chunks[1:])
        self.assert_refused("text-mismatch")
        self.record.chunk_rows = (replace(chunks[0], token_count=dense.EMBED_TEXT_TOKEN_CAP + 1), *chunks[1:])
        self.assert_refused("chunk-too-long")
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)

    def test_client_database_count_and_local_refusals(self) -> None:
        with patch.object(self.embedder, "embed", side_effect=dense.DenseFailure("embed")):
            self.assert_refused("embed")
        with patch.object(self.record, "write_ledger", side_effect=binding.BindingFailure("database")):
            self.assert_refused("database")
        with patch.object(self.lexical, "bulk_index", side_effect=lexical.LexicalFailure("store")):
            self.assert_refused("store")
        with patch.object(self.lexical, "count", return_value=len(SLICES) + 1):
            self.assert_refused("count-mismatch")
        with patch.object(self.vectors, "count", return_value=0):
            self.assert_refused("count-mismatch")
        self.configuration = replace(self.configuration, embed_model=None, embed_dimensions=None, embed_space=None)
        self.assert_refused("local")
        self.assertNotIn("mark", self.events)

    def test_partial_write_rerun_converges_without_reembedding_present_points(self) -> None:
        self.vectors.fail_upsert = 2
        with patch.object(dense, "EMBED_BATCH_TEXTS", 1):
            self.assert_refused("store")
            self.assertEqual(len(self.vectors.rows), SLICES.count(SLICES[0]))
            self.assertEqual(len(self.record.ledger), 1)
            self.assertFalse(self.lexical.rows)
            self.embedder.calls.clear()
            counts = self.run_bind()
        assert counts is not None
        self.assertEqual(counts.present, SLICES.count(SLICES[0]))
        self.assertEqual(self.embedder.calls, [(SLICES[-1],)])
        self.assertEqual(len(self.vectors.rows), len(SLICES))
        self.assertEqual(len(self.lexical.rows), len(SLICES))
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")

    def test_guarded_mark_can_leave_removing_row_standing(self) -> None:
        mark = self.record.mark_indexed

        def removing(kb_id: str, doc_id: str) -> bool:
            self.record.states[kb_id, doc_id] = "removing"
            return mark(kb_id, doc_id)

        with patch.object(self.record, "mark_indexed", side_effect=removing):
            self.assertIsNotNone(self.run_bind())
        self.assertEqual(self.record.states[TENANT, DOC_ID], "removing")
        self.assertEqual(len(self.vectors.rows), len(SLICES))

    def test_public_writer_fills_its_target_without_moving_the_binding(self) -> None:
        space = "another-fictitious-space"
        target = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER + 1}__{space}"
        self.record.homes[target] = (matterslayout.COLLECTION_NAME, space)
        old = self.plant_home(self.record.chunk_rows[0], NAME, matterslayout.COLLECTION_NAME)
        counts = binding.write_binding(target, space, TENANT, DOC_ID, self.record.chunk_rows, TEXT,
                                       self.record, self.vectors, self.lexical, self.embedder)
        self.assertEqual(counts.dense, len(SLICES))
        self.assertEqual(counts.lexical, len(SLICES))
        self.assertEqual({generation for generation, _ in self.vectors.rows}, {NAME, target})
        self.assertEqual({generation for generation, _ in self.lexical.rows}, {target})
        self.assertEqual(self.record.ledger[SPACE, old.content_hash, old.header_hash], old)
        self.assertEqual(self.record.ledger[space, old.content_hash, old.header_hash].gen_id, target)
        self.assertEqual(self.record.ledger_reads[0][0], space)
        self.assertEqual(self.vectors.retrievals, [(target, tuple(binding.home_point_ids(DOC_ID, self.record.chunk_rows).values()))])
        self.assertEqual(self.record.states[TENANT, DOC_ID], "pending")
        self.assertNotIn("generations", self.events)
        self.assertNotIn("mark", self.events)

    def assert_unbind_refused(self, reason: str) -> None:
        with self.assertLogs(binding.logger.name, "INFO") as output, self.assertRaises(binding.BindingFailure) as raised:
            self.run_unbind()
        self.assertEqual(raised.exception.reason, reason)
        self.assertEqual(self.record.states[TENANT, DOC_ID], "removing")
        self.assertEqual(len(output.output), 1)
        self.assertIn(f"unbind job_id={JOB_ID} doc_id={DOC_ID}", output.output[0])
        self.assertIn(f"reason={reason}", output.output[0])
        for secret in (TENANT, SLICES[0], "FICTITIOUS_PRIVATE_ERROR"):
            self.assertNotIn(secret, output.output[0])

    def test_ending_one_chat_preserves_the_second_chat_and_matter_in_both_stores(self) -> None:
        ending = "session:fixture-expired"
        self.record.states[ending, DOC_ID] = "pending"
        for tenant in (ending, OTHER, TENANT):
            self.assertIsNotNone(self.run_bind(tenant))

        # The first chat owns the reusable vectors, so its departure requires a surviving home.
        departing = {binding.point_id(chunk.chunk_id, ending) for chunk in self.record.chunk_rows}
        self.assertTrue({row.point_id for row in self.record.ledger.values()} <= departing)
        survivors = (OTHER, TENANT)
        expected_vectors = {
            (NAME, binding.point_id(chunk.chunk_id, tenant)) for tenant in survivors for chunk in self.record.chunk_rows
        }
        expected_lexical = {
            (NAME, binding.point_key(chunk.chunk_id, tenant)) for tenant in survivors for chunk in self.record.chunk_rows
        }
        vectors = {key: self.vectors.rows[key] for key in expected_vectors}
        lexical = {key: self.lexical.rows[key] for key in expected_lexical}
        ledger = set(self.record.ledger)
        self.assertTrue(ledger)
        self.record.states[ending, DOC_ID] = "removing"

        self.assertTrue(self.run_unbind(ending))

        self.assertEqual(self.record.states, {(tenant, DOC_ID): "indexed" for tenant in survivors})
        self.assertEqual(self.vectors.rows, vectors)
        self.assertEqual(self.lexical.rows, lexical)
        self.assertEqual(set(self.record.ledger), ledger)
        for row in self.record.ledger.values():
            self.assertIn((row.gen_id, row.point_id), vectors)
            self.assertEqual(self.vectors.rows[row.gen_id, row.point_id].payload["doc_id"], DOC_ID)

    def test_first_bind_then_last_unbind_leaves_no_point_or_ledger_row(self) -> None:
        self.plant_upload()
        del self.record.states[OTHER, DOC_ID]
        self.assertIsNotNone(self.run_bind())
        self.assert_consumed()
        points = [point for point in self.vectors.rows.values() if point.payload.get("doc_id") == DOC_ID]
        self.assertEqual(len(points), len(self.record.chunk_rows))
        self.assertTrue(all(point.payload.get("kb_id") == TENANT for point in points))
        self.record.states[TENANT, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)
        self.assertFalse(self.record.ledger)
        self.assertFalse(self.record.states)

    def test_last_unbind_before_bind_clears_listed_pairs_in_all_spaces(self) -> None:
        old_space = "fictional-old-space"
        previous = replace(PREVIOUS, embedding_space=old_space, state="retired")
        self.record.generation_rows.append(previous)
        self.plant_upload()
        self.plant_upload(previous.gen_id, old_space)
        self.record.states[TENANT, DOC_ID] = "removing"
        self.record.states[OTHER, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.record.ledger)
        self.assertNotIn((TENANT, DOC_ID), self.record.states)
        self.assertEqual(self.record.states[OTHER, DOC_ID], "removing")
        self.assertEqual(self.record.settled, [SPACE, old_space])
        self.assertEqual(self.events.count("list homes"), 2 * len(self.record.generation_rows))
        self.assertEqual(self.events.count("delete homes"), len(self.record.generation_rows))
        self.assertLess(self.events.index("list homes"), self.events.index("settle commit"))
        self.assertLess(self.events.index("settle commit"), self.events.index("dense delete"))
        self.assertLess(max(i for i, event in enumerate(self.events) if event == "lexical count"), self.events.index("delete homes"))
        self.assertEqual(self.events[-3:], ["list homes", "list homes", "delete binding"])

    def test_pending_or_indexed_binding_keeps_keyless_points_and_their_ledger_rows(self) -> None:
        self.plant_upload()
        listed = self.vectors.rows.copy()
        rows = self.record.ledger.copy()
        for state in ("pending", "indexed"):
            with self.subTest(state=state):
                self.record.states[OTHER, DOC_ID] = state
                self.record.states[TENANT, DOC_ID] = "removing"
                self.assertTrue(self.run_unbind())
                self.assertEqual(self.record.ledger, rows)
                self.assertEqual(self.vectors.rows, listed)
                self.assertNotIn("delete homes", self.events)

    def test_last_unbind_requires_zero_keyless_points_before_deleting_the_row(self) -> None:
        self.start_build()
        self.plant_upload(PREVIOUS.gen_id)
        self.record.states[TENANT, DOC_ID] = "removing"
        del self.record.states[OTHER, DOC_ID]
        listed = self.vectors.keyless_ids(PREVIOUS.gen_id, DOC_ID)
        with patch.object(self.vectors, "delete_ids") as delete:
            self.assert_unbind_refused("count-mismatch")
        delete.assert_called_once_with(PREVIOUS.gen_id, list(listed), absent=True)
        self.assertNotIn("delete binding", self.events)
        self.assertFalse(self.record.ledger)
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)

    def test_unbind_each_tenant_leaves_the_other_points_and_settles_the_ledger(self) -> None:
        for tenant in (TENANT, OTHER):
            self.assertIsNotNone(self.run_bind(tenant))
        unrelated = replace(self.record.chunk_rows[0], doc_id=hashlib.sha256(b"another fictitious document").hexdigest(),
                            chunk_id=hashlib.sha256(b"another fictitious chunk").hexdigest())
        unrelated_point = binding.point_id(unrelated.chunk_id, TENANT)
        unrelated_key = binding.point_key(unrelated.chunk_id, TENANT)
        self.vectors.rows[NAME, unrelated_point] = dense.Point(unrelated_point, (0.1, 0.2, 0.3), binding.payload_for(unrelated, TENANT))
        self.lexical.rows[NAME, unrelated_key] = binding.lexical_document(unrelated, TENANT, SLICES[0])
        for tenant in (TENANT, OTHER):
            with self.subTest(tenant=tenant), self.assertLogs(binding.logger.name, "INFO") as output:
                departing_points = {(NAME, binding.point_id(chunk.chunk_id, tenant)) for chunk in self.record.chunk_rows}
                departing_keys = {(NAME, binding.point_key(chunk.chunk_id, tenant)) for chunk in self.record.chunk_rows}
                expected_vectors = {key: point for key, point in self.vectors.rows.items() if key not in departing_points}
                expected_lexical = {key: fields for key, fields in self.lexical.rows.items() if key not in departing_keys}
                self.record.states[tenant, DOC_ID] = "removing"
                self.events.clear()
                self.assertTrue(self.run_unbind(tenant))
                self.assertNotIn((tenant, DOC_ID), self.record.states)
                self.assertEqual(self.vectors.rows, expected_vectors)
                self.assertEqual(self.lexical.rows, expected_lexical)
                self.assertEqual(self.events, ["state", "generations", "chunks", "wait writer", "list homes", "survivors", "settle commit",
                                               "dense delete", "lexical delete", "dense count", "lexical count",
                                               *([] if tenant == TENANT else ["list homes"]), "delete binding"])
                self.assertEqual(len(output.output), 1)
                self.assertIn("dense=0 lexical=0 removed=True", output.output[0])
                for secret in (tenant, SLICES[0], self.record.chunk_rows[0].chunk_id, "(0.1, 0.2, 0.3)"):
                    self.assertNotIn(secret, output.output[0])
                for row in self.record.ledger.values():
                    point = self.vectors.rows[row.gen_id, row.point_id]
                    self.assertEqual(point.payload["kb_id"], OTHER)
                if tenant == TENANT:
                    self.assertEqual(self.record.states[OTHER, DOC_ID], "indexed")
                    self.assertEqual(len(self.record.ledger), len(set(SLICES)))
        self.assertEqual(set(self.vectors.rows), {(NAME, unrelated_point)})
        self.assertEqual(set(self.lexical.rows), {(NAME, unrelated_key)})
        self.assertFalse(self.record.ledger)

    def test_unbind_leaves_a_reopened_row_pending_and_following_bind_restores_points(self) -> None:
        self.assertIsNotNone(self.run_bind())
        self.record.states[TENANT, DOC_ID] = "removing"
        delete = self.record.delete_binding

        def reopen(kb_id: str, doc_id: str) -> bool:
            self.assertFalse(self.vectors.rows)
            self.assertFalse(self.lexical.rows)
            self.record.states[kb_id, doc_id] = "pending"
            return delete(kb_id, doc_id)

        with patch.object(self.record, "delete_binding", side_effect=reopen), self.assertLogs(binding.logger.name, "INFO") as output:
            self.assertIs(self.run_unbind(), False)
        self.assertIn("removed=False", output.output[0])
        self.assertEqual(self.record.states[TENANT, DOC_ID], "pending")
        self.assertFalse(self.record.ledger)
        counts = self.run_bind()
        assert counts is not None
        self.assertEqual((counts.dense, counts.lexical), (len(SLICES), len(SLICES)))
        self.assertEqual(self.record.states[TENANT, DOC_ID], "indexed")
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))

    def test_unbind_skips_absent_pending_and_indexed_rows(self) -> None:
        for state in (None, "pending", "indexed"):
            with self.subTest(state=state), self.assertLogs(binding.logger.name, "INFO") as output:
                self.record.states.pop((TENANT, DOC_ID), None)
                if state is not None:
                    self.record.states[TENANT, DOC_ID] = state
                self.events.clear()
                self.assertIsNone(self.run_unbind())
                self.assertEqual(self.events, ["state"])
                self.assertIn("state=skip", output.output[0])

    def test_unbind_never_chooses_pending_or_removing_survivors(self) -> None:
        for state in ("pending", "removing"):
            with self.subTest(state=state):
                self.record.states[TENANT, DOC_ID] = "pending"
                self.record.states[OTHER, DOC_ID] = state
                self.assertIsNotNone(self.run_bind())
                self.record.states[TENANT, DOC_ID] = "removing"
                self.assertTrue(self.run_unbind())
                self.assertFalse(self.record.ledger)
                self.assertEqual(self.record.states[OTHER, DOC_ID], state)

    def test_unbind_chooses_the_least_indexed_survivor(self) -> None:
        third = "another-fictitious-tenant"
        self.record.states[third, DOC_ID] = "pending"
        for tenant in (TENANT, OTHER, third):
            self.assertIsNotNone(self.run_bind(tenant))
        self.record.states[TENANT, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertEqual({self.vectors.rows[row.gen_id, row.point_id].payload["kb_id"] for row in self.record.ledger.values()},
                         {min(OTHER, third)})

    def test_unbind_store_delete_failure_leaves_removing_and_rerun_converges(self) -> None:
        for tenant in (TENANT, OTHER):
            self.assertIsNotNone(self.run_bind(tenant))
        self.record.states[TENANT, DOC_ID] = "removing"
        with patch.object(self.lexical, "delete_matching", side_effect=lexical.LexicalFailure("store", error="FICTITIOUS_PRIVATE_ERROR")):
            self.assert_unbind_refused("store")
        terms = {"kb_id": TENANT, "doc_id": DOC_ID}
        self.assertEqual(self.vectors.count(NAME, terms), 0)
        self.assertEqual(self.lexical.count(NAME, terms), len(SLICES))
        self.assertEqual({self.vectors.rows[row.gen_id, row.point_id].payload["kb_id"] for row in self.record.ledger.values()}, {OTHER})
        ledger = self.record.ledger.copy()
        self.assertTrue(self.run_unbind())
        self.assertEqual(self.record.ledger, ledger)
        self.assertNotIn((TENANT, DOC_ID), self.record.states)
        self.assertEqual(self.lexical.count(NAME, terms), 0)

    def test_unbind_requires_both_zero_counts_before_deleting_the_row(self) -> None:
        self.assertIsNotNone(self.run_bind())
        self.record.states[TENANT, DOC_ID] = "removing"
        for store in (self.vectors, self.lexical):
            with self.subTest(store=store), patch.object(store, "count", return_value=1):
                self.assert_unbind_refused("count-mismatch")
        self.assertTrue(self.run_unbind())

    def test_unbind_without_chunks_still_clears_both_stores_and_row(self) -> None:
        chunk = self.record.chunk_rows[0]
        identifier = binding.point_id(chunk.chunk_id, TENANT)
        self.vectors.rows[NAME, identifier] = dense.Point(identifier, (0.1, 0.2, 0.3), binding.payload_for(chunk, TENANT))
        self.lexical.rows[NAME, binding.point_key(chunk.chunk_id, TENANT)] = binding.lexical_document(chunk, TENANT, SLICES[0])
        self.record.chunk_rows = ()
        self.record.states[TENANT, DOC_ID] = "removing"
        self.configuration = replace(self.configuration, embed_model=None, embed_dimensions=None)
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)
        self.assertNotIn((TENANT, DOC_ID), self.record.states)

    def test_unbind_checks_the_live_generation_and_space_before_settlement(self) -> None:
        self.record.states[TENANT, DOC_ID] = "removing"
        for generations in ([], [CANDIDATE], [PREVIOUS, PREVIOUS, CANDIDATE]):
            with self.subTest(generations=generations):
                self.record.generation_rows = generations
                self.assert_unbind_refused("not-live")
        self.start_build()
        configured = self.configuration
        self.configuration = replace(configured, embed_space=None, embed_model=None, embed_dimensions=None)
        self.assert_unbind_refused("local")
        self.configuration = configured
        self.assertNotIn("settle commit", self.events)
        self.assertTrue(self.run_unbind())
        self.assertEqual(self.record.settled, [SPACE])

    def test_unbind_beside_another_layouts_live_row_alone_clears_it(self) -> None:
        self.record.states[TENANT, DOC_ID] = "removing"
        self.record.generation_rows = [PREVIOUS]
        self.assertTrue(self.run_unbind())
        self.assertNotIn((TENANT, DOC_ID), self.record.states)
        self.assertEqual(self.record.settled, [SPACE])

    def test_bind_and_unbind_during_fill_leave_only_the_owed_points_in_both_stores(self) -> None:
        """Binds added during a build land there, and removals clear both layouts."""
        self.start_build_with_indexed_bindings()
        self.assertIsNotNone(self.run_fill())
        added = "fictitious-new-tenant"
        self.record.states[added, DOC_ID] = "pending"
        self.assertIsNotNone(self.run_bind(added))
        self.record.states[TENANT, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertIsNone(self.run_fill())
        self.assertIsNotNone(self.run_fill(OTHER))
        self.assertEqual(self.record.states, {(OTHER, DOC_ID): "indexed", (added, DOC_ID): "indexed"})
        expected = [(PREVIOUS.gen_id, OTHER), (NAME, OTHER), (NAME, added)]
        self.assertEqual(set(self.vectors.rows), {
            (name, binding.point_id(chunk.chunk_id, tenant))
            for name, tenant in expected for chunk in self.record.chunk_rows
        })
        self.assertEqual(set(self.lexical.rows), {
            (name, binding.point_key(chunk.chunk_id, tenant))
            for name, tenant in expected for chunk in self.record.chunk_rows
        })
        self.assertEqual(self.record.settled, [SPACE])
        for row in self.record.ledger.values():
            self.assertIn((row.gen_id, row.point_id), self.vectors.rows)

    def test_unbind_keeps_the_ledger_home_until_a_missing_survivor_is_filled(self) -> None:
        self.start_build()
        self.record.states[TENANT, DOC_ID] = "indexed"
        self.assertIsNotNone(self.run_fill())
        # One text is still homed in the previous layout, the other in the candidate.
        key, row = next(iter(self.record.ledger.items()))
        self.record.ledger[key] = replace(row, gen_id=PREVIOUS.gen_id)
        homes = {key: row.gen_id for key, row in self.record.ledger.items()}
        self.record.states[OTHER, DOC_ID] = "indexed"
        self.record.states[TENANT, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))
        self.assertEqual({key: row.gen_id for key, row in self.record.ledger.items()}, homes)
        for row in self.record.ledger.values():
            self.assertIn(row.point_id, {binding.point_id(chunk.chunk_id, OTHER) for chunk in self.record.chunk_rows})
        counts = self.run_fill(OTHER)
        assert counts is not None
        self.assertEqual(counts.embedded, len(SLICES))
        for row in self.record.ledger.values():
            self.assertIn((row.gen_id, row.point_id), self.vectors.rows)

    def test_unbind_requires_zero_in_every_generation_and_accepts_collected_stores(self) -> None:
        self.start_build()
        gone = replace(PREVIOUS, gen_id=PREVIOUS.gen_id + "-gone", embedding_space=SPACE + "-gone", state="retired")
        self.record.generation_rows.append(gone)
        self.record.states[TENANT, DOC_ID] = "removing"
        for store in (self.vectors, self.lexical):
            with self.subTest(store=store), patch.object(store, "count", side_effect=[0, 1]):
                self.assert_unbind_refused("count-mismatch")

        def collected(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        vectors = dense.HttpxVectorStore(self.configuration, transport=httpx.MockTransport(collected))
        self.addCleanup(vectors.close)
        lexical_store = lexical.HttpxStore(self.configuration, transport=httpx.MockTransport(collected))
        self.addCleanup(lexical_store.close)
        self.assertTrue(binding.unbind(self.configuration, TENANT, DOC_ID, JOB_ID, self.record, vectors, lexical_store))
        self.assertNotIn((TENANT, DOC_ID), self.record.states)

    def test_unbind_settles_only_matters_bare_rows_in_the_live_space(self) -> None:
        self.assertIsNotNone(self.run_bind())
        chunk = self.record.chunk_rows[0]
        identifier = binding.point_id(chunk.chunk_id, TENANT)
        other_space = "another-fictitious-space"
        other_generation = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER}__{other_space}"
        corpus_home = f"caselaw__corpus-2099-01-01__{SPACE}"
        self.record.homes[other_generation] = (matterslayout.COLLECTION_NAME, other_space)
        self.record.homes[corpus_home] = ("caselaw", SPACE)
        other_header = header.header_hash("Fictitious header")
        other_hash = hashlib.sha256(b"fictitious corpus text").hexdigest()
        self.record.generation_rows.extend([
            replace(PREVIOUS, state="retired"), binding.Generation(other_generation, other_space, "failed"),
        ])
        self.vectors.rows[other_generation, identifier] = self.vectors.rows[NAME, identifier]
        key = binding.point_key(chunk.chunk_id, TENANT)
        self.lexical.rows[other_generation, key] = self.lexical.rows[NAME, key]
        self.record.ledger[other_space, chunk.content_hash, header.BARE_HEADER_HASH] = dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, other_generation, identifier,
        )
        untouched = {
            (SPACE, chunk.content_hash, other_header): dense.LedgerRow(chunk.content_hash, other_header, NAME, identifier),
            (SPACE, other_hash, header.BARE_HEADER_HASH): dense.LedgerRow(other_hash, header.BARE_HEADER_HASH, corpus_home, identifier),
        }
        self.record.ledger.update(untouched)
        self.record.states[TENANT, DOC_ID] = "removing"
        self.assertTrue(self.run_unbind())
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.lexical.rows)
        self.assertEqual(self.record.ledger, untouched)
        self.assertCountEqual(self.record.settled, [SPACE, other_space])


    def owe_drop(self, drop_id: str = DROP_ID) -> None:
        self.record.document_row = None
        self.record.owed[DOC_ID, drop_id] = tuple(binding.home_point_ids(DOC_ID, self.record.chunk_rows))
        self.record.chunk_rows = ()
        self.events.clear()

    def run_drop(self, drop_id: str = DROP_ID) -> None:
        try:
            binding.drop_homes(DOC_ID, drop_id, JOB_ID, self.record, self.vectors)
        finally:
            self.record.close()

    def test_drop_homes_deletes_both_generations_and_unlisted_hashes_before_settlement(self) -> None:
        other_space = "fictitious-older-space"
        self.record.generation_rows.append(replace(PREVIOUS, embedding_space=other_space, state="retired"))
        self.plant_upload()
        self.plant_upload(PREVIOUS.gen_id, other_space)
        # An interrupted write can leave a keyless point whose hash never reached the chunks.
        extra = hashlib.sha256(b"fictitious interrupted text").hexdigest()
        identifier = binding.home_point_id(DOC_ID, extra)
        self.vectors.rows[NAME, identifier] = dense.Point(identifier, (0.1, 0.2, 0.3), {"doc_id": DOC_ID, "dupe_cluster": extra})
        self.record.ledger[SPACE, extra, header.BARE_HEADER_HASH] = dense.LedgerRow(
            extra, header.BARE_HEADER_HASH, NAME, identifier,
        )
        count = len(self.vectors.rows)
        tenant = self.plant_home(self.record.chunk_rows[0], NAME, matterslayout.COLLECTION_NAME)
        self.owe_drop()
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop()
        self.assertEqual(self.events, [
            "generations", "lock writer", "read drop", "document", "list homes", "list homes",
            "settle homes", "ledger delete commit", "delete homes", "delete homes", "list homes", "list homes",
            "settle drop", "release writer",
        ])
        self.assertEqual(list(self.vectors.rows), [(NAME, tenant.point_id)])
        self.assertEqual(list(self.record.ledger.values()), [tenant])
        self.assertFalse(self.record.owed)
        self.assertEqual(len(output.output), 1)
        self.assertIn(f"job_id={JOB_ID} doc_id={DOC_ID} generations={len(self.record.generation_rows)} points={count}", output.output[0])
        self.assertIn("seconds=", output.output[0])
        for secret in (DROP_ID, SPACE, extra, identifier, SLICES[0], TENANT):
            self.assertNotIn(secret, output.output[0])

    def test_drop_homes_stale_and_standing_jobs_leave_the_store_and_ledger_alone(self) -> None:
        self.plant_upload()
        original, rows = self.vectors.rows.copy(), self.record.ledger.copy()
        self.owe_drop()
        self.record.document_row = binding.Document("processing", None)
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop(str(uuid.uuid4()))
        self.assertIn("state=stale", output.output[0])
        self.assertEqual(self.events, ["generations", "lock writer", "read drop", "release writer"])
        self.assertIn((DOC_ID, DROP_ID), self.record.owed)
        # A processing upload waits on the lock and has written nothing, so the row stays owed.
        self.events.clear()
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop()
        self.assertIn("state=waiting", output.output[0])
        self.assertEqual(self.events, ["generations", "lock writer", "read drop", "document", "release writer"])
        self.assertIn((DOC_ID, DROP_ID), self.record.owed)
        self.assertEqual((self.vectors.rows, self.record.ledger), (original, rows))
        # A ready upload of the same bytes owns these point ids, so the drop settles alone.
        self.record.document_row = binding.Document("ready", DIGEST)
        self.events.clear()
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop()
        self.assertIn("state=standing", output.output[0])
        self.assertEqual(self.events, ["generations", "lock writer", "read drop", "document", "settle drop", "release writer"])
        self.assertFalse(self.record.owed)
        self.assertEqual((self.vectors.rows, self.record.ledger), (original, rows))

    def test_drop_homes_deletes_the_points_a_failed_reupload_left_standing(self) -> None:
        self.plant_upload()
        self.owe_drop()
        self.record.document_row = binding.Document("failed", None)
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop()
        self.assertIn("state=settled", output.output[0])
        self.assertIn("ledger delete commit", self.events)
        self.assertLess(self.events.index("ledger delete commit"), self.events.index("settle drop"))
        self.assertFalse(self.record.owed)
        self.assertFalse(self.record.ledger)

    def test_drop_homes_reasked_after_reupload_and_second_removal_recovers_the_first_hashes(self) -> None:
        self.plant_upload()
        self.owe_drop()
        earlier = self.record.owed.pop((DOC_ID, DROP_ID))
        # The second upload failed before its first chunk, so only the first hashes survive in the new drop.
        later = str(uuid.uuid4())
        self.record.owed[DOC_ID, later] = earlier
        self.vectors.rows.clear()
        self.run_drop()
        self.assertEqual(self.events, ["generations", "lock writer", "read drop", "release writer"])
        self.assertTrue(self.record.ledger)
        with (
            patch.object(self.record, "delete_homes", side_effect=binding.BindingFailure("database")),
            self.assertRaisesRegex(binding.BindingFailure, "database"),
        ):
            self.run_drop(later)
        self.assertEqual(self.record.owed, {(DOC_ID, later): earlier})
        self.assertTrue(self.record.ledger)
        with self.assertLogs(binding.logger.name, "INFO") as output:
            self.run_drop(later)
        self.assertIn(f"points={len(self.vectors.rows)}", output.output[0])
        self.assertFalse(self.record.ledger)
        self.assertFalse(self.record.owed)

    def test_drop_homes_retries_after_the_first_generation_was_deleted(self) -> None:
        self.start_build()
        self.plant_upload(PREVIOUS.gen_id)
        self.plant_upload(NAME, ledger=False)
        self.owe_drop()
        delete = self.vectors.delete_ids

        def fail_second(name: str, ids: Sequence[str], *, absent: bool = False) -> None:
            self.assertEqual(self.record.writer, DOC_ID)
            self.assertFalse(self.record.ledger)
            if name == NAME:
                raise dense.DenseFailure("store", error=SLICES[0])
            delete(name, ids, absent=absent)

        with (
            patch.object(self.vectors, "delete_ids", side_effect=fail_second),
            self.assertLogs(binding.logger.name, "INFO") as output,
            self.assertRaisesRegex(binding.BindingFailure, "store") as raised,
        ):
            self.run_drop()
        self.assertEqual({name for name, _ in self.vectors.rows}, {NAME})
        self.assertIsNone(self.record.writer)
        self.assertIn((DOC_ID, DROP_ID), self.record.owed)
        self.assertNotIn("settle drop", self.events)
        for secret in (DROP_ID, SPACE, SLICES[0]):
            self.assertNotIn(secret, repr(raised.exception) + repr(output.output))
        self.run_drop()
        self.assertFalse(self.vectors.rows)
        self.assertFalse(self.record.ledger)
        self.assertFalse(self.record.owed)

    def test_drop_homes_count_mismatch_leaves_the_drop_for_the_next_pass(self) -> None:
        self.plant_upload()
        self.owe_drop()
        with patch.object(self.vectors, "delete_ids"), self.assertRaisesRegex(binding.BindingFailure, "count-mismatch"):
            self.run_drop()
        self.assertFalse(self.record.ledger)
        self.assertTrue(self.vectors.rows)
        self.assertIn((DOC_ID, DROP_ID), self.record.owed)
        self.assertNotIn("settle drop", self.events)
        self.run_drop()
        self.assertFalse(self.record.owed)

    def test_drop_homes_refuses_an_unserved_collection_before_the_lock(self) -> None:
        self.record.generation_rows = [CANDIDATE]
        with self.assertRaisesRegex(binding.BindingFailure, "not-live"):
            self.run_drop()
        self.assertEqual(self.events, ["generations"])


class RecordAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-password")
        self.configuration = configuration(password)
        self.connection = _CapturedConnection()
        self.kwargs: dict[str, object] = {}

        def connect(**kwargs: object) -> _CapturedConnection:
            self.kwargs.update(kwargs)
            return self.connection

        self.record = binding.PsycopgBindingRecord(connect=connect, worker_settings=self.configuration)
        self.addCleanup(self.record.close)

    def test_drop_session_lock_survives_the_ledger_commit_until_close(self) -> None:
        self.record.lock_writer(DOC_ID)
        self.assertEqual(binding.WRITER_LOCK_SQL, upload.LOCK_SQL.replace("pg_try_advisory_lock", "pg_advisory_lock"))
        self.connection.rows = [(DIGEST,)]
        self.assertEqual(self.record.read_drop(DOC_ID, DROP_ID), (DIGEST,))
        identifier = binding.home_point_id(DOC_ID, DIGEST)
        self.record.delete_homes({NAME: {identifier: DIGEST}})
        self.assertFalse(self.connection.closed)
        self.connection.rows = [("settled",)]
        self.record.settle_drop(DOC_ID, DROP_ID)
        self.assertEqual(self.connection.statements, [
            (binding.WRITER_LOCK_SQL, (upload.LOCK_CLASS, DOC_ID)),
            (binding.DROP_READ_SQL, (DOC_ID, DROP_ID)),
            (binding.HOME_DELETE_SQL, ([NAME], [identifier], [DIGEST], header.BARE_HEADER_HASH)),
            (binding.DROP_SETTLE_SQL, (DOC_ID, DROP_ID)),
        ])
        self.assertEqual(self.connection.commits, len(self.connection.statements))
        self.record.close()
        self.assertTrue(self.connection.closed)

    def test_drop_record_distinguishes_stale_from_malformed_answers(self) -> None:
        self.assertIsNone(self.record.read_drop(DOC_ID, DROP_ID))
        self.connection.rows = [(None,)]
        self.assertEqual(self.record.read_drop(DOC_ID, DROP_ID), ())
        self.connection.rows = [("absent",)]
        self.record.settle_drop(DOC_ID, DROP_ID)
        for invalid in ((TEXT,), (DIGEST, TEXT)):
            self.connection.rows = [invalid]
            with self.assertRaisesRegex(binding.BindingFailure, "database"):
                self.record.read_drop(DOC_ID, DROP_ID)
        self.connection.rows = [(None,), (DIGEST,)]
        with self.assertRaisesRegex(binding.BindingFailure, "database"):
            self.record.read_drop(DOC_ID, DROP_ID)
        self.connection.rows = [(TEXT,)]
        with self.assertRaisesRegex(binding.BindingFailure, "database"):
            self.record.settle_drop(DOC_ID, DROP_ID)

    def test_writer_wait_takes_the_uploads_document_lock_for_one_transaction(self) -> None:
        before = self.connection.commits
        self.record.wait_for_writer(DOC_ID)
        self.assertEqual(self.connection.statements, [(binding.WRITER_WAIT_SQL, (binding.WRITER_LOCK_CLASS, DOC_ID))])
        self.assertEqual(self.connection.commits, before + 1)
        self.assertIn("pg_advisory_xact_lock", binding.WRITER_WAIT_SQL)
        self.assertEqual(upload.LOCK_CLASS, binding.WRITER_LOCK_CLASS)
        self.assertEqual(upload.LOCK_SQL.replace("pg_try_advisory_lock", "pg_advisory_xact_lock"), binding.WRITER_WAIT_SQL)

    def test_reads_and_ledger_and_guarded_mark_use_committed_record_transactions(self) -> None:
        self.connection.rows = [("pending",)]
        self.assertEqual(self.record.state(TENANT, DOC_ID), "pending")
        self.connection.rows = [("ready", DIGEST)]
        self.assertEqual(self.record.document(DOC_ID), binding.Document("ready", DIGEST))
        self.connection.rows = [(NAME, SPACE, "live")]
        self.assertEqual(self.record.generations(), (binding.Generation(NAME, SPACE, "live"),))
        chunks = chunks_for()
        self.connection.rows = [astuple(chunk) for chunk in chunks]
        self.assertEqual(self.record.chunks(DOC_ID), chunks)
        ledger = dense.LedgerRow(chunks[0].content_hash, header.BARE_HEADER_HASH, NAME, binding.point_id(chunks[0].chunk_id, TENANT))
        self.connection.rows = [(ledger.content_hash, ledger.header_hash, ledger.gen_id, uuid.UUID(ledger.point_id))]
        self.assertEqual(self.record.ledger_rows(SPACE, ((ledger.content_hash, ledger.header_hash),)), (ledger,))
        rehome = replace(ledger, point_id=binding.point_id(chunks[0].chunk_id, OTHER))
        before = self.connection.commits
        self.record.write_ledger([ledger], [rehome])
        self.assertEqual(self.connection.commits, before + 1)
        self.connection.rows = [("indexed",)]
        self.assertTrue(self.record.mark_indexed(TENANT, DOC_ID))
        self.connection.rows = []
        self.assertFalse(self.record.mark_indexed(TENANT, DOC_ID))
        self.assertEqual(self.connection.statements, [
            (binding.STATE_SQL, (TENANT, DOC_ID)), (binding.DOCUMENT_SQL, (DOC_ID,)),
            (binding.GENERATIONS_SQL, (matterslayout.COLLECTION_NAME,)), (binding.CHUNKS_SQL, (DOC_ID,)),
            (dense.LEDGER_ROWS_SQL, (SPACE, matterslayout.COLLECTION_NAME, [ledger.content_hash], [ledger.header_hash])),
            (dense.LEDGER_INSERT_SQL, (ledger.content_hash, ledger.header_hash, ledger.point_id, ledger.gen_id)),
            (dense.LEDGER_MATTERS_REHOME_SQL, (rehome.gen_id, rehome.point_id, rehome.content_hash, rehome.header_hash, rehome.gen_id)),
            (binding.MARK_SQL, (TENANT, DOC_ID)), (binding.MARK_SQL, (TENANT, DOC_ID)),
        ])
        self.assertEqual(self.connection.commits, len(self.connection.statements) - 1)
        self.assertEqual(self.kwargs["host"], self.configuration.database_host)
        self.assertEqual(self.kwargs["user"], self.configuration.database_role)
        self.assertIn("AND profile = 'matter'", binding.DOCUMENT_SQL)
        self.assertIn("ORDER BY ordinal", binding.CHUNKS_SQL)
        self.assertIn("AND state = 'pending' RETURNING", binding.MARK_SQL)
        self.assertIn("indexed_at = now()", binding.MARK_SQL)

    def test_mixed_pipeline_refuses(self) -> None:
        chunks = chunks_for()
        self.connection.rows = [astuple(chunks[0]), astuple(replace(chunks[1], pipeline="another-pipeline"))]
        with self.assertRaisesRegex(binding.BindingFailure, "invalid"):
            self.record.chunks(DOC_ID)

    def test_home_settlement_matches_pairs_and_commits_once_or_rolls_back(self) -> None:
        chunk = chunks_for()[0]
        identifier = binding.home_point_id(DOC_ID, chunk.content_hash)
        tenant_id = binding.point_id(chunk.chunk_id, TENANT)
        homes: binding.ListedHomes = {
            NAME: {identifier: chunk.content_hash, "unreadable": None}, PREVIOUS.gen_id: {identifier: chunk.content_hash},
        }
        copies = {chunk.content_hash: tenant_id}
        self.record.settle_homes(homes, CANDIDATE, copies)
        self.assertEqual(self.connection.commits, 1)
        self.assertEqual(self.connection.statements, [
            (binding.HOME_REHOME_SQL, (NAME, list(homes), [identifier] * 2, [chunk.content_hash] * 2,
                                      [tenant_id] * 2, header.BARE_HEADER_HASH, SPACE)),
            (binding.HOME_DELETE_SQL, (list(homes), [identifier] * 2, [chunk.content_hash] * 2, header.BARE_HEADER_HASH)),
        ])
        for statement, _ in self.connection.statements:
            self.assertIn("e.content_hash = points.content_hash AND e.header_hash = %s", statement)
            self.assertIn("e.gen_id = points.gen_id AND e.point_id = points.old_id", statement)
        self.connection.fail_commit = True
        with self.assertRaises(binding.BindingFailure) as raised:
            self.record.settle_homes(homes, CANDIDATE, copies)
        self.assertEqual(raised.exception.reason, "database")
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 1))
        self.assertNotIn("private database detail", str(raised.exception))

    def test_survivor_lock_and_rehome_or_delete_share_one_transaction(self) -> None:
        chunks = chunks_for()
        hashes = [chunk.content_hash for chunk in chunks]
        departing = [binding.point_id(chunk.chunk_id, TENANT) for chunk in chunks]
        survivor = "another-fictitious-tenant"
        replacements = [binding.point_id(chunk.chunk_id, survivor) for chunk in chunks]
        for rows, statement in (
            ([(survivor, "indexed"), (OTHER, "indexed")], (binding.SETTLE_REHOME_SQL, (
                hashes, departing, replacements, header.BARE_HEADER_HASH, SPACE, matterslayout.COLLECTION_NAME,
            ))),
            ([], (binding.SETTLE_DELETE_SQL, (
                hashes, departing, header.BARE_HEADER_HASH, SPACE, matterslayout.COLLECTION_NAME,
            ))),
        ):
            with self.subTest(survivors=rows):
                self.connection.rows = list(rows)
                self.connection.statements.clear()
                before = self.connection.commits
                self.record.settle(SPACE, TENANT, DOC_ID, chunks)
                self.assertEqual(self.connection.statements, [(binding.SURVIVORS_SQL, (DOC_ID, TENANT)), statement])
                self.assertEqual(self.connection.commits, before + 1)
        self.assertIn("doc_id = %s AND kb_id <> %s AND state IN ('pending', 'indexed')", binding.SURVIVORS_SQL)
        self.assertIn('ORDER BY kb_id COLLATE "C" FOR SHARE', binding.SURVIVORS_SQL)
        self.assertNotIn("gen_id =", binding.SETTLE_REHOME_SQL.split(" FROM ")[0])
        for sql in (binding.SETTLE_REHOME_SQL, binding.SETTLE_DELETE_SQL):
            # The ledger's key reaches each row; the departing point and the matters home guard it.
            self.assertIn("e.content_hash = points.content_hash AND e.header_hash = %s AND e.embedding_space = %s", sql)
            self.assertIn("e.point_id = points.old_id AND e.gen_id = home.gen_id AND home.collection = %s", sql)
            self.assertIn("home.embedding_space = e.embedding_space", sql)

    def test_last_unbind_deletes_listed_pairs_under_the_holder_lock(self) -> None:
        chunks = chunks_for()
        points = {identifier: digest for digest, identifier in binding.home_point_ids(DOC_ID, chunks).items()}
        first = next(iter(points))
        homes = {NAME: points, PREVIOUS.gen_id: {first: points[first]}}
        for holders in ([(OTHER, "pending")], [(OTHER, "indexed")], []):
            with self.subTest(holders=holders):
                self.connection.rows = list(holders)
                self.connection.statements.clear()
                before = self.connection.commits
                self.assertEqual(self.record.settle(SPACE, TENANT, DOC_ID, chunks, homes), not holders)
                self.assertEqual(self.connection.commits, before + 1)
                calls = self.connection.statements
                self.assertEqual(calls[0], (binding.SURVIVORS_SQL, (DOC_ID, TENANT)))
                expected = binding.SETTLE_REHOME_SQL if holders == [(OTHER, "indexed")] else binding.SETTLE_DELETE_SQL
                self.assertEqual(calls[1][0], expected)
                if holders:
                    self.assertEqual(len(calls), 2)
                else:
                    self.assertIn("e.content_hash = points.content_hash AND e.header_hash = %s", calls[2][0])
                    self.assertEqual(calls[2:], [(binding.HOME_DELETE_SQL, (
                        [NAME] * len(points) + [PREVIOUS.gen_id], [*points, first],
                        [*points.values(), points[first]], header.BARE_HEADER_HASH,
                    ))])

    def test_home_delete_failure_rolls_back_the_entire_departure(self) -> None:
        execute = self.connection.execute

        def refused(statement: str, parameters: tuple[object, ...]) -> None:
            if statement == binding.HOME_DELETE_SQL:
                raise psycopg.OperationalError(SLICES[0])
            execute(statement, parameters)

        chunks = chunks_for()
        homes = {NAME: {identifier: digest for digest, identifier in binding.home_point_ids(DOC_ID, chunks).items()}}
        with patch.object(self.connection, "execute", side_effect=refused), self.assertRaises(binding.BindingFailure) as raised:
            self.record.settle(SPACE, TENANT, DOC_ID, chunks, homes)
        self.assertEqual(raised.exception.reason, "database")
        self.assertNotIn(SLICES[0], repr(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (0, 1))

    def test_settlement_failure_rolls_back_the_survivor_lock_and_ledger_write(self) -> None:
        self.connection.rows = [(OTHER, "indexed")]
        execute = self.connection.execute

        def refused(statement: str, parameters: tuple[object, ...]) -> None:
            if statement == binding.SETTLE_REHOME_SQL:
                raise psycopg.OperationalError("FICTITIOUS_PRIVATE_ERROR")
            execute(statement, parameters)

        with patch.object(self.connection, "execute", side_effect=refused), self.assertRaises(binding.BindingFailure) as raised:
            self.record.settle(SPACE, TENANT, DOC_ID, chunks_for())
        self.assertEqual(raised.exception.reason, "database")
        self.assertEqual(self.connection.commits, 0)
        self.assertEqual(self.connection.rollbacks, 1)
        self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))

    def test_guarded_delete_reports_whether_the_removing_row_was_deleted(self) -> None:
        self.connection.rows = [("removing",)]
        self.assertTrue(self.record.delete_binding(TENANT, DOC_ID))
        self.connection.rows = []
        self.assertFalse(self.record.delete_binding(TENANT, DOC_ID))
        self.assertEqual(self.connection.statements, [(binding.DELETE_BINDING_SQL, (TENANT, DOC_ID))] * 2)
        self.assertIn("AND state = 'removing' RETURNING state", binding.DELETE_BINDING_SQL)
        self.assertEqual(self.connection.commits, 2)

    def test_database_failure_is_content_free_and_rolls_back(self) -> None:
        self.connection.fail_execute = True
        with self.assertRaises(binding.BindingFailure) as raised:
            self.record.state(TENANT, DOC_ID)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", psycopg.OperationalError.__name__))
        self.assertEqual(self.connection.rollbacks, 1)
        self.assertNotIn("private database detail", str(raised.exception))
