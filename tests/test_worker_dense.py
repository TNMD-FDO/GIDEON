"""Dense projections, transactional embedding records, and checked HTTP adapters."""

import copy
import fcntl
import hashlib
import io
import json
import logging
import math
import tempfile
import threading
import unittest
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, astuple, fields, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import httpx
import psycopg
from test_worker_caselaw import _CapturedConnection
from test_worker_lexical import (
    GEO,
    NAME,
    NOW,
    TEXT,
    StreamConnection,
    chunk_for,
    citation_for,
    configuration,
    inputs_for,
    opinion_for,
    opinion_row,
    sample_scope,
)

from gideon.host import cas
from gideon.host.index import header, matterslayout, sample
from gideon.worker import caselaw, chunker, dense, lexical, logs, settings, treatment

WIDTH = 3
SERVED = "fictitious-embedding-model"


def info_for(status: str = "green", indexed: int = 7) -> dict[str, Any]:
    return {
        "status": status, "optimizer_status": "ok", "points_count": 9,
        "indexed_vectors_count": indexed,
        "config": {
            "params": {"vectors": {"size": WIDTH, **dense.COLLECTION_CONFIG["vectors"]}},
            "hnsw_config": {**dense.COLLECTION_CONFIG["hnsw_config"], "full_scan_threshold": 17},
            "quantization_config": {
                "scalar": {**dense.COLLECTION_CONFIG["quantization_config"]["scalar"], "quantile": 0.9},
            },
            "optimizer_config": {"indexing_threshold": dense.SHIPPED_INDEXING_THRESHOLD},
        },
        "payload_schema": {},
    }


def response(result: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps({"status": "ok", "result": result}))


def answer(value: object, status: int = 200, *, envelope: bool = True) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        if envelope:
            return response(value, status)
        return httpx.Response(status, content=json.dumps(value))

    return respond


class Projections(unittest.TestCase):
    def test_point_id_is_stable_canonical_and_uses_only_the_first_half(self) -> None:
        chunk = chunk_for()
        expected = str(uuid.UUID(hex=chunk.chunk_id[:32]))
        self.assertEqual(dense.point_id(chunk.chunk_id), expected)
        self.assertEqual(dense.point_id(chunk.chunk_id[:32] + "f" * 32), expected)
        other = replace(chunk, chunk_id="abcdef01" * 8)
        self.assertEqual(dense.point_id(other.chunk_id), str(uuid.UUID(hex=other.chunk_id[:32])))
        self.assertNotEqual(dense.point_id(other.chunk_id), expected)
        self.assertEqual(str(uuid.UUID(expected)), expected)

    def test_payload_has_only_record_filter_keys_and_omits_an_absent_circuit(self) -> None:
        chunk, opinion = chunk_for(), opinion_for()
        keys = lexical.TextKeys("fictitious-cluster", True)
        payload = dense.payload_for(chunk, opinion, GEO, keys)
        self.assertEqual(payload, {
            "chunk_id": chunk.chunk_id, "court": opinion.court,
            "circuit": GEO[opinion.court].circuit,
            "decided_date": datetime.combine(opinion.decided_date, datetime.min.time(), UTC).isoformat(),
            "precedential": opinion.precedential, "section_type": chunk.section_type,
            "dupe_cluster": keys.dupe_cluster, "boilerplate": keys.boilerplate,
        })
        geography = {opinion.court: treatment.Geography("state", None, "fictional-state")}
        self.assertEqual(dense.payload_for(chunk, opinion, geography, keys), {key: value for key, value in payload.items() if key != "circuit"})
        for sentinel in (TEXT, opinion.docket, *opinion.reporter_cites):
            self.assertNotIn(sentinel or "absent-caption", str(payload))

    def test_grouping_preserves_representatives_and_all_duplicate_chunks(self) -> None:
        first = chunk_for()
        duplicate = replace(first, chunk_id="2" * 64, doc_id="d" * 64)
        different = chunk_for(3)
        bare = header.BARE_HEADER_HASH
        groups = dense.group_by_hash(((first, TEXT[2:], "", bare), (different, TEXT[3:], "", bare),
                                      (duplicate, TEXT[2:], "", bare)))
        self.assertEqual(groups, (
            dense.TextGroup(TEXT[2:], (first, duplicate), bare, 0), dense.TextGroup(TEXT[3:], (different,), bare, 0),
        ))
        self.assertEqual(dense.group_by_hash(()), ())
        self.assertEqual(lexical.slice_for(TEXT, first), groups[0].text)

    def test_packing_keeps_order_and_obeys_both_bounds(self) -> None:
        bare = header.BARE_HEADER_HASH
        groups = tuple(dense.TextGroup(f"fictitious-text-{index}", (replace(chunk_for(), token_count=1),), bare, 0)
                       for index in range(dense.EMBED_BATCH_TEXTS + 1))
        packed = dense.pack_requests(groups)
        self.assertEqual(packed, (groups[:dense.EMBED_BATCH_TEXTS], groups[dense.EMBED_BATCH_TEXTS:]))
        token_groups = tuple(dense.TextGroup(f"fictitious-text-{index}", (replace(chunk_for(), token_count=count),), bare, 0)
                             for index, count in enumerate((4, 6, 1)))
        with patch.object(dense, "EMBED_BATCH_TOKENS", 10):
            self.assertEqual(dense.pack_requests(token_groups), (token_groups[:2], token_groups[2:]))
        self.assertEqual(dense.pack_requests(()), ())
        at_cap = dense.TextGroup("fictitious-long-text", (replace(chunk_for(), token_count=dense.EMBED_TEXT_TOKEN_CAP),), bare, 0)
        self.assertEqual(dense.pack_requests((at_cap,)), ((at_cap,),))
        over_cap = replace(at_cap, chunks=(replace(at_cap.chunks[0], token_count=dense.EMBED_TEXT_TOKEN_CAP + 1),))
        with self.assertRaises(dense.DenseFailure) as raised:
            dense.pack_requests((*groups, over_cap))
        self.assertEqual(raised.exception.reason, "chunk-too-long")

    def test_header_bytes_count_against_the_batch_token_bound(self) -> None:
        line = "Fictitious Áster"
        digest = header.header_hash(line)
        first, second = replace(chunk_for(), token_count=4), replace(chunk_for(3), token_count=6)
        groups = dense.group_by_hash(((first, TEXT[2:], line, digest), (second, TEXT[3:], line, digest)))
        header_bytes = len(line.encode("utf-8"))
        self.assertEqual(tuple(group.header_bytes for group in groups), (header_bytes, header_bytes))
        total = first.token_count + second.token_count + 2 * header_bytes
        with patch.object(dense, "EMBED_BATCH_TOKENS", total):
            self.assertEqual(dense.pack_requests(groups), (groups,))
        with patch.object(dense, "EMBED_BATCH_TOKENS", total - 1):
            self.assertEqual(dense.pack_requests(groups), ((groups[0],), (groups[1],)))

    def test_config_compare_checks_only_release_keys(self) -> None:
        config = info_for()["config"]
        self.assertTrue(dense.config_matches(config, WIDTH))
        config["optimizer_config"]["indexing_threshold"] = dense.FILL_INDEXING_THRESHOLD
        self.assertTrue(dense.config_matches(config, WIDTH))
        for path, value in (
            (("params", "vectors", "size"), WIDTH + 1),
            (("params", "vectors", "distance"), "Euclid"),
            (("params", "vectors", "datatype"), "float32"),
            (("params", "vectors", "on_disk"), False),
            (("hnsw_config", "m"), dense.COLLECTION_CONFIG["hnsw_config"]["m"] + 1),
            (("hnsw_config", "ef_construct"), 1),
            (("quantization_config", "scalar", "type"), "int4"),
            (("quantization_config", "scalar", "always_ram"), False),
        ):
            changed = copy.deepcopy(config)
            target = changed
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path):
                self.assertFalse(dense.config_matches(changed, WIDTH))
        self.assertFalse(dense.config_matches({}, WIDTH))
        config["params"]["vectors"]["on_disk"] = 1
        self.assertFalse(dense.config_matches(config, WIDTH))

    def test_counts_fields_and_failures_follow_the_closed_contract(self) -> None:
        self.assertEqual(tuple(field.name for field in fields(dense.DenseCounts)), dense.DENSE_COUNT_KEYS)
        self.assertTrue(all(type(value) is int for value in asdict(dense.DenseCounts()).values()))
        for reason in dense.DENSE_FAILURE_REASONS:
            failure = dense.DenseFailure(reason, error="FICTITIOUS_PRIVATE_DETAIL")
            self.assertEqual(failure.reason, reason)
            self.assertEqual(str(failure), reason)
        with self.assertRaises(ValueError):
            dense.DenseFailure("fictitious-unknown-reason")
        dense.NoBackOff().wait_before()


class LedgerConnection(_CapturedConnection):
    def __init__(self) -> None:
        super().__init__()
        self.fail_statement: str | None = None
        self.rowcount = 0
        self.manifest: set[tuple[object, object]] = set()
        self.ledger: set[tuple[object, object]] = set()
        self.stored_counts: dict[str, object] = {}
        self.pending_manifest: set[tuple[object, object]] = set()
        self.pending_ledger: set[tuple[object, object]] = set()
        self.pending_counts: dict[str, object] | None = None

    def execute(self, statement: str, parameters: tuple[object, ...]) -> None:
        super().execute(statement, parameters)
        if statement == self.fail_statement:
            raise psycopg.OperationalError("FICTITIOUS_PRIVATE_DETAIL")
        if statement == dense.MANIFEST_INSERT_SQL:
            key = (parameters[0], parameters[1])
            self.rowcount = int(key not in self.manifest | self.pending_manifest)
            self.pending_manifest.add(key)
        elif statement == dense.LEDGER_INSERT_SQL:
            self.pending_ledger.add((parameters[0], parameters[1]))
        elif statement == dense.PROGRESS_SQL:
            self.pending_counts = json.loads(cast(str, parameters[0]))

    def commit(self) -> None:
        super().commit()
        self.manifest.update(self.pending_manifest)
        self.ledger.update(self.pending_ledger)
        if self.pending_counts is not None:
            self.stored_counts = self.pending_counts
        self.pending_manifest.clear()
        self.pending_ledger.clear()
        self.pending_counts = None

    def rollback(self) -> None:
        super().rollback()
        self.pending_manifest.clear()
        self.pending_ledger.clear()
        self.pending_counts = None


class RecordAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-secret", encoding="utf-8")
        self.writer, self.stream = LedgerConnection(), StreamConnection()
        worker_settings = configuration(password)
        self.configuration = worker_settings
        record_kwargs = {**settings.connection_kwargs(worker_settings), "autocommit": False}
        corpus_kwargs = {**settings.corpus_connection_kwargs(worker_settings), "autocommit": False}
        self.calls: list[dict[str, object]] = []

        def connect(**kwargs: object):
            self.calls.append(kwargs)
            if kwargs == record_kwargs:
                return self.writer
            self.assertEqual(kwargs, corpus_kwargs)
            return self.stream

        self.record = dense.PsycopgGenerations(connect=connect, worker_settings=worker_settings)
        self.addCleanup(self.record.close)
        chunk = chunk_for()
        self.row = dense.LedgerRow(chunk.content_hash, header.BARE_HEADER_HASH, NAME, dense.point_id(chunk.chunk_id))

    def test_record_inherits_the_existing_reads_state_and_cleanup(self) -> None:
        for name in ("read", "resume", "fail", "chunks", "opinion", "close"):
            with self.subTest(name=name):
                self.assertIs(getattr(dense.PsycopgGenerations, name), getattr(lexical.PsycopgGenerations, name))
        generation = lexical.Generation(NAME, "caselaw", "e" * 64, "1.2.3", "fictitious-space", "building")
        self.writer.rows = [astuple(generation)]
        self.assertEqual(self.record.read(NAME), generation)
        self.stream.rows = [astuple(chunk_for())]
        self.assertEqual(self.record.chunks(chunk_for().doc_id, chunk_for().pipeline), (chunk_for(),))
        self.stream.rows = [opinion_row(opinion_for())]
        self.assertEqual(self.record.opinion(opinion_for().doc_id), opinion_for())
        self.record.resume(NAME)
        self.record.fail(NAME, "embed")
        self.assertEqual(self.writer.statements[-1], (lexical.FAIL_SQL, ("embed", NAME)))

    def test_manifest_ledger_and_actual_insert_count_commit_together_without_text(self) -> None:
        document = lexical.Document("a" * 64, "b" * 64, "fictions", 419)
        counts = dense.DenseCounts(dense_manifest=4)
        updated = self.record.progress(NAME, counts, (self.row,), documents=(document, document))
        self.assertEqual(updated.dense_manifest, 5)
        self.assertEqual(self.writer.commits, 1)
        self.assertEqual(self.writer.ledger, {(self.row.content_hash, self.row.header_hash)})
        self.assertEqual(self.writer.manifest, {(NAME, sample.source_id(document.source, document.opinion_id))})
        self.assertEqual(self.writer.stored_counts, asdict(updated))
        inserts = [(sql, parameters) for sql, parameters in self.writer.statements if sql == dense.MANIFEST_INSERT_SQL]
        self.assertEqual(inserts, [(dense.MANIFEST_INSERT_SQL, (
            NAME, sample.source_id(document.source, document.opinion_id), document.canonical_text_sha256, document.doc_id,
        ))] * 2)
        self.assertIn("ON CONFLICT DO NOTHING", dense.MANIFEST_INSERT_SQL)
        self.assertNotIn(TEXT, str(inserts))
        self.assertNotIn(opinion_for().docket, str(inserts))
        again = self.record.progress(NAME, updated, documents=(document,))
        self.assertEqual(again.dense_manifest, updated.dense_manifest)
        self.assertEqual(self.writer.stored_counts, asdict(again))
        self.assertEqual(self.writer.commits, 2)

    def test_manifest_or_progress_failure_rolls_back_the_whole_record_batch(self) -> None:
        document = lexical.Document("a" * 64, "b" * 64, "fictions", 419)
        for statement in (dense.MANIFEST_INSERT_SQL, dense.PROGRESS_SQL):
            with self.subTest(statement=statement):
                self.writer.fail_statement = statement
                with self.assertRaises(dense.DenseFailure) as raised:
                    self.record.progress(NAME, dense.DenseCounts(), (self.row,), documents=(document,))
                self.assertEqual(raised.exception.reason, "database")
                self.assertEqual(self.writer.commits, 0)
                self.assertEqual(self.writer.ledger, set())
                self.assertEqual(self.writer.manifest, set())
                self.assertEqual(self.writer.stored_counts, {})
        self.assertEqual(self.writer.rollbacks, 2)

    def test_grouped_chunk_counts_use_the_corpus_without_committing_an_open_stream(self) -> None:
        document = lexical.Document("a" * 64, "b" * 64, "fictions", 419)
        self.stream.rows = [astuple(document), astuple(replace(document, doc_id="c" * 64))]
        stream = self.record.documents("caselaw", "fictions", NOW.date(), ("court1",))
        self.addCleanup(getattr(stream, "close", lambda: None))
        self.assertEqual(next(stream), document)
        self.stream.rows = [(document.doc_id, 7)]
        self.assertEqual(self.record.chunk_counts((document.doc_id, "d" * 64), chunk_for().pipeline), {document.doc_id: 7})
        self.assertEqual(self.stream.commits, 0)
        self.assertEqual(self.writer.statements, [])
        sql, parameters = self.stream.statements[-1]
        self.assertEqual(parameters, ([document.doc_id, "d" * 64], chunk_for().pipeline))
        self.assertIn("COUNT(*)", sql)
        self.assertIn("GROUP BY doc_id", sql)
        self.assertIn("doc_id = ANY(%s)", sql)

    def test_scope_count_and_documents_bind_the_same_document_limit_before_chunks(self) -> None:
        for limit in (None, 3):
            with self.subTest(limit=limit):
                self.stream.rows = [(19,)]
                self.assertEqual(self.record.scope_total("caselaw", "fictions", NOW.date(), ("court1",), "1.2.3", limit), 19)
                self.assertEqual(self.stream.statements[-1], (dense.SCOPE_TOTAL_SQL, ("caselaw", "fictions", NOW.date(), ["court1"], limit, "1.2.3")))
                self.assertEqual(dense.SCOPE_TOTAL_SQL.count("COUNT("), 1)
                self.assertIn("JOIN (" + lexical.DOCUMENTS_SQL + " LIMIT %s) AS scope", dense.SCOPE_TOTAL_SQL)
                self.assertTrue(dense.SCOPE_TOTAL_SQL.endswith("WHERE c.pipeline = %s"))
        self.stream.rows = [("a" * 64, "b" * 64, "fictions", 1)]
        self.assertEqual(list(self.record.documents("caselaw", "fictions", NOW.date(), ("court1",), 3)), [lexical.Document("a" * 64, "b" * 64, "fictions", 1)])
        self.assertEqual(self.stream.statements, [
            *((dense.SCOPE_TOTAL_SQL, ("caselaw", "fictions", NOW.date(), ["court1"], limit, "1.2.3"))
              for limit in (None, 3)),
            (dense.DOCUMENTS_SQL, ("caselaw", "fictions", NOW.date(), ["court1"], 3)),
        ])
        self.assertEqual(self.stream.names, ["dense_documents"])
        self.assertEqual(self.stream.itersize, dense.DOCUMENT_BATCH_SIZE)

    def test_ledger_read_insert_and_rehome_bind_space_hash_pair_and_canonical_uuid(self) -> None:
        other = replace(self.row, header_hash=header.header_hash("Fictitious header"), point_id=dense.point_id("f" * 64))
        rows = (self.row, other)
        self.writer.rows = [(row.content_hash, row.header_hash, row.gen_id, uuid.UUID(row.point_id)) for row in rows]
        pairs = tuple((row.content_hash, row.header_hash) for row in rows)
        self.assertEqual(self.record.ledger_rows("fictitious-space", "caselaw", pairs), rows)
        self.assertEqual(self.writer.statements[-1], (dense.LEDGER_ROWS_SQL, (
            "fictitious-space", "caselaw", [self.row.content_hash, other.content_hash], [self.row.header_hash, other.header_hash],
        )))
        self.assertIn("SELECT e.content_hash, e.header_hash, e.gen_id, e.point_id FROM chunk_embeddings AS e", dense.LEDGER_ROWS_SQL)
        self.assertIn("JOIN index_generations AS g ON g.gen_id = e.gen_id", dense.LEDGER_ROWS_SQL)
        self.assertIn("e.embedding_space = %s AND g.collection = %s AND (e.content_hash, e.header_hash) IN", dense.LEDGER_ROWS_SQL)
        self.assertIn("FROM unnest(%s::text[], %s::text[])", dense.LEDGER_ROWS_SQL)
        self.record.progress(NAME, dense.DenseCounts(), (self.row,), (self.row,))
        self.assertEqual(self.writer.statements[-3], (dense.LEDGER_INSERT_SQL, (
            self.row.content_hash, self.row.header_hash, self.row.point_id, self.row.gen_id,
        )))
        self.assertIn("ON CONFLICT DO NOTHING", dense.LEDGER_INSERT_SQL)
        self.assertIn("content_hash, header_hash, embedding_space, gen_id", dense.LEDGER_INSERT_SQL)
        self.assertEqual(self.writer.statements[-2], (dense.LEDGER_REHOME_SQL, (
            self.row.gen_id, self.row.point_id, self.row.content_hash, self.row.header_hash, self.row.gen_id,
        )))
        self.assertIn("embedded_at = now()", dense.LEDGER_REHOME_SQL)
        self.assertIn("WHERE content_hash = %s AND header_hash = %s AND embedding_space =", dense.LEDGER_REHOME_SQL)
        self.assertEqual(self.writer.statements[-1][0], dense.PROGRESS_SQL)
        self.assertEqual(self.writer.commits, 2)

    def test_matters_rehome_guards_the_current_home_collection_and_space(self) -> None:
        self.assertEqual(dense.LEDGER_MATTERS_REHOME_SQL, dense.LEDGER_REHOME_SQL + (
            " AND EXISTS (SELECT 1 FROM index_generations AS home WHERE home.gen_id = chunk_embeddings.gen_id "
            f"AND home.collection = '{matterslayout.COLLECTION_NAME}' AND home.embedding_space = chunk_embeddings.embedding_space)"
        ))
        self.assertIn("(SELECT embedding_space FROM index_generations WHERE gen_id = %s)", dense.LEDGER_MATTERS_REHOME_SQL)

    def test_start_clears_all_dense_keys_and_keeps_the_lexical_counts(self) -> None:
        counts = dense.DenseCounts(dense_total=19, dense_scope=7, dense_limit=3)
        self.record.start(NAME, counts)
        sql, parameters = self.writer.statements[-1]
        self.assertEqual(sql, dense.START_SQL)
        self.assertIn("(counts - %s::text[]) || %s::jsonb", sql)
        self.assertEqual(parameters[0], list(dense.DENSE_COUNT_KEYS))
        payload = json.loads(cast(str, parameters[1]))
        self.assertEqual(payload, asdict(counts))
        self.assertEqual(payload["dense_hour_seconds"], 0)
        self.assertEqual(asdict(dense.DenseCounts())["dense_limit"], 0)
        self.assertEqual(parameters[-1], NAME)

    def test_progress_commits_ledger_and_counts_once_without_committing_the_stream(self) -> None:
        self.record.start(NAME, dense.DenseCounts())
        self.stream.rows = [("a" * 64, "b" * 64, "fictions", 1), ("c" * 64, "d" * 64, "fictions", 2)]
        documents = self.record.documents("caselaw", "fictions", NOW.date(), ("court1",))
        next(documents)
        baseline = self.writer.commits
        counts = dense.DenseCounts(dense_embedded=7, dense_tokens=91)
        self.record.progress(NAME, counts, (self.row, replace(self.row, content_hash="c" * 64)))
        self.assertEqual(self.writer.commits, baseline + 1)
        self.assertEqual(self.stream.commits, 0)
        self.assertEqual([sql for sql, _parameters in self.writer.statements[-3:]], [dense.LEDGER_INSERT_SQL, dense.LEDGER_INSERT_SQL, dense.PROGRESS_SQL])
        self.assertEqual(json.loads(cast(str, self.writer.statements[-1][1][0])), asdict(counts))
        self.assertEqual(len(list(documents)), 1)
        self.assertEqual(self.stream.commits, 1)
        self.assertEqual(len(self.calls), 2)

    def test_corpus_reads_and_dense_record_transactions_preserve_the_live_stream(self) -> None:
        """Corpus cursor reads and sibling ledger commits use separate databases."""

        self.stream.rows = [(19,)]
        self.assertEqual(self.record.scope_total("caselaw", "fictions", NOW.date(), ("court1",), "1.2.3"), 19)
        self.assertEqual(self.stream.commits, 0)
        config = self.configuration
        self.assertEqual(self.calls, [{
            "host": config.corpus_database_host, "port": config.corpus_database_port,
            "dbname": config.corpus_database_name, "user": config.corpus_database_role,
            "password": "fictitious-secret", "autocommit": False,
        }])
        documents = (lexical.Document("a" * 64, "b" * 64, "fictions", 1), lexical.Document("c" * 64, "d" * 64, "fictions", 2))
        self.stream.rows = [astuple(document) for document in documents]
        stream = self.record.documents("caselaw", "fictions", NOW.date(), ("court1",))
        self.addCleanup(getattr(stream, "close", lambda: None))
        self.assertEqual(next(stream), documents[0])
        chunk = chunk_for()
        citation = citation_for(10, 20, "7 Fiction 11", None)
        opinion = opinion_for()
        for value, row, operation, expected in (
            (chunk, astuple(chunk), lambda: self.record.chunks(chunk.doc_id, chunk.pipeline), (chunk,)),
            (citation, astuple(citation), lambda: self.record.citations(citation.doc_id, chunk.pipeline), (citation,)),
            (opinion, opinion_row(opinion), lambda: self.record.opinion(opinion.doc_id), opinion),
        ):
            with self.subTest(row=type(value).__name__):
                self.stream.rows = [row]
                self.assertEqual(operation(), expected)
                self.assertEqual(self.stream.commits, 0)
                self.assertEqual(self.writer.statements, [])
        self.stream.rows = [(7,)]
        self.assertEqual(self.record.scope_total("caselaw", "fictions", NOW.date(), ("court1",), "1.2.3", 3), 7)
        self.assertEqual(self.stream.commits, 0)
        generation = lexical.Generation(NAME, "caselaw", "e" * 64, "1.2.3", "fictitious-space", "building")
        self.writer.rows = [astuple(generation)]
        self.assertEqual(self.record.read(NAME), generation)
        self.assertEqual(self.writer.commits, 1)
        self.assertEqual(self.calls[1], {
            "host": config.database_host, "port": config.database_port,
            "dbname": config.database_name, "user": config.database_role,
            "password": "fictitious-secret", "autocommit": False,
        })
        self.writer.rows = [astuple(self.row)]
        self.assertEqual(self.record.ledger_rows("fictitious-space", "caselaw", ((self.row.content_hash, self.row.header_hash),)), (self.row,))
        self.assertEqual(self.writer.commits, 2)
        counts = dense.DenseCounts(dense_total=19, dense_scope=7, dense_embedded=3)
        for write in (
            lambda: self.record.resume(NAME),
            lambda: self.record.start(NAME, counts),
            lambda: self.record.progress(NAME, counts, (self.row,), (self.row,)),
            lambda: self.record.finish(NAME, counts, NOW, True),
            lambda: self.record.finish(NAME, counts, NOW, False),
            lambda: self.record.fail(NAME, "embed"),
        ):
            before = self.writer.commits
            write()
            self.assertEqual(self.writer.commits, before + 1)
            self.assertEqual(self.stream.commits, 0)
        self.assertEqual(next(stream), documents[1])
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertEqual(len(self.calls), 2)

    def test_progress_rehomes_in_the_same_transaction_as_inserts_and_counts(self) -> None:
        copied = replace(self.row, content_hash="f" * 64)
        self.record.progress(NAME, dense.DenseCounts(dense_copied=1), (self.row,), (copied,))
        self.assertEqual([sql for sql, _parameters in self.writer.statements], [
            dense.LEDGER_INSERT_SQL, dense.LEDGER_REHOME_SQL, dense.PROGRESS_SQL,
        ])
        self.assertEqual(self.writer.commits, 1)
        self.writer.fail_statement = dense.PROGRESS_SQL
        with self.assertRaises(dense.DenseFailure):
            self.record.progress(NAME, dense.DenseCounts(), (self.row,), (copied,))
        self.assertEqual(self.writer.commits, 1)
        self.assertEqual(self.writer.rollbacks, 1)

    def test_limited_finish_merges_only_counts_and_full_finish_completes_both_halves(self) -> None:
        counts = dense.DenseCounts(dense_limit=3)
        self.record.finish(NAME, counts, NOW, True)
        self.assertEqual(self.writer.statements[-1], (dense.PROGRESS_SQL, (json.dumps(asdict(counts)), NAME)))
        unlimited = replace(counts, dense_limit=0)
        self.record.finish(NAME, unlimited, NOW, False)
        self.assertEqual(self.writer.statements[-1], (dense.FINISH_SQL, (json.dumps(asdict(unlimited)), NOW, NOW, NAME)))
        self.assertIn("lexical_built_at IS NOT NULL THEN COALESCE(built_at, %s) ELSE NULL", dense.FINISH_SQL)
        self.assertIn("state = 'building' AND lexical_built_at IS NOT NULL THEN 'built' ELSE state", dense.FINISH_SQL)
        self.assertNotIn("bytes =", dense.FINISH_SQL)

    def test_failure_after_ledger_insert_rolls_back_without_committing_counts(self) -> None:
        self.writer.fail_statement = dense.PROGRESS_SQL
        with self.assertRaises(dense.DenseFailure) as raised:
            self.record.progress(NAME, dense.DenseCounts(), (self.row,))
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertEqual(self.writer.commits, 0)
        self.assertEqual(self.writer.rollbacks, 1)
        self.assertEqual([sql for sql, _parameters in self.writer.statements], [dense.LEDGER_INSERT_SQL, dense.PROGRESS_SQL])
        self.assertNotIn("FICTITIOUS_PRIVATE_DETAIL", str(raised.exception))

    def test_commit_failure_and_reused_database_failure_are_safe(self) -> None:
        self.writer.fail_commit = True
        with self.assertRaises(dense.DenseFailure):
            self.record.progress(NAME, dense.DenseCounts(), (self.row,))
        self.assertEqual(self.writer.rollbacks, 1)
        self.writer.fail_execute = True
        with self.assertRaises(lexical.LexicalFailure) as raised:
            self.record.read(NAME)
        self.assertEqual(raised.exception.reason, "database")


class HttpAdapters(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-database-password", encoding="utf-8")
        self.vector_key = Path(temporary.name) / "vector-key"
        self.embed_key = Path(temporary.name) / "embed-key"
        self.vector_key.write_text("fictitious-vector-key", encoding="utf-8")
        self.embed_key.write_text("fictitious-embed-key", encoding="utf-8")
        self.configuration = replace(configuration(password), qdrant_key_file=self.vector_key, embed_key_file=self.embed_key)
        self.requests: list[httpx.Request] = []
        self.waits: list[float] = []
        self.clock = 0.0

    def pause(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.clock += seconds

    def transport(self, handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        return httpx.MockTransport(respond)

    def store(self, handler: Callable[[httpx.Request], httpx.Response], *, cutoff: float | None = None) -> dense.HttpxVectorStore:
        store = dense.HttpxVectorStore(self.configuration, transport=self.transport(handler), sleep=self.pause, monotonic=lambda: self.clock, cutoff=cutoff)
        self.addCleanup(store.close)
        return store

    def embedder(self, handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> dense.HttpxEmbedder:
        embedder = dense.HttpxEmbedder(SERVED, WIDTH, self.configuration, transport=self.transport(handler), sleep=self.pause,
                                      monotonic=lambda: self.clock, **kwargs)
        self.addCleanup(embedder.close)
        return embedder

    def test_request_failures_keep_their_kind_under_the_store_reason(self) -> None:
        def raising(error: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
            def respond(request: httpx.Request) -> httpx.Response:
                raise error("fictitious failure", request=request)

            return respond

        cases: tuple[tuple[str, Callable[[httpx.Request], httpx.Response], str], ...] = (
            ("transport", raising(httpx.ConnectError), "ConnectError"),
            ("timeout", raising(httpx.ReadTimeout), "ReadTimeout"),
            ("busy", answer({}, 503), "HttpStatus5xx"),
            ("busy", answer({}, 429), "HttpStatus4xx"),
            ("rejected", answer({}, 400), "HttpStatus4xx"),
        )
        for kind, respond, error in cases:
            with self.subTest(kind=kind, error=error):
                with self.assertRaises(dense.DenseFailure) as raised:
                    self.store(respond).count(NAME, {"kb_id": "matter-a"})
                self.assertEqual((raised.exception.reason, raised.exception.kind, raised.exception.error),
                                 ("store", kind, error))

    def test_matter_points_scroll_one_tenant_by_point_id(self) -> None:
        ids = [str(uuid.UUID(int=number)) for number in (1, 2, 3)]

        def point(identifier: str, kb_id: str = "matter-a") -> dict[str, object]:
            return {"id": identifier, "payload": {
                "chunk_id": f"chunk-{identifier[-1]}", "doc_id": "d" * 64, "kb_id": kb_id, "dupe_cluster": "e" * 64,
            }}

        pages = iter(({"points": [point(ids[0]), point(ids[1])], "next_page_offset": ids[2]},
                      {"points": [point(ids[2])], "next_page_offset": None}))
        points = list(self.store(lambda request: response(next(pages))).matter_points(NAME, "matter-a", 2))
        self.assertEqual([entry.point_id for entry in points], ids)
        bodies = [json.loads(request.content) for request in self.requests]
        self.assertEqual([request.url.path for request in self.requests], [f"/collections/{NAME}/points/scroll"] * 2)
        self.assertEqual(bodies[0], {
            "filter": {"must": [{"key": "kb_id", "match": {"value": "matter-a"}}]}, "limit": 2,
            "with_payload": list(lexical.MATTER_FIELDS), "with_vector": False,
        })
        self.assertEqual(bodies[1]["offset"], ids[2])
        refused = (
            {"points": [point(ids[0], kb_id="matter-b")], "next_page_offset": None},
            {"points": [point(ids[1]), point(ids[0])], "next_page_offset": None},
            {"points": [point(ids[1])], "next_page_offset": ids[0]},
            {"points": [point(ids[0])]},
        )
        for page in refused:
            with self.subTest(page=page):
                with self.assertRaises(dense.DenseFailure) as raised:
                    list(self.store(answer(page)).matter_points(NAME, "matter-a", 5))
                self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "InvalidScrollReply"))

    def test_store_requests_auth_config_optimizer_and_awaited_operations(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return response(info_for())
            if request.url.path.endswith(("/index", "/points")):
                return response({"status": "completed"})
            return response(True)

        store = self.store(handler)
        self.assertEqual(store.info(NAME), info_for())
        store.create(NAME, WIDTH)
        self.assertEqual(json.loads(self.requests[-1].content), {**dense.COLLECTION_CONFIG, "vectors": {"size": WIDTH, **dense.COLLECTION_CONFIG["vectors"]}})
        store.ensure_indexes(NAME)
        indexes = self.requests[2:]
        self.assertEqual([json.loads(request.content) for request in indexes], [
            {"field_name": name, "field_schema": schema} for name, schema in dense.PAYLOAD_INDEXES.items()
        ])
        self.assertIn({"field_name": "dupe_cluster", "field_schema": "keyword"}, [json.loads(request.content) for request in indexes])
        self.assertIn({"field_name": "boilerplate", "field_schema": "bool"}, [json.loads(request.content) for request in indexes])
        self.assertTrue(all(request.url.params["wait"] == "true" for request in indexes))
        store.set_indexing(NAME, dense.FILL_INDEXING_THRESHOLD)
        self.assertEqual(self.requests[-1].method, "PATCH")
        self.assertEqual(json.loads(self.requests[-1].content), {"optimizers_config": {"indexing_threshold": dense.FILL_INDEXING_THRESHOLD}})
        point = dense.Point(dense.point_id(chunk_for().chunk_id), (0.1, 0.2, 0.3), dense.payload_for(chunk_for(), opinion_for(), GEO, lexical.TextKeys(chunk_for().content_hash, False)))
        store.upsert(NAME, (point,))
        self.assertEqual(self.requests[-1].url.params["wait"], "true")
        self.assertEqual(json.loads(self.requests[-1].content), json.loads(json.dumps({"points": [asdict(point)]})))
        for request in self.requests:
            self.assertEqual(request.headers["api-key"], self.vector_key.read_text())
            self.assertEqual(request.url.host, "vectors.example.test")
            self.assertEqual(request.extensions["timeout"], dense.HTTP_TIMEOUT.as_dict())
            self.assertNotIn("Authorization", request.headers)

    def test_new_clients_reread_their_own_keys_and_missing_keys_fail_local(self) -> None:
        first_store = self.store(lambda request: response(None, 404))
        first_store.info(NAME)
        first_key = self.requests[-1].headers["api-key"]
        self.vector_key.write_text("fictitious-rotated-vector-key", encoding="utf-8")
        self.store(lambda request: response(None, 404)).info(NAME)
        self.assertNotEqual(first_key, self.requests[-1].headers["api-key"])
        self.assertEqual(self.requests[-1].headers["api-key"], self.vector_key.read_text())
        self.embed_key.write_text("fictitious-rotated-embed-key", encoding="utf-8")
        self.embedder(lambda request: self.embedding_reply()).embed((TEXT,))
        self.assertEqual(self.requests[-1].headers["Authorization"], f"Bearer {self.embed_key.read_text()}")
        for path, operation in ((self.vector_key, lambda: dense.HttpxVectorStore(self.configuration)),
                                (self.embed_key, lambda: dense.HttpxEmbedder(SERVED, WIDTH, self.configuration))):
            path.unlink()
            with self.assertRaises(dense.DenseFailure) as raised:
                operation()
            self.assertEqual(raised.exception.reason, "local")
            path.write_text("fictitious-restored-key", encoding="utf-8")

    def test_missing_collection_is_absent_for_info_and_retrieve_but_not_presence(self) -> None:
        store = self.store(lambda request: httpx.Response(404, text="FICTITIOUS_PRIVATE_DETAIL"))
        identifier = dense.point_id(chunk_for().chunk_id)
        self.assertIsNone(store.info(NAME))
        self.assertEqual(store.retrieve(NAME, (identifier,)), {})
        with self.assertRaises(dense.DenseFailure) as raised:
            store.present(NAME, (identifier,))
        self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "HttpStatus4xx"))

    def test_point_lookups_are_bounded_unordered_and_canonical(self) -> None:
        identifiers = [str(uuid.UUID(int=index + 1)) for index in range(dense.PRESENCE_BATCH + 1)]

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertEqual(body["with_payload"], False if body["with_vector"] else ["dupe_cluster", "boilerplate"])
            bound = dense.RETRIEVE_BATCH if body["with_vector"] else dense.PRESENCE_BATCH
            self.assertLessEqual(len(body["ids"]), bound)
            return response([{
                "id": identifier.upper(), "vector": [0.1, 0.2, 0.3],
                "payload": {"dupe_cluster": "fictitious-cluster", "boilerplate": True},
            } for identifier in reversed(body["ids"])])

        store = self.store(handler)
        self.assertEqual(store.present(NAME, identifiers), dict.fromkeys(identifiers, lexical.TextKeys("fictitious-cluster", True)))
        self.assertEqual(len(self.requests), math.ceil(len(identifiers) / dense.PRESENCE_BATCH))
        self.requests.clear()
        vectors = store.retrieve(NAME, identifiers)
        self.assertEqual(vectors, dict.fromkeys(identifiers, (0.1, 0.2, 0.3)))
        self.assertEqual(len(self.requests), math.ceil(len(identifiers) / dense.RETRIEVE_BATCH))
        self.requests.clear()
        self.assertEqual(store.present(NAME, ()), {})
        self.assertEqual(store.retrieve(NAME, ()), {})
        self.assertFalse(self.requests)

    def test_missing_points_are_omitted_and_dropped_home_discards_partial_results(self) -> None:
        identifiers = [str(uuid.UUID(int=index + 1)) for index in range(dense.RETRIEVE_BATCH + 1)]
        store = self.store(lambda request: response([]))
        self.assertEqual(store.present(NAME, identifiers), {})
        self.assertEqual(store.retrieve(NAME, identifiers), {})
        replies = iter((response([{"id": identifiers[0], "vector": [0.1, 0.2, 0.3]}]), httpx.Response(404)))
        self.assertEqual(self.store(lambda request: next(replies)).retrieve(NAME, identifiers), {})

    def test_presence_reads_complete_pairs_and_keeps_incomplete_pairs_present(self) -> None:
        identifiers = [str(uuid.UUID(int=index + 1)) for index in range(5)]
        payloads: tuple[dict[str, object], ...] = (
            {"dupe_cluster": "fictitious-cluster", "boilerplate": True},
            {"dupe_cluster": "fictitious-cluster", "boilerplate": False},
            {"dupe_cluster": "fictitious-cluster"},
            {"dupe_cluster": 17, "boilerplate": False},
            {"dupe_cluster": "fictitious-cluster", "boilerplate": 1},
        )
        rows = [{"id": identifier, "payload": payload} for identifier, payload in zip(identifiers, payloads, strict=True)]
        self.assertEqual(self.store(answer(rows)).present(NAME, identifiers), {
            identifiers[0]: lexical.TextKeys("fictitious-cluster", True),
            identifiers[1]: lexical.TextKeys("fictitious-cluster", False),
            **dict.fromkeys(identifiers[2:]),
        })
        self.assertEqual(json.loads(self.requests[-1].content)["with_payload"], ["dupe_cluster", "boilerplate"])

    def test_set_payload_merges_with_post_in_bounded_awaited_requests(self) -> None:
        identifiers = [str(uuid.UUID(int=index + 1)) for index in range(dense.PRESENCE_BATCH + 1)]
        payload: dict[str, str | bool] = {"dupe_cluster": "fictitious-cluster", "boilerplate": True}
        store = self.store(answer({"status": "completed"}))
        store.set_payload(NAME, identifiers, payload)
        self.assertEqual(len(self.requests), math.ceil(len(identifiers) / dense.PRESENCE_BATCH))
        selected: list[str] = []
        for request in self.requests:
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, f"/collections/{NAME}/points/payload")
            self.assertEqual(dict(request.url.params), {"wait": "true"})
            body = json.loads(request.content)
            self.assertEqual(body["payload"], payload)
            self.assertEqual(set(body), {"payload", "points"})
            self.assertLessEqual(len(body["points"]), dense.PRESENCE_BATCH)
            selected.extend(body["points"])
        self.assertEqual(selected, identifiers)
        self.requests.clear()
        store.set_payload(NAME, (), payload)
        self.assertFalse(self.requests)
        for result in (None, {}, {"status": "acknowledged"}, {"status": "failed"}):
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer(result)).set_payload(NAME, identifiers[:1], payload)
            self.assertEqual(raised.exception.reason, "store")

    def test_collection_names_and_whole_collection_exact_count(self) -> None:
        names = ("fictitious-scratch", "fictitious-corpus", "fictitious-scratch")
        replies = iter((
            response({"collections": [{"name": name} for name in names]}),
            response({"count": 17}),
            response({"count": 0}),
            response({}, status=404),
            response({"collections": []}),
        ))
        store = self.store(lambda request: next(replies))
        self.assertEqual(store.collection_names(), tuple(sorted(set(names))))
        self.assertEqual(store.point_count(names[0]), 17)
        self.assertEqual(store.point_count(names[1]), 0)
        self.assertIsNone(store.point_count(names[0]))
        self.assertEqual(store.collection_names(), ())
        self.assertEqual([
            (request.method, request.url.path, dict(request.url.params),
             json.loads(request.content) if request.content else None)
            for request in self.requests
        ], [
            ("GET", "/collections", {}, None),
            *(("POST", f"/collections/{name}/points/count", {}, {"exact": True}) for name in names),
            ("GET", "/collections", {}, None),
        ])

    def test_collection_listing_refuses_malformed_replies_and_names(self) -> None:
        results: tuple[object, ...] = (
            None, [], {}, {"collections": {}}, {"collections": [None]},
            {"collections": [{}]}, {"collections": [{"name": 1}]},
            *({"collections": [{"name": name}]} for name in ("", ".", "..", "fictitious/path", "fictitious name")),
        )
        for result in results:
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer(result)).collection_names()
            self.assertEqual(raised.exception.reason, "store")

    def test_whole_collection_count_refuses_invalid_counts_and_unsafe_names(self) -> None:
        results: tuple[object, ...] = (
            None, [], {}, {"count": None}, {"count": -1}, {"count": True}, {"count": 1.5}, {"count": "7"},
        )
        for result in results:
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer(result)).point_count("fictitious-corpus")
            self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "InvalidCount"))
        self.requests.clear()
        for name in ("", ".", "..", "fictitious/path", "fictitious name"):
            with self.subTest(name=name), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer({})).point_count(name)
            self.assertEqual(raised.exception.reason, "store")
        self.assertFalse(self.requests)

    def test_collection_reads_refuse_http_and_envelope_failures(self) -> None:
        for respond in (
            answer({"status": "error", "result": {}}, envelope=False),
            answer({}, status=500),
            lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY"),
        ):
            store = self.store(respond)
            for read in (store.collection_names, partial(store.point_count, "fictitious-corpus")):
                with self.subTest(read=read), self.assertRaises(dense.DenseFailure) as raised:
                    read()
                self.assertEqual(raised.exception.reason, "store")
                self.assertNotIn("FICTITIOUS_INVALID_REPLY", str(raised.exception))

    def test_keyless_scroll_follows_offset_and_requests_only_the_text_hash(self) -> None:
        first, second = (str(uuid.UUID(int=i)) for i in (1, 2))
        pages = iter((response({"points": [{"id": first, "payload": {"dupe_cluster": "a" * 64}}], "next_page_offset": second}),
                      response({"points": [{"id": second, "payload": {"dupe_cluster": "b" * 64}}], "next_page_offset": None})))
        store = self.store(lambda request: next(pages))
        self.assertEqual(list(store.keyless_ids(NAME, "fictional-doc").items()), [(first, "a" * 64), (second, "b" * 64)])
        body = {
            "filter": {"must": [{"key": "doc_id", "match": {"value": "fictional-doc"}}, {"is_empty": {"key": "kb_id"}}]},
            "limit": dense.PRESENCE_BATCH, "with_payload": ["dupe_cluster"], "with_vector": False,
        }
        self.assertEqual([json.loads(request.content) for request in self.requests], [body, {**body, "offset": second}])
        for request in self.requests:
            self.assertEqual((request.method, request.url.path), ("POST", f"/collections/{NAME}/points/scroll"))

    def test_keyless_scroll_keeps_the_id_without_a_valid_hash(self) -> None:
        identifier = str(uuid.UUID(int=1))
        for value in (None, False, ["invalid"], "a" * 63, "A" * 64, "g" * 64, "f" * 65):
            with self.subTest(value=value):
                point = {"id": identifier, "payload": {"dupe_cluster": value}}
                store = self.store(answer({"points": [point], "next_page_offset": None}))
                self.assertEqual(store.keyless_ids(NAME, "fictional-doc"), {identifier: None})

    def test_delete_ids_waits_for_each_batch(self) -> None:
        ids = [str(uuid.UUID(int=i)) for i in range(dense.PRESENCE_BATCH + 1)]
        store = self.store(answer({"status": "completed"}))
        store.delete_ids(NAME, ())
        store.delete_ids(NAME, ids)
        self.assertEqual([json.loads(request.content) for request in self.requests],
                         [{"points": ids[:-1]}, {"points": ids[-1:]}])
        for request in self.requests:
            self.assertEqual((request.method, request.url.path), ("POST", f"/collections/{NAME}/points/delete"))
            self.assertEqual(dict(request.url.params), {"wait": "true"})
        with self.assertRaises(dense.DenseFailure):
            self.store(answer({"status": "acknowledged"})).delete_ids(NAME, ids)

    def test_keyless_scroll_refuses_an_incomplete_or_stalled_page(self) -> None:
        identifier = str(uuid.UUID(int=1))
        for offset in (None, identifier):
            page: dict[str, Any] = {"points": [{"id": identifier}]}
            if offset:
                page["next_page_offset"] = offset
            with self.assertRaises(dense.DenseFailure):
                self.store(answer(page)).keyless_ids(NAME, "fictional-doc")

    def test_filtered_count_and_delete_match_every_payload_term(self) -> None:
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "session:fictitious-chat", "doc_id": "a" * 64}
        replies = iter((response({"count": 7}), response({"status": "completed"}), response({"count": 0})))
        store = self.store(lambda request: next(replies))
        self.assertEqual(store.count(name, terms), 7)
        store.delete_matching(name, terms)
        self.assertEqual(store.count(name, terms), 0)
        expected_filter = {"must": [{"key": key, "match": {"value": value}} for key, value in terms.items()]}
        self.assertEqual([(request.method, request.url.path, dict(request.url.params), json.loads(request.content))
                          for request in self.requests], [
            ("POST", f"/collections/{name}/points/count", {}, {"filter": expected_filter, "exact": True}),
            ("POST", f"/collections/{name}/points/delete", {"wait": "true"}, {"filter": expected_filter}),
            ("POST", f"/collections/{name}/points/count", {}, {"filter": expected_filter, "exact": True}),
        ])

    def test_only_absent_tolerant_count_and_delete_accept_a_missing_store(self) -> None:
        """Unbind can revisit a generation already collected by gc."""
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "fictitious-tenant", "doc_id": "a" * 64}
        ids = [str(uuid.UUID(int=1))]
        for status in (404, 403, 500):
            with self.subTest(status=status):
                store = self.store(answer(None, status=status))
                with self.assertRaises(dense.DenseFailure):
                    store.count(name, terms)
                with self.assertRaises(dense.DenseFailure):
                    store.delete_matching(name, terms)
                with self.assertRaises(dense.DenseFailure):
                    store.keyless_ids(name, terms["doc_id"])
                with self.assertRaises(dense.DenseFailure):
                    store.delete_ids(name, ids)
                if status == 404:
                    self.assertEqual(store.keyless_ids(name, terms["doc_id"], absent=True), {})
                    store.delete_ids(name, ids, absent=True)
                    self.assertEqual(store.count(name, terms, absent=True), 0)
                    store.delete_matching(name, terms, absent=True)
                else:
                    with self.assertRaises(dense.DenseFailure):
                        store.keyless_ids(name, terms["doc_id"], absent=True)
                    with self.assertRaises(dense.DenseFailure):
                        store.delete_ids(name, ids, absent=True)
                    with self.assertRaises(dense.DenseFailure):
                        store.count(name, terms, absent=True)
                    with self.assertRaises(dense.DenseFailure):
                        store.delete_matching(name, terms, absent=True)

    def test_filtered_count_and_delete_refuse_invalid_replies(self) -> None:
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "fictitious-tenant"}
        count_results: tuple[object, ...] = (None, [], {}, {"count": None}, {"count": -1}, {"count": True}, {"count": 1.5}, {"count": "7"})
        for result in count_results:
            with self.subTest(count=result), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer(result)).count(name, terms)
            self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "InvalidCount"))
        for result in (True, None, {}, {"status": "acknowledged"}, {"status": "failed"}):
            with self.subTest(delete=result), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer(result)).delete_matching(name, terms)
            self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "IncompleteOperation"))
        for method in ("count", "delete_matching"):
            for respond in (
                answer({"status": "error", "result": {}}, envelope=False),
                answer({}, status=500),
                lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY"),
            ):
                with self.subTest(method=method), self.assertRaises(dense.DenseFailure) as raised:
                    getattr(self.store(respond), method)(name, terms)
                self.assertEqual(raised.exception.reason, "store")
                self.assertNotIn("FICTITIOUS_INVALID_REPLY", str(raised.exception))

    def test_invalid_points_and_vectors_refuse(self) -> None:
        identifier = dense.point_id(chunk_for().chunk_id)
        results: tuple[object, ...] = (
            None, {}, [None], [{"id": 17}], [{"id": "invalid"}],
            [{"id": str(uuid.UUID(int=29))}], [{"id": identifier, "payload": {}}] * 2,
            [{"id": identifier, "payload": None}], [{"id": identifier, "payload": []}],
        )
        for result in results:
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure):
                self.store(answer(result)).present(NAME, (identifier,))
        vectors: tuple[object, ...] = (None, [], {}, [True], ["private"], [float("inf")], [float("nan")])
        for vector in vectors:
            with self.subTest(vector=vector), self.assertRaises(dense.DenseFailure):
                self.store(answer([{"id": identifier, "vector": vector}])).retrieve(NAME, (identifier,))

    def test_store_retries_only_pressure_and_exposes_status_classes(self) -> None:
        statuses = iter((429, 503, 200))
        self.store(lambda request: response(True, next(statuses))).create(NAME, WIDTH)
        self.assertEqual(self.waits, list(dense.RETRY_WAITS[:2]))
        for status in (429, 503, 301, 400, 401, 500):
            self.requests.clear()
            with self.subTest(status=status), self.assertRaises(dense.DenseFailure) as raised:
                self.store(answer("FICTITIOUS_PRIVATE_DETAIL", status, envelope=False)).create(NAME, WIDTH)
            self.assertEqual(raised.exception.error, f"HttpStatus{status // 100}xx")
            self.assertEqual(len(self.requests), len(dense.RETRY_WAITS) + 1 if status in (429, 503) else 1)
            self.assertNotIn("FICTITIOUS_PRIVATE_DETAIL", str(raised.exception))
        self.requests.clear()

        def disconnected(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("FICTITIOUS_PRIVATE_DETAIL", request=request)

        with self.assertRaises(dense.DenseFailure) as raised:
            self.store(disconnected).create(NAME, WIDTH)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "ConnectError"))
        self.assertEqual(len(self.requests), 1)

    def test_store_operation_shapes_refuse_false_unawaited_or_invalid_replies(self) -> None:
        for result in (False, 1, None, {"status": "completed"}):
            store = self.store(answer(result))
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure):
                store.create(NAME, WIDTH)
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure):
                store.set_indexing(NAME, 17)
        for result in (True, None, {}, {"status": "acknowledged"}, {"status": "failed"}):
            store = self.store(answer(result))
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure):
                store.ensure_indexes(NAME)
            with self.subTest(result=result), self.assertRaises(dense.DenseFailure):
                store.upsert(NAME, ())
        values: tuple[object, ...] = ([], {"status": "error", "result": True}, {"status": "ok"})
        for value in values:
            with self.subTest(value=value), self.assertRaises(dense.DenseFailure):
                self.store(answer(value, envelope=False)).create(NAME, WIDTH)
        with self.assertRaises(dense.DenseFailure):
            self.store(lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY")).create(NAME, WIDTH)

    def test_info_checks_counts_config_schema_and_optimizer_shapes(self) -> None:
        for key, value in (
            ("status", "unknown"), ("optimizer_status", None),
            ("points_count", True), ("points_count", -1), ("indexed_vectors_count", "9"),
            ("config", []), ("config", {}), ("payload_schema", []),
        ):
            result = {**info_for(), key: value}
            with self.subTest(key=key, value=value), self.assertRaises(dense.DenseFailure):
                self.store(answer(result)).info(NAME)
        for key in info_for():
            result = {k: v for k, v in info_for().items() if k != key}
            with self.subTest(missing=key), self.assertRaises(dense.DenseFailure):
                self.store(answer(result)).info(NAME)

    def test_valid_default_config_is_reported_for_the_build_to_compare(self) -> None:
        result = info_for()
        result["config"]["params"]["vectors"]["datatype"] = None
        result["config"]["params"]["vectors"]["on_disk"] = None
        result["config"]["quantization_config"] = None
        info = self.store(answer(result)).info(NAME)
        self.assertEqual(info, result)
        assert info is not None
        self.assertFalse(dense.config_matches(info["config"], WIDTH))

    def test_wait_green_ignores_a_transient_green_and_requires_consecutive_polls(self) -> None:
        states = iter(("green", "yellow", "green", "green"))
        store = self.store(lambda request: response(info_for(next(states))))
        progress: list[int] = []
        self.assertEqual(store.wait_green(NAME, progress.append)["status"], "green")
        self.assertEqual(self.waits, [dense.POLL_SECONDS] * 3)
        self.assertFalse(progress)

    def test_wait_green_triggers_grey_once_a_minute_and_reports_indexed_progress(self) -> None:
        triggers: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "PATCH":
                triggers.append(self.clock)
                self.assertEqual(json.loads(request.content), {"optimizers_config": {}})
                return response(True)
            return response(info_for("grey" if self.clock < dense.LOG_SECONDS * 2 else "green", int(self.clock)))

        progress: list[int] = []
        result = self.store(handler).wait_green(NAME, progress.append)
        self.assertEqual(triggers, [0.0, dense.GREY_TRIGGER_SECONDS])
        self.assertEqual(progress, [int(dense.LOG_SECONDS), int(dense.LOG_SECONDS * 2)])
        self.assertEqual(result["status"], "green")
        for info in (None, info_for("red"), {**info_for(), "optimizer_status": {"error": "FICTITIOUS_PRIVATE_DETAIL"}}):
            with self.subTest(info=info), self.assertRaises(dense.DenseFailure):
                self.store(answer(info, 404 if info is None else 200)).wait_green(NAME, progress.append)

    def embedding_reply(self) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}], "usage": {"prompt_tokens": 17}})

    def test_embed_body_auth_timeout_order_width_and_tokens(self) -> None:
        vectors = ((0.1, 0.2, 0.3), (0.4, 0.5, 0.6))

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"index": index, "embedding": vector} for index, vector in enumerate(vectors)], "usage": {"prompt_tokens": 31}})

        embedder = self.embedder(handler)
        texts = (TEXT, "FICTITIOUS_SECOND_TEXT")
        self.assertEqual(embedder.embed(texts), dense.EmbedReply(vectors, 31))
        request = self.requests[-1]
        self.assertEqual(request.url.path, "/v1/embeddings")
        self.assertEqual(request.url.host, "embed.example.test")
        self.assertEqual(json.loads(request.content), {"model": SERVED, "input": list(texts)})
        self.assertEqual(request.headers["Authorization"], f"Bearer {self.embed_key.read_text()}")
        self.assertNotIn("api-key", request.headers)
        self.assertEqual(request.extensions["timeout"], dense.EMBED_TIMEOUT.as_dict())
        self.assertEqual(embedder.embed(()), dense.EmbedReply((), 0))
        self.assertEqual(len(self.requests), 1)

    def test_empty_retry_waits_send_once(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("fictional", request=request)

        for handler in (broken, answer(None, 429), answer(None, 503)):
            self.requests.clear()
            with self.assertRaises(dense.DenseFailure) as raised:
                self.embedder(handler, retry_waits=()).embed((TEXT,))
            self.assertEqual(raised.exception.reason, "embed")
            self.assertEqual(len(self.requests), 1)
            self.assertFalse(self.waits)

    def test_cutoff_caps_each_attempt_and_refuses_waits_and_expired_calls(self) -> None:
        for reason, bounds, waits in (
            ("store", dense.HTTP_TIMEOUT, dense.RETRY_WAITS),
            ("embed", dense.EMBED_TIMEOUT, dense.EMBED_RETRY_WAITS),
        ):
            self.requests.clear()
            self.waits.clear()
            self.clock = 0.0
            cutoff = waits[0] + waits[1] / 2
            call: Callable[[], object]
            if reason == "store":
                call = partial(self.store(answer(None, 503), cutoff=cutoff).count, NAME, {})
            else:
                call = partial(self.embedder(answer(None, 503), cutoff=cutoff).embed, (TEXT,))
            with self.assertRaises(dense.DenseFailure) as raised:
                call()
            self.assertEqual(raised.exception.reason, reason)
            self.assertEqual(self.waits, list(waits[:1]))
            self.assertEqual(len(self.requests), 2)
            for request, elapsed in zip(self.requests, (0.0, waits[0]), strict=True):
                expected = {key: min(value, cutoff - elapsed) for key, value in bounds.as_dict().items() if value is not None}
                self.assertEqual(request.extensions["timeout"], expected)
            sent = len(self.requests)
            self.clock = cutoff
            with self.assertRaises(dense.DenseFailure) as raised:
                call()
            self.assertEqual(raised.exception.reason, reason)
            self.assertEqual(len(self.requests), sent)

    def test_embed_retries_transport_and_pressure_but_never_other_statuses(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("FICTITIOUS_PRIVATE_DETAIL", request=request)
            if attempts == 2:
                return httpx.Response(503)
            return self.embedding_reply()

        self.embedder(handler).embed((TEXT,))
        self.assertEqual(self.waits, list(dense.EMBED_RETRY_WAITS[:2]))
        for status in (429, 503, 301, 400, 401, 500):
            self.requests.clear()
            with self.subTest(status=status), self.assertRaises(dense.DenseFailure) as raised:
                self.embedder(answer("FICTITIOUS_PRIVATE_DETAIL", status, envelope=False)).embed((TEXT,))
            self.assertEqual((raised.exception.reason, raised.exception.error), ("embed", f"HttpStatus{status // 100}xx"))
            self.assertEqual(len(self.requests), len(dense.EMBED_RETRY_WAITS) + 1 if status in (429, 503) else 1)
        self.requests.clear()

        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("FICTITIOUS_PRIVATE_DETAIL", request=request)

        with self.assertRaises(dense.DenseFailure) as raised:
            self.embedder(broken).embed((TEXT,))
        self.assertEqual(raised.exception.error, "ConnectError")
        self.assertEqual(len(self.requests), len(dense.EMBED_RETRY_WAITS) + 1)

    def test_embed_reply_refuses_bad_order_counts_dimensions_tokens_and_nonfinite_values(self) -> None:
        valid = {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}], "usage": {"prompt_tokens": 17}}
        variants = (
            [], {}, {"data": [], "usage": valid["usage"]}, {"data": valid["data"]},
            {**valid, "usage": {"prompt_tokens": True}}, {**valid, "usage": {"prompt_tokens": -1}},
            {**valid, "data": [{"index": True, "embedding": [0.1, 0.2, 0.3]}]},
            {**valid, "data": [{"index": 1, "embedding": [0.1, 0.2, 0.3]}]},
            {**valid, "data": [None]}, {**valid, "data": [{"index": 0}]},
            *({**valid, "data": [{"index": 0, "embedding": vector}]} for vector in (
                [], [0.1], [0.1] * (WIDTH + 1), [True, 0.2, 0.3], ["private", 0.2, 0.3],
                [float("nan"), 0.2, 0.3], [float("inf"), 0.2, 0.3],
            )),
        )
        for value in variants:
            with self.subTest(value=value), self.assertRaises(dense.DenseFailure) as raised:
                self.embedder(answer(value, envelope=False)).embed((TEXT,))
            self.assertEqual(raised.exception.reason, "embed")
        with self.assertRaises(dense.DenseFailure):
            self.embedder(lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY")).embed((TEXT,))
        swapped = {"data": [{"index": 1, "embedding": [0.1, 0.2, 0.3]}, {"index": 0, "embedding": [0.4, 0.5, 0.6]}], "usage": {"prompt_tokens": 31}}
        with self.assertRaises(dense.DenseFailure) as raised:
            self.embedder(answer(swapped, envelope=False)).embed((TEXT, "FICTITIOUS_SECOND_TEXT"))
        self.assertEqual(raised.exception.error, "InvalidOrder")

    def test_embed_coordinates_refuse_before_opening_a_client(self) -> None:
        for served, width in (("invalid model", WIDTH), ("", WIDTH), ("x" * 65, WIDTH),
                              (SERVED, 0), (SERVED, True), (SERVED, dense.DIMENSIONS_MAX + 1)):
            with self.subTest(served=served, width=width), self.assertRaises(dense.DenseFailure) as raised:
                dense.HttpxEmbedder(served, width, self.configuration)
            self.assertEqual(raised.exception.reason, "invalid")

    def test_http_and_failure_details_never_reach_the_worker_handler(self) -> None:
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        output = io.StringIO()
        try:
            logs.install_handler(output)
            root.setLevel(logging.INFO)
            with self.assertRaises(dense.DenseFailure) as raised:
                self.embedder(lambda request: httpx.Response(400, text="FICTITIOUS_PRIVATE_DETAIL")).embed((TEXT,))
            logging.getLogger("gideon.worker.dense").error("dense failure %s", raised.exception)
            for sentinel in (TEXT, "FICTITIOUS_PRIVATE_DETAIL", self.embed_key.read_text(), self.vector_key.read_text()):
                self.assertNotIn(sentinel, output.getvalue())
            self.assertIn("dense failure embed", output.getvalue())
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)


def dense_inputs() -> dict[str, object]:
    return {**inputs_for(), "served_model": SERVED, "dimensions": WIDTH}


def bare_ledger_key(content_hash: str) -> tuple[str, str, str]:
    return cast(str, dense_inputs()["embedding_space"]), content_hash, header.BARE_HEADER_HASH


class FakeVectorStore:
    """Retain acknowledged points across client instances and attempted builds."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.collections: dict[str, dict[str, dense.Point]] = {}
        self.config = info_for()["config"]
        self.lock = threading.Lock()
        self.closed = False
        self.info_failure: Exception | None = None
        self.upsert_failure: Exception | None = None
        self.indexed_callback: Callable[[Callable[[int], None]], None] | None = None
        self.retrievals: list[tuple[str, tuple[str, ...]]] = []
        self.thresholds: list[int] = []
        self.payload_updates: list[tuple[str, tuple[str, ...], dict[str, str | bool]]] = []

    def info(self, name: str) -> dict[str, Any] | None:
        self.events.append("info")
        if self.info_failure is not None:
            raise self.info_failure
        if name not in self.collections:
            return None
        return {**info_for(), "config": self.config, "points_count": len(self.collections[name]),
                "indexed_vectors_count": len(self.collections[name])}

    def create(self, name: str, size: int) -> None:
        self.events.append("create")
        self.collections[name] = {}
        self.config["params"]["vectors"]["size"] = size

    def ensure_indexes(self, name: str) -> None:
        self.events.append("indexes")

    def set_indexing(self, name: str, threshold: int) -> None:
        self.events.append("pause" if threshold == dense.FILL_INDEXING_THRESHOLD else "restore")
        self.thresholds.append(threshold)

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]:
        self.events.append("present")
        result: dict[str, lexical.TextKeys | None] = {}
        for identifier in ids:
            if identifier in self.collections[name]:
                payload = self.collections[name][identifier].payload
                cluster, boilerplate = payload.get("dupe_cluster"), payload.get("boilerplate")
                result[identifier] = lexical.TextKeys(cluster, boilerplate) if isinstance(cluster, str) and isinstance(boilerplate, bool) else None
        return result

    def set_payload(self, name: str, ids: Sequence[str], payload: Mapping[str, str | bool]) -> None:
        self.events.append("set-payload")
        self.payload_updates.append((name, tuple(ids), dict(payload)))
        for identifier in ids:
            point = self.collections[name][identifier]
            self.collections[name][identifier] = replace(point, payload={**point.payload, **payload})

    def retrieve(self, name: str, ids: Sequence[str]) -> dict[str, tuple[float, ...]]:
        self.retrievals.append((name, tuple(ids)))
        return {identifier: self.collections[name][identifier].vector for identifier in ids
                if identifier in self.collections.get(name, {})}

    def upsert(self, name: str, points: Sequence[dense.Point]) -> None:
        if self.upsert_failure is not None:
            raise self.upsert_failure
        with self.lock:
            self.collections[name].update((point.id, point) for point in points)
            self.events.append("upsert-ack")

    def wait_green(self, name: str, progress: Callable[[int], None]) -> dict[str, Any]:
        self.events.append("wait-green")
        if self.indexed_callback is not None:
            self.indexed_callback(progress)
        info = self.info(name)
        assert info is not None
        return info

    def close(self) -> None:
        self.closed = True
        self.events.append("store-close")


class FakeDenseRecord:
    """Assert record access stays on the build thread and commits follow point acks."""

    def __init__(self, digest: str, store: FakeVectorStore, events: list[str]) -> None:
        values = inputs_for()
        self.generation: lexical.Generation | None = lexical.Generation(
            NAME, "caselaw", cast(str, values["inputs_hash"]), chunk_for().pipeline,
            cast(str, values["embedding_space"]), "building",
        )
        self.store, self.events = store, events
        self.document_rows = [lexical.Document("a" * 64, digest, "fictions", 1), lexical.Document("d" * 64, digest, "fictions", 2)]
        self.chunk_rows = {"a" * 64: (chunk_for(),), "d" * 64: ()}
        self.ledger: dict[tuple[str, str, str], dense.LedgerRow] = {}
        self.manifest: dict[tuple[str, str], lexical.Document] = {}
        self.counts = dense.DenseCounts()
        self.commits: list[tuple[dense.DenseCounts, tuple[dense.LedgerRow, ...], tuple[dense.LedgerRow, ...]]] = []
        self.scopes: list[int | None] = []
        self.limits: list[int | None] = []
        self.owner: int | None = None
        self.failure: str | None = None
        self.read_failure: Exception | None = None
        self.progress_failure: BaseException | None = None
        self.closed = False
        self.lexical_built_at: datetime | None = NOW
        self.dense_built_at: datetime | None = None
        self.built_at: datetime | None = None
        self.finished: tuple[dense.DenseCounts, datetime, bool] | None = None
        self.opinion_reads: list[str] = []
        self.opinions: dict[str, caselaw.NewOpinion] = {}
        self.text_keys: dict[str, lexical.TextKeys] = {}
        self.key_reads: list[tuple[str, tuple[str, ...]]] = []
        self.chunk_reads: list[str] = []
        self.chunk_count_reads: list[tuple[str, ...]] = []
        self.manifest_commits: list[tuple[lexical.Document, ...]] = []
        self.open_streams = 0
        self.closed_streams = 0
        self.start_counts: list[dense.DenseCounts] = []

    def _main(self) -> None:
        assert threading.get_ident() == self.owner, "record touched by a writer thread"

    def read(self, name: str) -> lexical.Generation | None:
        self.owner = threading.get_ident()
        if self.read_failure is not None:
            raise self.read_failure
        return self.generation

    def resume(self, name: str) -> None:
        self._main()
        self.events.append("resume")
        assert self.generation is not None
        self.generation = replace(self.generation, state="building")
        self.failure = None

    def scope_total(self, collection: str, source: str, snapshot: object, courts: Sequence[str], pipeline: str, limit: int | None = None) -> int:
        self._main()
        self.scopes.append(limit)
        return sum(len(self.chunk_rows[document.doc_id]) for document in self.document_rows[:limit])

    def documents(self, collection: str, source: str, snapshot: object, courts: Sequence[str], limit: int | None = None) -> Iterator[lexical.Document]:
        self._main()
        self.limits.append(limit)
        self.open_streams += 1
        try:
            yield from self.document_rows[:limit]
        finally:
            self.open_streams -= 1
            self.closed_streams += 1

    def chunk_counts(self, doc_ids: Sequence[str], pipeline: str) -> Mapping[str, int]:
        self._main()
        self.chunk_count_reads.append(tuple(doc_ids))
        return {doc_id: len(self.chunk_rows[doc_id]) for doc_id in doc_ids if self.chunk_rows[doc_id]}

    def chunks(self, doc_id: str, pipeline: str) -> tuple[chunker.NewChunk, ...]:
        self._main()
        self.chunk_reads.append(doc_id)
        return self.chunk_rows[doc_id]

    def opinion(self, doc_id: str) -> caselaw.NewOpinion:
        self._main()
        self.events.append("opinion")
        self.opinion_reads.append(doc_id)
        return self.opinions.get(doc_id) or replace(opinion_for(), doc_id=doc_id)

    def keys_for(self, name: str, hashes: Sequence[str]) -> dict[str, lexical.TextKeys]:
        self._main()
        self.key_reads.append((name, tuple(hashes)))
        return {content_hash: self.text_keys.get(content_hash, lexical.TextKeys(content_hash, False)) for content_hash in hashes}

    def ledger_rows(self, space: str, collection: str, pairs: Sequence[dense.EmbeddingKey]) -> tuple[dense.LedgerRow, ...]:
        self._main()
        self.events.append("ledger")
        return tuple(row for pair in pairs if (row := self.ledger.get((space, *pair))) is not None
                     and row.gen_id.partition("__")[0] == collection)

    def start(self, name: str, counts: dense.DenseCounts) -> None:
        self._main()
        assert self.open_streams == 0, "The counting stream must close before filling starts."
        self.start_counts.append(counts)
        self.events.append("start")
        self.counts = counts

    def progress(self, name: str, counts: dense.DenseCounts, inserts: Sequence[dense.LedgerRow] = (), rehomes: Sequence[dense.LedgerRow] = (), documents: Sequence[lexical.Document] = ()) -> dense.DenseCounts:
        self._main()
        if self.progress_failure is not None:
            raise self.progress_failure
        for row in (*inserts, *rehomes):
            assert row.point_id in self.store.collections[row.gen_id], "ledger committed before an acknowledged point"
        assert self.generation is not None
        space = self.generation.embedding_space
        for row in inserts:
            self.ledger.setdefault((space, row.content_hash, row.header_hash), row)
        for row in rehomes:
            ledger_key = (space, row.content_hash, row.header_hash)
            assert ledger_key in self.ledger
            self.ledger[ledger_key] = row
        inserted = 0
        for document in documents:
            assert self.chunk_rows[document.doc_id], "A document without lexical chunks has no manifest row."
            assert all(dense.point_id(chunk.chunk_id) in self.store.collections[name]
                       for chunk in self.chunk_rows[document.doc_id]), "A manifest row preceded a point acknowledgement."
            key = (name, sample.source_id(document.source, document.opinion_id))
            if key not in self.manifest:
                self.manifest[key] = document
                inserted += 1
        counts = replace(counts, dense_manifest=counts.dense_manifest + inserted)
        self.counts = counts
        self.commits.append((counts, tuple(inserts), tuple(rehomes)))
        self.manifest_commits.append(tuple(documents))
        self.events.append("commit")
        return counts

    def finish(self, name: str, counts: dense.DenseCounts, at: datetime, limited: bool) -> None:
        self._main()
        self.events.append("finish")
        self.counts, self.finished = counts, (counts, at, limited)
        assert self.generation is not None
        if not limited:
            self.dense_built_at = at
            if self.lexical_built_at is not None:
                self.built_at = self.built_at or at
                if self.generation.state == "building":
                    self.generation = replace(self.generation, state="built")

    def fail(self, name: str, reason: str) -> None:
        self.failure = reason
        self.events.append("fail")
        if self.generation is not None and self.generation.state in {"building", "built", "failed"}:
            self.generation = replace(self.generation, state="failed")

    def close(self) -> None:
        self.closed = True
        self.events.append("record-close")


class FakeEmbedder:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls: list[tuple[str, ...]] = []
        self.failure: Exception | None = None
        self.before_reply: Callable[[], None] | None = None
        self.closed = False

    def embed(self, texts: Sequence[str]) -> dense.EmbedReply:
        self.calls.append(tuple(texts))
        self.events.append("embed")
        if self.before_reply is not None:
            self.before_reply()
        if self.failure is not None:
            raise self.failure
        return dense.EmbedReply(tuple((0.1, 0.2, 0.3) for _text in texts), len(texts) * 7)

    def close(self) -> None:
        self.closed = True
        self.events.append("embed-close")


class FakePace:
    def __init__(self) -> None:
        self.threads: list[int] = []

    def wait_before(self) -> None:
        self.threads.append(threading.get_ident())


class Build(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store_root, self.work_root = self.root / "cas", self.root / "work"
        self.store_root.mkdir()
        self.work_root.mkdir()
        self.digest = self.save_text(TEXT)
        self.events: list[str] = []
        self.store = FakeVectorStore(self.events)
        self.record = FakeDenseRecord(self.digest, self.store, self.events)
        self.embedder = FakeEmbedder(self.events)
        self.pace = FakePace()
        self.seconds = 0.0

    def save_text(self, text: str) -> str:
        digest = hashlib.sha256(text.encode()).hexdigest()
        path = cas.object_path(digest, self.store_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return digest

    def run_build(self, values: dict[str, object] | None = None) -> dense.DenseCounts:
        return dense.build(values or dense_inputs(), 77, self.record, self.store, self.embedder, self.pace,
                           self.store_root, work_root=self.work_root, clock=lambda: NOW, monotonic=lambda: self.seconds)

    def header_inputs(self) -> dict[str, object]:
        values = dense_inputs()
        space = header.embedding_space(cast(str, values["embedding_space"]), "h1")
        name = f"{NAME.rsplit('__', 1)[0]}__{space}"
        return {**values, "name": name, "embedding_space": space, "header": "h1"}

    def select_header_generation(self) -> dict[str, object]:
        values = self.header_inputs()
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=cast(str, values["name"]),
                                         embedding_space=cast(str, values["embedding_space"]))
        return values

    def test_bare_build_ignores_header_homes_in_both_spaces(self) -> None:
        chunk = chunk_for()
        bare_space = cast(str, dense_inputs()["embedding_space"])
        header_space = cast(str, self.header_inputs()["embedding_space"])
        digest = header.header_hash("Fictitious header")
        identifier = dense.point_id("f" * 64)
        planted = {}
        for space in (bare_space, header_space):
            home = f"caselaw__corpus-2098-01-01__{space}"
            self.store.collections[home] = {identifier: dense.Point(identifier, (0.7, 0.8, 0.9), {})}
            planted[(space, chunk.content_hash, digest)] = dense.LedgerRow(chunk.content_hash, digest, home, identifier)
        self.record.ledger.update(planted)

        counts = self.run_build()

        self.assertEqual((counts.dense_embedded, counts.dense_copied), (1, 0))
        self.assertEqual(self.store.retrievals, [])
        self.assertEqual(self.embedder.calls, [(TEXT[chunk.char_start:chunk.char_end],)])
        bare_row = dense.LedgerRow(chunk.content_hash, header.BARE_HEADER_HASH, NAME, dense.point_id(chunk.chunk_id))
        self.assertEqual(self.record.ledger, {**planted, (bare_space, chunk.content_hash, header.BARE_HEADER_HASH): bare_row})
        self.assertEqual(self.record.commits[0][1:], ((bare_row,), ()))

    def test_corpus_build_does_not_read_or_rehome_a_matters_home(self) -> None:
        chunk = chunk_for()
        space, content_hash, header_hash = bare_ledger_key(chunk.content_hash)
        home = f"{matterslayout.COLLECTION_NAME}__m{matterslayout.LAYOUT_NUMBER}__{space}"
        identifier = dense.point_id("f" * 64)
        row = dense.LedgerRow(content_hash, header_hash, home, identifier)
        self.store.collections[home] = {identifier: dense.Point(identifier, (0.7, 0.8, 0.9), {})}
        self.record.ledger[space, content_hash, header_hash] = row
        with patch.object(self.record, "ledger_rows", wraps=self.record.ledger_rows) as ledger_read:
            counts = self.run_build()
        ledger_read.assert_called_once_with(space, dense_inputs()["collection"], ((content_hash, header_hash),))
        self.assertEqual((counts.dense_copied, counts.dense_embedded), (0, 1))
        self.assertFalse(self.store.retrievals)
        self.assertEqual(self.embedder.calls, [(TEXT[chunk.char_start:chunk.char_end],)])
        self.assertEqual(self.record.ledger, {(space, content_hash, header_hash): row})
        self.assertEqual(self.record.commits[0][2], ())

    def test_header_build_leaves_the_bare_home_and_point_unchanged(self) -> None:
        chunk = chunk_for()
        identifier = dense.point_id(chunk.chunk_id)
        bare_space = cast(str, dense_inputs()["embedding_space"])
        self.run_build()
        bare_point = self.store.collections[NAME][identifier]
        bare_key = (bare_space, chunk.content_hash, header.BARE_HEADER_HASH)
        bare_row = self.record.ledger[bare_key]
        values = self.select_header_generation()
        self.embedder.calls.clear()

        counts = self.run_build(values)

        self.assertEqual((counts.dense_embedded, counts.dense_copied), (1, 0))
        self.assertEqual(self.store.retrievals, [])
        self.assertEqual(self.record.ledger[bare_key], bare_row)
        self.assertEqual(self.store.collections[NAME][identifier], bare_point)
        self.assertEqual(self.store.collections[cast(str, values["name"])][identifier].payload, bare_point.payload)
        self.assertEqual(len(self.record.ledger), 2)

    def test_bare_build_preserves_read_request_and_commit_order(self) -> None:
        chunk = chunk_for()
        with (
            patch.object(self.record, "ledger_rows", wraps=self.record.ledger_rows) as ledger_read,
            patch.object(lexical, "canonical_text", wraps=lexical.canonical_text) as canonical_read,
        ):
            counts = self.run_build()
        self.assertEqual(self.record.scopes, [None, None])
        self.assertEqual(self.record.limits, [None])
        self.assertEqual(self.record.chunk_reads, [document.doc_id for document in self.record.document_rows])
        self.assertEqual(self.record.key_reads, [(NAME, (chunk.content_hash,))])
        ledger_read.assert_called_once_with(dense_inputs()["embedding_space"], dense_inputs()["collection"],
                                          ((chunk.content_hash, header.BARE_HEADER_HASH),))
        self.assertEqual(self.record.opinion_reads, [chunk.doc_id])
        canonical_read.assert_called_once()
        self.assertEqual(self.embedder.calls, [(TEXT[chunk.char_start:chunk.char_end],)])
        self.assertEqual(self.events, [
            "info", "create", "indexes", "pause", "start", "present", "ledger", "opinion",
            "embed", "upsert-ack", "commit", "restore", "wait-green", "info", "finish",
            "record-close", "store-close", "embed-close",
        ])
        row = dense.LedgerRow(chunk.content_hash, header.BARE_HEADER_HASH, NAME, dense.point_id(chunk.chunk_id))
        self.assertEqual(self.record.commits, [(replace(counts, dense_points=0, dense_indexed=0), (row,), ())])
        self.assertEqual(self.record.manifest_commits, [(self.record.document_rows[0],)])

    def test_header_groups_by_text_and_header_and_only_changes_embedding_input(self) -> None:
        first = chunk_for()
        second = replace(first, doc_id=self.record.document_rows[1].doc_id, chunk_id="2" * 64)
        duplicate = replace(second, chunk_id="3" * 64)
        self.record.chunk_rows[second.doc_id] = (second, duplicate)
        first_opinion = replace(opinion_for(), case_name="Fictitious Áster v. Fable")
        second_opinion = replace(first_opinion, doc_id=second.doc_id, case_name="Fictitious Birch v. Fable")
        self.record.opinions = {first.doc_id: first_opinion, second.doc_id: second_opinion}
        values = self.select_header_generation()

        with self.assertLogs(dense.logger, level="INFO") as logs_capture:
            counts = self.run_build(values)

        self.assertEqual((counts.dense_embedded, counts.dense_texts, counts.dense_requests), (3, 2, 1))
        first_header = "Fictitious Áster v. Fable, 7 Fiction 11 (court1 2099) — majority"
        second_header = "Fictitious Birch v. Fable, 7 Fiction 11 (court1 2099) — majority"
        text_slice = TEXT[first.char_start:first.char_end]
        self.assertEqual(self.embedder.calls, [(f"{first_header}\n\n{text_slice}", f"{second_header}\n\n{text_slice}")])
        self.assertEqual(self.record.opinion_reads, [first.doc_id, second.doc_id])
        self.assertEqual(self.events[:self.events.index("ledger")].count("opinion"), 2)
        name = cast(str, values["name"])
        space = cast(str, values["embedding_space"])
        expected = {}
        for chunk, line in ((first, first_header), (second, second_header)):
            digest = header.header_hash(line)
            expected[(space, chunk.content_hash, digest)] = dense.LedgerRow(chunk.content_hash, digest, name, dense.point_id(chunk.chunk_id))
        self.assertEqual(self.record.ledger, expected)
        points = self.store.collections[name]
        self.assertEqual(set(points), {dense.point_id(chunk.chunk_id) for chunk in (first, second, duplicate)})
        for chunk, opinion in ((first, first_opinion), (second, second_opinion), (duplicate, second_opinion)):
            point = points[dense.point_id(chunk.chunk_id)]
            self.assertEqual(point.payload, dense.payload_for(chunk, opinion, GEO, lexical.TextKeys(chunk.content_hash, False)))
        for sentinel in (first_header, second_header, first_opinion.case_name, second_opinion.case_name, text_slice):
            self.assertNotIn(sentinel, "\n".join(logs_capture.output))

    def test_header_copy_and_presence_repair_write_separate_rows_for_the_same_slice(self) -> None:
        copied = chunk_for()
        present = replace(copied, chunk_id="2" * 64, section_type="dissent")
        self.record.chunk_rows[copied.doc_id] = (copied, present)
        values = self.select_header_generation()
        name = cast(str, values["name"])
        space = cast(str, values["embedding_space"])
        opinion = opinion_for()
        copied_hash, present_hash = (
            header.header_hash(header.compose("h1", opinion.case_name, opinion.reporter_cites, opinion.docket,
                                             opinion.court, opinion.decided_date, chunk.section_type))
            for chunk in (copied, present)
        )
        home = f"caselaw__corpus-2098-01-01__{space}"
        home_id = dense.point_id("f" * 64)
        copied_vector = (0.7, 0.8, 0.9)
        self.store.collections[home] = {home_id: dense.Point(home_id, copied_vector, {})}
        present_id = dense.point_id(present.chunk_id)
        payload = dense.payload_for(present, opinion, GEO, lexical.TextKeys(present.content_hash, False))
        present_point = dense.Point(present_id, (0.1, 0.2, 0.3), payload)
        self.store.collections[name] = {present_id: present_point}
        copied_key = (space, copied.content_hash, copied_hash)
        self.record.ledger[copied_key] = dense.LedgerRow(copied.content_hash, copied_hash, home, home_id)
        cas.object_path(self.digest, self.store_root).unlink()

        counts = self.run_build(values)

        self.assertEqual((counts.dense_present, counts.dense_copied, counts.dense_embedded), (1, 1, 0))
        self.assertEqual(self.store.retrievals, [(home, (home_id,))])
        self.assertEqual(self.embedder.calls, [])
        copied_id = dense.point_id(copied.chunk_id)
        copied_row = dense.LedgerRow(copied.content_hash, copied_hash, name, copied_id)
        repaired_row = dense.LedgerRow(present.content_hash, present_hash, name, present_id)
        self.assertEqual(self.record.ledger, {copied_key: copied_row, (space, present.content_hash, present_hash): repaired_row})
        self.assertEqual(self.record.commits[0][1:], ((repaired_row,), (copied_row,)))
        self.assertEqual(self.store.collections[name][present_id], present_point)
        self.assertEqual(self.store.collections[name][copied_id].vector, copied_vector)

    def test_header_argument_refusals_precede_generation_reads(self) -> None:
        header_values = self.header_inputs()
        bare_values = dense_inputs()
        invalid = (
            {**bare_values, "header": "h1"},
            {key: value for key, value in header_values.items() if key != "header"},
            {**header_values, "header": None},
            {**header_values, "header": "h999"},
            {**header_values, "header": "h1\n"},
            {**header_values, "header": 1},
        )
        with patch.object(self.record, "read", wraps=self.record.read) as read:
            for values in invalid:
                with self.subTest(values=values), self.assertRaises(dense.DenseFailure) as raised:
                    self.run_build(values)
                self.assertEqual(raised.exception.reason, "invalid")
        read.assert_not_called()

    def test_header_bytes_over_the_per_text_cap_send_no_request_or_point_write(self) -> None:
        chunk = chunk_for()
        opinion = opinion_for()
        line = header.compose("h1", opinion.case_name, opinion.reporter_cites, opinion.docket,
                              opinion.court, opinion.decided_date, chunk.section_type)
        count = dense.EMBED_TEXT_TOKEN_CAP - len(line)
        self.assertGreater(count + len(line.encode("utf-8")), dense.EMBED_TEXT_TOKEN_CAP)
        self.record.chunk_rows[chunk.doc_id] = (replace(chunk, token_count=count),)
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build(self.select_header_generation())
        self.assertEqual(raised.exception.reason, "chunk-too-long")
        self.assertEqual(self.embedder.calls, [])
        self.assertNotIn("upsert-ack", self.events)
        self.assertFalse(self.record.ledger)

    def distinct_chunks(self, count: int) -> None:
        self.record.document_rows = []
        self.record.chunk_rows = {}
        for index in range(count):
            text = f"α🙂 FICTITIOUS UNIQUE TEXT {index}"
            doc_id = f"{index + 1:064x}"
            digest = self.save_text(text)
            self.record.document_rows.append(lexical.Document(doc_id, digest, "fictions", index + 1))
            self.record.chunk_rows[doc_id] = (replace(chunk_for(), doc_id=doc_id, chunk_id=f"{index + 1:032x}" + "a" * 32,
                                                    char_end=len(text), content_hash=hashlib.sha256(text[2:].encode()).hexdigest()),)

    def test_sample_filters_before_chunk_reads_and_counts_kept_chunks_with_the_same_limit(self) -> None:
        documents, selection = sample_scope(self.digest)
        self.record.document_rows = list(documents)
        self.record.chunk_rows = {
            document.doc_id: (replace(chunk_for(), doc_id=document.doc_id, chunk_id=f"{index + 101:064x}"),)
            for index, document in enumerate(documents) if index != 1
        }
        name = sample.sample_name(NAME)
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=name)
        counts = self.run_build({**dense_inputs(), "name": name, "sample": selection, "limit": 2})
        self.assertEqual((counts.dense_total, counts.dense_scope, counts.dense_embedded, counts.dense_manifest), (2, 1, 1, 1))
        self.assertEqual(self.record.chunk_count_reads, [(documents[0].doc_id, documents[2].doc_id), (documents[0].doc_id,)])
        self.assertEqual(self.record.chunk_reads, [documents[0].doc_id])
        self.assertEqual(self.record.scopes, [])
        self.assertEqual(self.record.limits, [None, 2, 2])
        self.assertEqual(self.record.start_counts[0].dense_scope, 1)
        self.assertEqual((self.record.open_streams, self.record.closed_streams), (0, 3))
        self.assertEqual(set(self.record.manifest), {(name, sample.source_id(documents[0].source, documents[0].opinion_id))})

    def test_gold_outside_the_fill_is_embedded_and_manifested(self) -> None:
        documents, selection = sample_scope(self.digest)
        self.record.document_rows = list(documents)
        self.record.chunk_rows = {
            document.doc_id: (replace(chunk_for(), doc_id=document.doc_id, chunk_id=f"{index + 101:064x}"),)
            for index, document in enumerate(documents) if index != 1
        }
        name = sample.sample_name(NAME)
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=name)
        counts = self.run_build({**dense_inputs(), "name": name, "sample": selection})
        self.assertEqual((counts.dense_scope, counts.dense_embedded, counts.dense_manifest), (2, 2, 2))
        self.assertEqual(self.record.chunk_reads, [documents[0].doc_id, documents[2].doc_id])
        self.assertEqual(set(self.record.manifest), {
            (name, sample.source_id(document.source, document.opinion_id))
            for index, document in enumerate(documents) if index != 1
        })

    def test_manifest_waits_for_every_request_of_a_document_and_rerun_inserts_zero(self) -> None:
        text = "".join(chr(0x1000 + index) for index in range(dense.EMBED_BATCH_TEXTS + 1))
        document = replace(self.record.document_rows[0], canonical_text_sha256=self.save_text(text))
        self.record.document_rows = [document]
        self.record.chunk_rows = {document.doc_id: tuple(
            replace(chunk_for(), chunk_id=f"{index + 1:064x}", char_start=index, char_end=index + 1,
                    content_hash=hashlib.sha256(character.encode()).hexdigest(), token_count=1)
            for index, character in enumerate(text)
        )}
        first_commit = threading.Event()
        guard = threading.Lock()
        requests = 0
        commit = self.record.progress

        def reply() -> None:
            nonlocal requests
            with guard:
                requests += 1
                selected = requests
            if selected == 2:
                self.assertTrue(first_commit.wait(timeout=2), "The first request must commit before the last one is acknowledged.")

        def progress(
            name: str, counts: dense.DenseCounts, inserts: Sequence[dense.LedgerRow] = (),
            rehomes: Sequence[dense.LedgerRow] = (), documents: Sequence[lexical.Document] = (),
        ) -> dense.DenseCounts:
            updated = commit(name, counts, inserts, rehomes, documents)
            if updated.dense_requests == 1:
                self.assertEqual(self.record.manifest, {})
                first_commit.set()
            return updated

        self.embedder.before_reply = reply
        with patch.object(self.record, "progress", side_effect=progress):
            counts = self.run_build()
        self.assertEqual((counts.dense_requests, counts.dense_manifest), (2, 1))
        self.assertEqual(self.record.manifest_commits, [(), (document,)])
        self.assertEqual(len(self.record.ledger), len(text))
        before = dict(self.record.manifest)
        self.embedder.before_reply = None
        again = self.run_build()
        self.assertEqual((again.dense_requests, again.dense_manifest, again.dense_present), (0, 0, len(text)))
        self.assertEqual(self.record.manifest, before)

    def test_failed_upsert_never_records_a_manifest_or_ledger(self) -> None:
        failure = dense.DenseFailure("store", error="FICTITIOUS_PRIVATE_DETAIL")
        self.store.upsert_failure = failure
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.record.manifest, {})
        self.assertEqual(self.record.ledger, {})
        self.assertEqual(self.record.counts.dense_manifest, 0)

    def test_sample_live_refill_and_its_failure_keep_the_promoted_generation(self) -> None:
        name = sample.sample_name(NAME)
        values = {**dense_inputs(), "name": name, "sample": {"gold": [], "fill_per_million": sample.SAMPLE_FILL_MAX}}
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=name, state="live")
        promoted = self.record.generation
        self.run_build(values)
        self.assertEqual(self.record.generation, promoted)
        self.assertNotIn("resume", self.events)
        timestamps = (self.record.lexical_built_at, self.record.dense_built_at, self.record.built_at)
        manifest = dict(self.record.manifest)
        text = TEXT + " Fictitious refill material."
        document = lexical.Document("e" * 64, self.save_text(text), "fictions", 419)
        self.record.document_rows.append(document)
        self.record.chunk_rows[document.doc_id] = (
            replace(chunk_for(), doc_id=document.doc_id, chunk_id="f" * 64, char_end=len(text),
                    content_hash=hashlib.sha256(text[2:].encode()).hexdigest()),
        )
        points = dict(self.store.collections[name])
        self.embedder.failure = dense.DenseFailure("embed")
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build(values)
        self.assertEqual((raised.exception.reason, self.record.failure), ("embed", "embed"))
        self.assertEqual(self.record.generation, promoted)
        self.assertEqual((self.record.lexical_built_at, self.record.dense_built_at, self.record.built_at), timestamps)
        self.assertEqual(self.record.manifest, manifest)
        self.assertEqual(self.store.collections[name], points)

    def test_scope_read_failure_closes_counting_stream_and_keeps_the_first_failure(self) -> None:
        document = self.record.document_rows[0]
        failure = dense.DenseFailure("database", error="FICTITIOUS_PRIMARY_DETAIL")
        closed: list[bool] = []

        def documents(*_args: object) -> Iterator[lexical.Document]:
            try:
                yield from (document,) * (dense.DOCUMENT_BATCH_SIZE + 1)
            finally:
                closed.append(True)
                raise OSError("FICTITIOUS_CLEANUP_DETAIL")

        values = {**dense_inputs(), "sample": {"gold": [], "fill_per_million": sample.SAMPLE_FILL_MAX}}
        with (
            patch.object(self.record, "documents", side_effect=documents),
            patch.object(self.record, "chunk_counts", side_effect=failure),
            self.assertRaises(dense.DenseFailure) as raised,
        ):
            self.run_build(values)
        self.assertIs(raised.exception, failure)
        self.assertEqual(closed, [True])
        self.assertNotIn("start", self.events)
        self.assertEqual(self.record.chunk_reads, [])

    def test_first_run_creates_pauses_fills_commits_restores_and_finishes(self) -> None:
        counts = self.run_build()
        self.assertEqual((counts.dense_total, counts.dense_scope, counts.dense_embedded, counts.dense_texts, counts.dense_tokens, counts.dense_requests), (1, 1, 1, 1, 7, 1))
        self.assertEqual((counts.dense_points, counts.dense_indexed, counts.dense_limit), (1, 1, 0))
        self.assertEqual(self.store.thresholds, [dense.FILL_INDEXING_THRESHOLD, dense.SHIPPED_INDEXING_THRESHOLD])
        self.assertEqual(self.record.scopes, [None, None])
        self.assertEqual(self.record.limits, [None])
        for first, second in (("create", "indexes"), ("pause", "embed"), ("upsert-ack", "commit"),
                              ("commit", "restore"), ("restore", "wait-green"), ("wait-green", "finish")):
            self.assertLess(self.events.index(first), self.events.index(second))
        chunk = chunk_for()
        identifier = dense.point_id(chunk.chunk_id)
        point = self.store.collections[NAME][identifier]
        self.assertEqual(point.payload, dense.payload_for(chunk, opinion_for(), GEO, lexical.TextKeys(chunk.content_hash, False)))
        self.assertEqual(self.record.ledger[bare_ledger_key(chunk.content_hash)],
                         dense.LedgerRow(chunk.content_hash, header.BARE_HEADER_HASH, NAME, identifier))
        self.assertEqual(self.record.finished, (counts, NOW, False))
        self.assertEqual((self.record.dense_built_at, self.record.built_at), (NOW, NOW))
        assert self.record.generation is not None
        self.assertEqual(self.record.generation.state, "built")
        self.assertTrue(self.record.closed and self.store.closed and self.embedder.closed)
        self.assertEqual(len(self.pace.threads), counts.dense_requests)
        self.assertNotIn(threading.get_ident(), self.pace.threads)

    def test_two_writers_bound_submissions_until_main_thread_commits(self) -> None:
        self.distinct_chunks(dense.EMBED_BATCH_TEXTS * dense.BULK_WRITERS + 1)
        barrier = threading.Barrier(dense.BULK_WRITERS)
        calls = 0
        guard = threading.Lock()

        def meet() -> None:
            nonlocal calls
            with guard:
                calls += 1
                first_wave = calls <= dense.BULK_WRITERS
            if first_wave:
                barrier.wait(timeout=2)

        self.embedder.before_reply = meet
        record = self.record
        submitted: list[int] = []

        class BoundedExecutor(ThreadPoolExecutor):
            def submit(self, fn, /, *args, **kwargs):
                assert len(submitted) + 1 - record.counts.dense_requests <= dense.BULK_WRITERS
                submitted.append(len(submitted))
                return super().submit(fn, *args, **kwargs)

        with patch.object(dense, "ThreadPoolExecutor", BoundedExecutor):
            counts = self.run_build()
        self.assertEqual(counts.dense_requests, len(submitted))
        self.assertEqual(counts.dense_embedded, len(self.record.document_rows))
        self.assertEqual(len(set(self.pace.threads[:dense.BULK_WRITERS])), dense.BULK_WRITERS)

    def test_present_chunks_skip_text_and_requests_and_repair_a_missing_ledger(self) -> None:
        chunk = chunk_for()
        identifier = dense.point_id(chunk.chunk_id)
        self.store.collections[NAME] = {identifier: dense.Point(identifier, (0.1, 0.2, 0.3), {})}
        cas.object_path(self.digest, self.store_root).unlink()
        counts = self.run_build()
        self.assertEqual((counts.dense_present, counts.dense_embedded, counts.dense_copied, counts.dense_requests), (1, 0, 0, 0))
        self.assertEqual(counts.dense_manifest, 1)
        self.assertEqual(self.record.ledger[bare_ledger_key(chunk.content_hash)].point_id, identifier)
        self.assertFalse(self.embedder.calls)
        self.assertFalse(self.record.opinion_reads)
        self.assertNotIn("create", self.events)
        self.assertNotIn("upsert-ack", self.events)

    def test_present_only_leveling_commits_after_the_payload_ack_and_a_rerun_writes_nothing(self) -> None:
        chunk = chunk_for()
        identifier = dense.point_id(chunk.chunk_id)
        keys = lexical.TextKeys("fictitious-shared-cluster", True)
        self.record.text_keys[chunk.content_hash] = keys
        self.record.ledger[bare_ledger_key(chunk.content_hash)] = dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, NAME, identifier,
        )
        self.store.collections[NAME] = {identifier: dense.Point(identifier, (0.1, 0.2, 0.3), {"court": "fictitious-court"})}
        cas.object_path(self.digest, self.store_root).unlink()
        counts = self.run_build()
        self.assertEqual((counts.dense_present, counts.dense_leveled, counts.dense_embedded), (1, 1, 0))
        self.assertEqual(self.record.key_reads, [(NAME, (chunk.content_hash,))])
        self.assertEqual(self.store.payload_updates, [(NAME, (identifier,), asdict(keys))])
        self.assertEqual(self.store.collections[NAME][identifier].payload, {"court": "fictitious-court", **asdict(keys)})
        first, inserts, rehomes = self.record.commits[0]
        self.assertEqual(first.dense_leveled, 1)
        self.assertEqual((inserts, rehomes), ((), ()))
        self.assertLess(self.events.index("set-payload"), self.events.index("commit"))
        self.store.payload_updates.clear()
        self.events.clear()
        self.record.commits.clear()
        again = self.run_build()
        self.assertEqual((again.dense_present, again.dense_leveled, again.dense_embedded), (1, 0, 0))
        self.assertFalse(self.store.payload_updates)
        self.assertNotIn("upsert-ack", self.events)
        self.assertFalse(self.embedder.calls)

    def test_leveling_groups_pairs_and_counts_once_with_copies_and_embeddings(self) -> None:
        self.distinct_chunks(5)
        chunks = [self.record.chunk_rows[document.doc_id][0] for document in self.record.document_rows]
        shared = lexical.TextKeys("fictitious-shared-cluster", True)
        other = lexical.TextKeys("fictitious-other-cluster", False)
        self.record.text_keys = {chunk.content_hash: shared if index < 2 else other for index, chunk in enumerate(chunks)}
        self.store.collections[NAME] = {
            dense.point_id(chunk.chunk_id): dense.Point(dense.point_id(chunk.chunk_id), (0.1, 0.2, 0.3), {})
            for chunk in chunks[:3]
        }
        home = "caselaw__corpus-2098-01-01__example-space"
        home_id = dense.point_id("f" * 64)
        self.store.collections[home] = {home_id: dense.Point(home_id, (0.7, 0.8, 0.9), {})}
        self.record.ledger[bare_ledger_key(chunks[3].content_hash)] = dense.LedgerRow(
            chunks[3].content_hash, header.BARE_HEADER_HASH, home, home_id,
        )
        counts = self.run_build()
        self.assertEqual((counts.dense_present, counts.dense_leveled, counts.dense_copied, counts.dense_embedded), (3, 3, 1, 1))
        self.assertEqual(self.record.key_reads, [(NAME, tuple(chunk.content_hash for chunk in chunks))])
        self.assertEqual(self.store.payload_updates, [
            (NAME, tuple(dense.point_id(chunk.chunk_id) for chunk in chunks[:2]), asdict(shared)),
            (NAME, (dense.point_id(chunks[2].chunk_id),), asdict(other)),
        ])
        for commit, _, _ in self.record.commits:
            self.assertEqual(commit.dense_leveled, 3)
        self.assertEqual(self.events[:self.events.index("commit")].count("set-payload"), 2)
        for chunk in chunks[3:]:
            self.assertEqual(self.store.collections[NAME][dense.point_id(chunk.chunk_id)].payload,
                             dense.payload_for(chunk, replace(opinion_for(), doc_id=chunk.doc_id), GEO, other))
        self.store.payload_updates.clear()
        self.events.clear()
        calls = len(self.embedder.calls)
        again = self.run_build()
        self.assertEqual((again.dense_present, again.dense_leveled, again.dense_copied, again.dense_embedded), (5, 0, 0, 0))
        self.assertFalse(self.store.payload_updates)
        self.assertNotIn("upsert-ack", self.events)
        self.assertEqual(len(self.embedder.calls), calls)

    def test_absent_point_carries_the_record_pair(self) -> None:
        chunk = chunk_for()
        keys = lexical.TextKeys("fictitious-canonical-cluster", True)
        self.record.text_keys[chunk.content_hash] = keys
        counts = self.run_build()
        payload = self.store.collections[NAME][dense.point_id(chunk.chunk_id)].payload
        self.assertEqual((payload["dupe_cluster"], payload["boilerplate"]), (keys.dupe_cluster, keys.boilerplate))
        self.assertEqual(counts.dense_leveled, 0)
        self.assertFalse(self.store.payload_updates)

    def test_leveling_rides_the_first_embedding_commit_once(self) -> None:
        self.distinct_chunks(3)
        chunk = self.record.chunk_rows[self.record.document_rows[0].doc_id][0]
        identifier = dense.point_id(chunk.chunk_id)
        self.store.collections[NAME] = {identifier: dense.Point(identifier, (0.1, 0.2, 0.3), {})}
        with patch.object(dense, "EMBED_BATCH_TEXTS", 1):
            counts = self.run_build()
        self.assertEqual((counts.dense_present, counts.dense_leveled, counts.dense_embedded), (1, 1, 2))
        self.assertEqual(len(self.record.commits), 2)
        for commit, _, _ in self.record.commits:
            self.assertEqual((commit.dense_present, commit.dense_leveled), (1, 1))
        self.assertLess(self.events.index("set-payload"), self.events.index("commit"))

    def test_kill_after_upsert_before_commit_is_repaired_without_reembedding(self) -> None:
        class Killed(BaseException):
            pass

        self.record.progress_failure = Killed()
        with self.assertRaises(Killed):
            self.run_build()
        self.assertEqual(len(self.store.collections[NAME]), 1)
        self.assertFalse(self.record.ledger)
        self.assertFalse(self.record.manifest)
        self.record.progress_failure = None
        self.embedder.calls.clear()
        counts = self.run_build()
        self.assertEqual((counts.dense_present, counts.dense_requests), (1, 0))
        self.assertEqual(counts.dense_manifest, 1)
        self.assertEqual(len(self.record.ledger), 1)
        self.assertFalse(self.embedder.calls)

    def test_copy_from_another_home_rehomes_once_and_never_reads_text(self) -> None:
        chunk = chunk_for()
        duplicate = replace(chunk, chunk_id="2" * 64)
        self.record.chunk_rows[chunk.doc_id] = (chunk, duplicate)
        home = "caselaw__corpus-2098-01-01__example-space"
        identifier = dense.point_id("f" * 64)
        self.store.collections[home] = {identifier: dense.Point(identifier, (0.7, 0.8, 0.9), {})}
        self.record.ledger[bare_ledger_key(chunk.content_hash)] = dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, home, identifier,
        )
        cas.object_path(self.digest, self.store_root).unlink()
        counts = self.run_build()
        self.assertEqual((counts.dense_copied, counts.dense_embedded, counts.dense_texts), (2, 0, 0))
        self.assertEqual(counts.dense_manifest, 1)
        self.assertEqual(self.store.retrievals, [(home, (identifier,))])
        self.assertEqual(self.record.ledger[bare_ledger_key(chunk.content_hash)], dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, NAME, dense.point_id(chunk.chunk_id),
        ))
        self.assertEqual(len(self.record.commits[0][2]), 1)
        self.assertFalse(self.embedder.calls)

    def test_dropped_and_wiped_homes_embed_and_rehome_the_existing_row(self) -> None:
        chunk = chunk_for()
        for home in ("caselaw__corpus-2098-01-01__example-space", NAME):
            with self.subTest(home=home):
                self.store.collections.clear()
                self.record.ledger[bare_ledger_key(chunk.content_hash)] = dense.LedgerRow(
                    chunk.content_hash, header.BARE_HEADER_HASH, home, dense.point_id("f" * 64),
                )
                self.record.commits.clear()
                counts = self.run_build()
                self.assertEqual((counts.dense_embedded, counts.dense_copied), (1, 0))
                self.assertEqual(self.record.commits[0][1], ())
                self.assertEqual(self.record.commits[0][2], (dense.LedgerRow(
                    chunk.content_hash, header.BARE_HEADER_HASH, NAME, dense.point_id(chunk.chunk_id),
                ),))

    def test_same_hash_embeds_one_text_and_reads_each_document_once(self) -> None:
        chunk = chunk_for()
        second = replace(chunk, doc_id="d" * 64, chunk_id="2" * 64)
        self.record.chunk_rows[second.doc_id] = (second, replace(second, chunk_id="3" * 64))
        with patch.object(lexical, "canonical_text", wraps=lexical.canonical_text) as read:
            counts = self.run_build()
        self.assertEqual((counts.dense_embedded, counts.dense_texts, counts.dense_requests), (3, 1, 1))
        self.assertEqual(self.embedder.calls, [(TEXT[chunk.char_start:chunk.char_end],)])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.record.key_reads, [(NAME, (chunk.content_hash,))])
        self.assertEqual(len(self.record.ledger), 1)

    def test_limit_and_short_hour_reading_leave_the_dense_half_unbuilt(self) -> None:
        self.distinct_chunks(3)
        self.embedder.before_reply = lambda: setattr(self, "seconds", 17.0)
        counts = self.run_build({**dense_inputs(), "limit": 2})
        self.assertEqual((counts.dense_total, counts.dense_scope, counts.dense_limit, counts.dense_embedded), (3, 2, 2, 2))
        self.assertEqual(self.record.scopes, [None, 2])
        self.assertEqual(self.record.limits, [2])
        self.assertEqual((counts.dense_hour_seconds, counts.dense_hour_tokens, counts.dense_hour_written), (17, counts.dense_tokens, counts.dense_embedded))
        self.assertEqual(self.record.finished, (counts, NOW, True))
        self.assertIsNone(self.record.dense_built_at)
        self.assertIsNone(self.record.built_at)

    def test_hour_triple_is_written_once_and_optimizer_progress_keeps_it(self) -> None:
        self.embedder.before_reply = lambda: setattr(self, "seconds", float(dense.HOUR_SECONDS))

        def indexed(callback: Callable[[int], None]) -> None:
            self.seconds += dense.LOG_SECONDS
            callback(1)

        self.store.indexed_callback = indexed
        counts = self.run_build()
        hour = self.record.commits[0][0]
        self.assertEqual(hour.dense_hour_seconds, dense.HOUR_SECONDS)
        self.assertEqual(hour.dense_hour_tokens, hour.dense_tokens)
        self.assertEqual(hour.dense_hour_written, hour.dense_copied + hour.dense_embedded)
        self.assertEqual((counts.dense_hour_seconds, counts.dense_hour_tokens, counts.dense_hour_written),
                         (hour.dense_hour_seconds, hour.dense_hour_tokens, hour.dense_hour_written))
        self.assertEqual(self.record.commits[-1][0].dense_indexed, 1)

    def test_failed_row_resumes_and_a_rerun_clears_stale_attempt_figures(self) -> None:
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, state="failed")
        self.record.counts = dense.DenseCounts(dense_limit=19, dense_hour_seconds=3700, dense_tokens=91)
        counts = self.run_build()
        self.assertIn("resume", self.events)
        self.assertEqual(counts.dense_limit, 0)
        self.assertEqual(counts.dense_hour_seconds, 0)
        self.assertEqual(counts.dense_tokens, 7)
        before = len(self.embedder.calls)
        again = self.run_build()
        self.assertEqual((again.dense_present, again.dense_embedded, again.dense_tokens), (1, 0, 0))
        self.assertEqual(len(self.embedder.calls), before)

    def test_empty_generation_finishes_and_dense_first_waits_for_lexical(self) -> None:
        self.record.chunk_rows = dict.fromkeys(self.record.chunk_rows, ())
        self.record.lexical_built_at = None
        counts = self.run_build()
        self.assertEqual((counts.dense_scope, counts.dense_points, counts.dense_requests), (0, 0, 0))
        self.assertFalse(self.record.key_reads)
        self.assertEqual(self.record.dense_built_at, NOW)
        self.assertIsNone(self.record.built_at)
        assert self.record.generation is not None
        self.assertEqual(self.record.generation.state, "building")

    def test_invalid_dense_and_lexical_arguments_refuse_before_reading_scope(self) -> None:
        for key, value in (
            ("served_model", "private invalid model"), ("served_model", None),
            ("dimensions", True), ("dimensions", 0), ("dimensions", dense.DIMENSIONS_MAX + 1),
            ("limit", True), ("limit", 0), ("limit", -1), ("limit", "3"),
            ("pipeline", "unregistered"), ("unexpected", 1),
        ):
            with self.subTest(key=key), self.assertRaises(dense.DenseFailure) as raised:
                self.run_build({**dense_inputs(), key: value})
            self.assertEqual(raised.exception.reason, "invalid")
            self.assertEqual(self.record.failure, "invalid")
        self.assertFalse(self.record.scopes)
        with self.assertRaises(dense.DenseFailure) as raised:
            dense.build(dense_inputs(), True, self.record, self.store, self.embedder, self.pace, self.store_root, work_root=self.work_root)
        self.assertEqual(raised.exception.reason, "invalid")

    def test_generation_mismatches_and_terminal_states_refuse(self) -> None:
        generation = self.record.generation
        assert generation is not None
        variants = (None, replace(generation, gen_id="other"), replace(generation, inputs_hash="f" * 64),
                    replace(generation, collection="other"), replace(generation, pipeline="9.9.9"),
                    replace(generation, embedding_space="other"))
        for variant in variants:
            self.record.generation = variant
            with self.subTest(variant=variant), self.assertRaises(dense.DenseFailure) as raised:
                self.run_build()
            self.assertEqual(raised.exception.reason, "generation-mismatch")
        for state in ("live", "retired"):
            self.record.generation = replace(generation, state=state)
            with self.subTest(state=state), self.assertRaises(dense.DenseFailure) as raised:
                self.run_build()
            self.assertEqual(raised.exception.reason, "invalid")
        self.assertNotIn("create", self.events)

    def test_busy_lock_leaves_the_generation_and_ledger_untouched(self) -> None:
        generation = self.record.generation
        path = self.work_root / f"{NAME}{dense.DENSE_LOCK_SUFFIX}"
        with path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(dense.DenseFailure) as raised:
                self.run_build()
        self.assertEqual(raised.exception.reason, "busy")
        self.assertEqual(self.record.generation, generation)
        self.assertIsNone(self.record.failure)
        self.assertFalse(self.record.ledger)

    def test_config_mismatch_never_writes_the_collection(self) -> None:
        self.store.collections[NAME] = {}
        self.store.config["params"]["vectors"]["size"] = WIDTH + 1
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertEqual(raised.exception.reason, "config-mismatch")
        self.assertEqual(self.events[:2], ["info", "fail"])
        self.assertFalse(self.store.thresholds)
        self.assertNotIn("indexes", self.events)

    def test_overlong_batch_sends_no_embed_or_point_write(self) -> None:
        chunk = chunk_for()
        self.record.chunk_rows[chunk.doc_id] = (chunk, replace(chunk, chunk_id="2" * 64, token_count=dense.EMBED_TEXT_TOKEN_CAP + 1))
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertEqual(raised.exception.reason, "chunk-too-long")
        self.assertFalse(self.embedder.calls)
        self.assertNotIn("upsert-ack", self.events)

    def test_overlong_fresh_text_prevents_the_same_batch_copy_from_writing(self) -> None:
        chunk = chunk_for()
        overlong = replace(chunk_for(3), chunk_id="2" * 64, token_count=dense.EMBED_TEXT_TOKEN_CAP + 1)
        self.record.chunk_rows[chunk.doc_id] = (chunk, overlong)
        home = "caselaw__corpus-2098-01-01__example-space"
        identifier = dense.point_id("f" * 64)
        self.store.collections[home] = {identifier: dense.Point(identifier, (0.7, 0.8, 0.9), {})}
        self.record.ledger[bare_ledger_key(chunk.content_hash)] = dense.LedgerRow(
            chunk.content_hash, header.BARE_HEADER_HASH, home, identifier,
        )
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertEqual(raised.exception.reason, "chunk-too-long")
        self.assertFalse(self.embedder.calls)
        self.assertNotIn("upsert-ack", self.events)
        self.assertFalse(self.store.collections[NAME])

    def test_text_failures_database_local_embed_and_store_reasons_are_recorded(self) -> None:
        path = cas.object_path(self.digest, self.store_root)
        for body, reason in ((None, "missing-text"), (b"wrong-text", "text-mismatch")):
            if body is None:
                path.unlink()
            else:
                path.write_bytes(body)
            with self.subTest(reason=reason), self.assertRaises(dense.DenseFailure) as raised:
                self.run_build()
            self.assertEqual((raised.exception.reason, self.record.failure), (reason, reason))
        path.write_text(TEXT, encoding="utf-8")
        self.record.read_failure = lexical.LexicalFailure("database", error="OperationalError")
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.record.read_failure = None
        for client, attribute, reason in ((self.embedder, "failure", "embed"), (self.store, "upsert_failure", "store")):
            setattr(client, attribute, dense.DenseFailure(reason))
            with self.subTest(reason=reason), self.assertRaises(dense.DenseFailure) as raised:
                self.run_build()
            self.assertEqual((raised.exception.reason, self.record.failure), (reason, reason))
            setattr(client, attribute, None)
        self.work_root = self.root / "missing-work-root"
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertEqual((raised.exception.reason, self.record.failure), ("local", "local"))

    def test_failed_writer_joins_running_work_before_cleanup_and_keeps_first_failure(self) -> None:
        self.distinct_chunks(dense.EMBED_BATCH_TEXTS * 3)
        barrier = threading.Barrier(dense.BULK_WRITERS)
        calls = 0
        guard = threading.Lock()
        failure = dense.DenseFailure("embed", error="FICTITIOUS_PRIVATE_DETAIL")

        def reply() -> None:
            nonlocal calls
            with guard:
                calls += 1
                selected = calls
            barrier.wait(timeout=2)
            if selected == 1:
                raise failure

        self.embedder.before_reply = reply
        with self.assertRaises(dense.DenseFailure) as raised:
            self.run_build()
        self.assertIs(raised.exception, failure)
        self.assertEqual(len(self.embedder.calls), dense.BULK_WRITERS)
        if "upsert-ack" in self.events:
            self.assertLess(self.events.index("upsert-ack"), self.events.index("store-close"))
        self.assertTrue(self.record.closed and self.store.closed and self.embedder.closed)

    def test_cleanup_and_failure_recording_cannot_replace_the_original_failure(self) -> None:
        failure = dense.DenseFailure("embed")
        self.embedder.failure = failure
        with (
            patch.object(self.record, "fail", side_effect=lexical.LexicalFailure("database")),
            patch.object(self.store, "close", side_effect=OSError("private cleanup")),
            self.assertRaises(dense.DenseFailure) as raised,
        ):
            self.run_build()
        self.assertIs(raised.exception, failure)
        self.assertTrue(self.record.closed and self.embedder.closed)

    def test_build_logs_ids_and_counts_without_slices_and_respects_the_interval(self) -> None:
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        output = io.StringIO()
        self.embedder.before_reply = lambda: setattr(self, "seconds", float(dense.LOG_SECONDS))
        try:
            logs.install_handler(output)
            root.setLevel(logging.INFO)
            counts = self.run_build()
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertIn("job_id=77", output.getvalue())
        self.assertIn(NAME, output.getvalue())
        self.assertIn(f"dense_tokens={counts.dense_tokens}", output.getvalue())
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertNotIn(TEXT[2:], output.getvalue())
        self.assertNotIn(opinion_for().docket or "absent-caption", output.getvalue())

    def test_failed_build_logs_the_safe_reason_without_exception_text_or_corpus_content(self) -> None:
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        output = io.StringIO()
        self.embedder.failure = dense.DenseFailure("embed", error="FICTITIOUS_PRIVATE_DETAIL")
        try:
            logs.install_handler(output)
            with self.assertRaises(dense.DenseFailure):
                self.run_build()
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertIn("reason=embed", output.getvalue())
        self.assertIn("job_id=77", output.getvalue())
        self.assertIn(NAME, output.getvalue())
        for sentinel in ("FICTITIOUS_PRIVATE_DETAIL", TEXT, opinion_for().docket, str(self.root)):
            self.assertNotIn(sentinel, output.getvalue())
