"""Lexical serving copies, resumable builds, and their record and HTTP adapters."""

import base64
import fcntl
import hashlib
import io
import json
import logging
import tempfile
import unittest
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, astuple, fields, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast
from unittest.mock import patch

import httpx
import psycopg
from test_worker_caselaw import _CapturedConnection

from gideon.host import cas
from gideon.host.index import sample
from gideon.host.sysio import PathLike, RealHost
from gideon.worker import (
    caselaw,
    chunker,
    citations,
    lexical,
    logs,
    settings,
    treatment,
)
from gideon.worker.pipeline import PIPELINE_VERSION

TEXT = "α🙂FICTITIOUS_TEXT_SENTINEL: 18 U.S.C. § 99999. Fictitious ending."
NOW = datetime(2099, 1, 3, 4, 5, 6, tzinfo=UTC)
NAME = "caselaw__corpus-2099-01-03__example-space"
GEO = {"court1": treatment.Geography("circuit", "ca6", None)}


def inputs_for() -> dict[str, object]:
    return {
        "name": NAME, "collection": "caselaw", "label": "corpus-2099-01-03",
        "snapshot": "fictions-2099-01-02", "courts": {key: asdict(value) for key, value in GEO.items()},
        "pipeline": PIPELINE_VERSION, "embedding_space": "example-space", "inputs_hash": "e" * 64,
    }


def sample_scope(digest: str) -> tuple[tuple[lexical.Document, ...], dict[str, object]]:
    """Provide a fill document, an excluded document, and an out-of-fill gold document."""

    label = cast(str, inputs_for()["label"])
    rate = sample.SAMPLE_FILL_MAX // 2
    included: list[lexical.Document] = []
    excluded: list[lexical.Document] = []
    for number in range(1, 129):
        document = lexical.Document(f"{number:064x}", digest, "fictions", number)
        (included if sample.in_fill(label, document.doc_id, rate) else excluded).append(document)
        if included and len(excluded) >= 2:
            break
    else:
        raise AssertionError("The fictitious scope must contain both fill and excluded documents.")
    documents = (included[0], excluded[0], excluded[1])
    selection = sample.SampleInputs((sample.GoldDocument(
        sample.source_id(documents[2].source, documents[2].opinion_id), None,
    ),), rate, "fictitious-set")
    return documents, sample.arguments(selection)


def chunk_for(start: int = 2, end: int = len(TEXT), ordinal: int = 0) -> chunker.NewChunk:
    return chunker.NewChunk(
        str(ordinal + 1) * 64, "a" * 64, PIPELINE_VERSION, ordinal, "b" * 64,
        "majority", start, end, hashlib.sha256(TEXT[start:end].encode()).hexdigest(), 17,
    )


def opinion_for() -> caselaw.NewOpinion:
    return caselaw.NewOpinion(
        31, "a" * 64, "court1", 41, "FICTITIOUS_CAPTION_SENTINEL\n99-A", NOW.date(),
        False, "published", "Published", ("7 Fiction 11", "8 Fiction 12"), "020",
        "FICTITIOUS_CASE_NAME_SENTINEL v. Example", None,
        author="FICTITIOUS_AUTHOR_SENTINEL", en_banc=None,
    )


# The lexical job has no use for citation counts or the reporter's family names.
LEXICAL_OPINION_FIELDS = tuple(
    item.name for item in fields(caselaw.NewOpinion) if item.name not in {"citation_count", "caption_family_names"}
)


def opinion_row(opinion: caselaw.NewOpinion) -> tuple[object, ...]:
    return tuple(getattr(opinion, name) for name in LEXICAL_OPINION_FIELDS)


def citation_for(start: int, end: int, reporter: str | None, key: str | None, ordinal: int = 0) -> citations.NewCitation:
    return citations.NewCitation(
        "c" * 64, "a" * 64, ordinal, start, end, "b" * 64, "majority", "case_cite", "full",
        "FICTITIOUS_RAW_CITE_SENTINEL", reporter, None, key, None, "fictional-pattern",
    )


class Projection(unittest.TestCase):
    def test_slice_uses_code_points_and_refuses_hash_or_span_disagreement(self) -> None:
        chunk = chunk_for()
        self.assertEqual(lexical.slice_for(TEXT, chunk), TEXT[chunk.char_start:chunk.char_end])
        self.assertNotEqual(chunk.char_start, len(TEXT[:chunk.char_start].encode()))
        for variant in (replace(chunk, content_hash="f" * 64), replace(chunk, char_start=-1),
                        replace(chunk, char_end=len(TEXT) + 1), replace(chunk, char_end=chunk.char_start)):
            with self.subTest(chunk=variant), self.assertRaises(lexical.LexicalFailure) as raised:
                lexical.slice_for(TEXT, variant)
            self.assertEqual(raised.exception.reason, "text-mismatch")

    def test_cites_are_contained_deduplicated_and_ordered_with_reporter_preferred(self) -> None:
        chunk = chunk_for(10, 40)
        rows = (
            citation_for(30, 35, None, "fictional-statute", 5),
            citation_for(10, 20, "7 Fiction 11", "ignored-key", 1),
            citation_for(22, 25, "7 Fiction 11", None, 3),
            citation_for(8, 12, "outside-left", None),
            citation_for(38, 42, "outside-right", None),
            citation_for(25, 30, None, None, 4),
        )
        self.assertEqual(lexical.cites_for(chunk, rows), (rows[1].reporter_cite, rows[0].key))

    def test_caption_and_document_come_only_from_the_record(self) -> None:
        opinion = opinion_for()
        chunk = chunk_for()
        text_slice = lexical.slice_for(TEXT, chunk)
        keys = lexical.TextKeys("f" * 64, True)
        document = lexical.serving_document(chunk, text_slice, opinion, (), GEO, keys)
        old_caption = " ".join((
            *opinion.reporter_cites, " ".join((opinion.docket or "").split()),
            opinion.court, opinion.decided_date.isoformat(),
        ))
        self.assertEqual(document.caption, f"{opinion.case_name} {old_caption}")
        self.assertEqual(lexical.caption_for(replace(opinion, author=None)), document.caption)
        for case_name in (None, ""):
            with self.subTest(case_name=case_name):
                self.assertEqual(lexical.caption_for(replace(opinion, case_name=case_name)),
                                 old_caption)
        self.assertNotIn("\n", document.caption)
        self.assertEqual(document.text, text_slice)
        self.assertEqual(document.circuit, GEO[opinion.court].circuit)
        self.assertEqual(document.decided_date, opinion.decided_date.isoformat())
        self.assertEqual(document.opinion_id, opinion.opinion_id)
        self.assertEqual(document.cluster_id, opinion.cluster_id)
        self.assertEqual(document.char_start, chunk.char_start)
        self.assertEqual(document.content_hash, chunk.content_hash)
        self.assertEqual((document.dupe_cluster, document.boilerplate), (keys.dupe_cluster, keys.boilerplate))
        self.assertEqual(set(asdict(document)), set(lexical.INDEX_MAPPING["properties"]))
        self.assertEqual(
            lexical.caption_for(replace(opinion, case_name=None, docket=None, reporter_cites=())),
            f"{opinion.court} {opinion.decided_date.isoformat()}",
        )

    def test_analyzer_preserves_every_citation_form_with_escaped_padding(self) -> None:
        analysis = lexical.INDEX_SETTINGS["analysis"]
        self.assertEqual(analysis["analyzer"]["citation"], {
            "type": "custom", "char_filter": ["citation_forms"], "tokenizer": "standard", "filter": ["lowercase"],
        })
        mappings = analysis["char_filter"]["citation_forms"]
        self.assertEqual(mappings["type"], "mapping")
        self.assertEqual({form for form, _token in lexical.CITATION_FORMS}, {
            "§", "§§", "U.S.C.", "C.F.R.", "U.S.S.G.",
            "Fed. R. Crim. P.", "Fed. R. Civ. P.", "Fed. R. App. P.", "Fed. R. Evid.",
        })
        self.assertEqual(mappings["mappings"], [rf"{form} => \u0020{token}\u0020" for form, token in lexical.CITATION_FORMS])
        for _form, token in lexical.CITATION_FORMS:
            self.assertTrue(token.isascii() and token.isalnum() and token.islower())
        self.assertEqual(lexical.INDEX_MAPPING["dynamic"], "strict")
        self.assertEqual(lexical.INDEX_MAPPING["_meta"]["mapping_version"], lexical.LEXICAL_MAPPING_VERSION)
        self.assertNotIn("number_of_replicas", lexical.INDEX_SETTINGS)


class FakeRecord:
    def __init__(self, digest: str) -> None:
        self.generation: lexical.Generation | None = lexical.Generation(NAME, "caselaw", "e" * 64, PIPELINE_VERSION, "example-space", "building")
        self.document_rows = [lexical.Document("a" * 64, digest, "fictions", 1), lexical.Document("d" * 64, digest, "fictions", 2)]
        self.chunk_rows = {"a" * 64: (chunk_for(),), "d" * 64: ()}
        self.events: list[str] = []
        self.failure: str | None = None
        self.progress_rows: list[lexical.BuildCounts] = []
        self.finished: tuple[lexical.BuildCounts, int, datetime] | None = None
        self.scope: tuple[object, ...] | None = None
        self.fail_at: str | None = None
        self.resumed = False
        self.closed = False
        self.opinion_reads = 0
        self.text_keys: dict[str, lexical.TextKeys] = {}
        self.key_reads: list[tuple[str, ...]] = []
        self.chunk_reads: list[str] = []
        self.lexical_built_at: datetime | None = NOW
        self.built_at: datetime | None = NOW

    def read(self, name: str) -> lexical.Generation | None:
        self.events.append("read")
        if self.fail_at == "read":
            raise psycopg.OperationalError("FICTITIOUS_EXCEPTION_SENTINEL")
        return self.generation

    def resume(self, name: str) -> None:
        self.events.append("resume")
        assert self.generation is not None
        self.generation = replace(self.generation, state="building")
        self.resumed = True

    def progress(self, name: str, counts: lexical.BuildCounts) -> None:
        self.progress_rows.append(counts)

    def finish(self, name: str, counts: lexical.BuildCounts, lexical_bytes: int, at: datetime) -> None:
        self.events.append("finish")
        if self.fail_at == "finish":
            raise lexical.LexicalFailure("database", error="FICTITIOUS_EXCEPTION_SENTINEL")
        self.finished = counts, lexical_bytes, at

    def fail(self, name: str, reason: str) -> None:
        self.failure = reason
        if self.generation is not None and self.generation.state in {"building", "built", "failed"}:
            self.generation = replace(self.generation, state="failed")

    def documents(self, collection: str, source: str, snapshot: date, courts: Sequence[str]) -> Iterator[lexical.Document]:
        self.scope = collection, source, snapshot, tuple(courts)
        yield from self.document_rows

    def chunks(self, doc_id: str, pipeline: str) -> tuple[chunker.NewChunk, ...]:
        assert pipeline == PIPELINE_VERSION
        self.chunk_reads.append(doc_id)
        return self.chunk_rows[doc_id]

    def citations(self, doc_id: str, pipeline: str) -> tuple[citations.NewCitation, ...]:
        assert pipeline == PIPELINE_VERSION
        return (citation_for(10, 20, "FICTITIOUS_CITE_SENTINEL", None),)

    def opinion(self, doc_id: str) -> caselaw.NewOpinion:
        self.opinion_reads += 1
        return opinion_for()

    def keys_for(self, name: str, hashes: Sequence[str]) -> dict[str, lexical.TextKeys]:
        assert name in {NAME, sample.sample_name(NAME)}
        self.key_reads.append(tuple(hashes))
        return {content_hash: self.text_keys.get(content_hash, lexical.TextKeys(content_hash, False)) for content_hash in hashes}

    def close(self) -> None:
        self.closed = True


class FakeStore:
    def __init__(self) -> None:
        self.version: int | None = None
        self.rows: dict[str, lexical.ServingDocument] = {}
        self.writes = 0
        self.conflicts: set[str] = set()
        self.fail_at: str | None = None
        self.closed = False
        self.refreshes = 0
        self.updates: list[tuple[str, lexical.TextKeys]] = []
        self.unknown_keys: set[str] = set()

    def _check(self, operation: str) -> None:
        if self.fail_at == operation:
            raise lexical.LexicalFailure("store", error="FICTITIOUS_EXCEPTION_SENTINEL")

    def mapping_version(self, name: str) -> int | None:
        self._check("mapping")
        return self.version

    def create(self, name: str) -> None:
        self._check("create")
        self.version = lexical.LEXICAL_MAPPING_VERSION

    def present(self, name: str, ids: Sequence[str]) -> dict[str, lexical.TextKeys | None]:
        self._check("present")
        return {identifier: None if identifier in self.unknown_keys else lexical.TextKeys(self.rows[identifier].dupe_cluster, self.rows[identifier].boilerplate) for identifier in ids if identifier in self.rows}

    def bulk_update(self, name: str, updates: Sequence[tuple[str, lexical.TextKeys]]) -> int:
        self._check("update")
        self.updates.extend(updates)
        for identifier, keys in updates:
            self.rows[identifier] = replace(self.rows[identifier], dupe_cluster=keys.dupe_cluster, boilerplate=keys.boilerplate)
            self.unknown_keys.discard(identifier)
        return len(updates)

    def bulk_create(self, name: str, documents: Sequence[tuple[str, lexical.ServingDocument]]) -> tuple[int, int]:
        self._check("bulk")
        self.writes += len(documents)
        for identifier, document in documents:
            self.rows[identifier] = document
        present = len({identifier for identifier, _document in documents} & self.conflicts)
        return len(documents) - present, present

    def refresh(self, name: str) -> None:
        self._check("refresh")
        self.refreshes += 1

    def bytes(self, name: str) -> int:
        self._check("bytes")
        return sum(len(document.text.encode()) for document in self.rows.values())

    def close(self) -> None:
        self.closed = True


class ReadHost(RealHost):
    def __init__(self) -> None:
        super().__init__()
        self.reads: list[Path] = []

    def read_bytes(self, path: PathLike) -> bytes:
        self.reads.append(Path(path))
        return super().read_bytes(path)


class Build(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store_root = self.root / "cas"
        self.work = self.root / "work"
        self.store_root.mkdir()
        self.work.mkdir()
        self.host = ReadHost()
        digest = cas.put(self.host, TEXT.encode(), root=self.store_root)
        assert isinstance(digest, str)
        self.record, self.store = FakeRecord(digest), FakeStore()
        self.input = inputs_for()

    def run_build(self, *, monotonic: Callable[[], float] = lambda: 0.0) -> lexical.BuildCounts:
        return lexical.build(self.input, 17, self.record, self.store, self.store_root,
                             work_root=self.work, host=self.host, clock=lambda: NOW, monotonic=monotonic)

    def refusal(self, reason: str) -> None:
        with self.assertRaises(lexical.LexicalFailure) as raised:
            self.run_build()
        self.assertEqual(raised.exception.reason, reason)
        self.assertEqual(self.record.failure, reason)
        self.assertTrue(self.record.closed)
        self.assertTrue(self.store.closed)

    def test_sample_keeps_fill_and_gold_before_reading_chunks(self) -> None:
        documents, selection = sample_scope(self.record.document_rows[0].canonical_text_sha256)
        self.record.document_rows = list(documents)
        self.record.chunk_rows = {
            document.doc_id: (replace(chunk_for(), doc_id=document.doc_id, chunk_id=f"{index + 101:064x}"),)
            for index, document in enumerate(documents) if index != 1
        }
        name = sample.sample_name(NAME)
        self.input = {**self.input, "name": name, "sample": selection}
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=name)
        counts = self.run_build()
        self.assertEqual(self.record.chunk_reads, [documents[0].doc_id, documents[2].doc_id])
        self.assertEqual((counts.ready, counts.chunked, counts.unchunked, counts.indexed), (2, 2, 0, 2))
        self.assertEqual(set(self.store.rows), {chunk.chunk_id for rows in self.record.chunk_rows.values() for chunk in rows})

    def test_sample_live_refill_succeeds_and_failed_refill_keeps_promoted_state_and_times(self) -> None:
        name = sample.sample_name(NAME)
        self.input = {**self.input, "name": name, "sample": {"gold": [], "fill_per_million": sample.SAMPLE_FILL_MAX}}
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, gen_id=name, state="live")
        promoted = self.record.generation
        timestamps = (self.record.lexical_built_at, self.record.built_at)
        self.run_build()
        self.assertEqual(self.record.generation, promoted)
        self.assertFalse(self.record.resumed)
        document = replace(self.record.document_rows[0], doc_id="e" * 64, opinion_id=419)
        self.record.document_rows.append(document)
        self.record.chunk_rows[document.doc_id] = (replace(chunk_for(), doc_id=document.doc_id, chunk_id="f" * 64),)
        serving = dict(self.store.rows)
        self.store.fail_at = "bulk"
        self.refusal("store")
        self.assertEqual(self.record.generation, promoted)
        self.assertEqual((self.record.lexical_built_at, self.record.built_at), timestamps)
        self.assertEqual(self.store.rows, serving)

    def test_invalid_sample_refuses_before_scope_or_store_writes(self) -> None:
        for selection in ("FICTITIOUS_PRIVATE_ARGUMENT", {}, {"gold": [], "fill_per_million": True}):
            with self.subTest(selection=selection):
                self.input = {**inputs_for(), "sample": selection}
                self.refusal("invalid")
                self.assertIsNone(self.record.scope)
                self.assertEqual(self.record.chunk_reads, [])
                self.assertEqual(self.store.writes, 0)

    def test_first_run_writes_slices_second_run_reads_no_text_or_metadata(self) -> None:
        counts = self.run_build()
        self.assertEqual(asdict(counts), {"ready": 2, "chunked": 1, "unchunked": 1, "indexed": 1, "present": 0, "seconds": 0, "leveled": 0})
        self.assertEqual(self.record.scope, ("caselaw", "fictions", date(2099, 1, 2), tuple(GEO)))
        self.assertEqual(self.store.rows[chunk_for().chunk_id].text, lexical.slice_for(TEXT, chunk_for()))
        self.assertEqual(self.record.finished, (counts, self.store.bytes(NAME), NOW))
        self.assertEqual(len(self.host.reads), 1)
        self.host.reads.clear()
        reads, writes = self.record.opinion_reads, self.store.writes
        again = self.run_build()
        self.assertEqual((again.indexed, again.present), (0, 1))
        self.assertEqual(self.host.reads, [])
        self.assertEqual((self.record.opinion_reads, self.store.writes), (reads, writes))

    def test_failed_resume_and_built_refill_keep_the_required_states(self) -> None:
        assert self.record.generation is not None
        self.record.generation = replace(self.record.generation, state="failed")
        self.run_build()
        self.assertTrue(self.record.resumed)
        self.assertEqual(self.record.generation.state, "building")
        self.record.generation = replace(self.record.generation, state="built")
        self.store.rows.clear()
        self.store.version = None
        self.run_build()
        self.assertEqual(self.record.generation.state, "built")
        self.assertEqual(len(self.store.rows), 1)

    def test_missing_chunks_receive_the_record_keys_and_present_chunks_are_leveled_once(self) -> None:
        content_hash = chunk_for().content_hash
        initial = lexical.TextKeys("b" * 64, True)
        self.record.text_keys[content_hash] = initial
        first = self.run_build()
        self.assertEqual((first.indexed, first.present, first.leveled), (1, 0, 0))
        document = self.store.rows[chunk_for().chunk_id]
        self.assertEqual((document.dupe_cluster, document.boilerplate), (initial.dupe_cluster, initial.boilerplate))
        self.assertEqual(self.record.key_reads, [(content_hash,)])
        updated = lexical.TextKeys("c" * 64, False)
        self.record.text_keys[content_hash] = updated
        self.host.reads.clear()
        second = self.run_build()
        self.assertEqual((second.indexed, second.present, second.leveled), (0, 1, 1))
        self.assertEqual(self.store.updates, [(chunk_for().chunk_id, updated)])
        self.assertEqual(self.host.reads, [])
        writes = self.store.writes
        third = self.run_build()
        self.assertEqual((third.indexed, third.present, third.leveled), (0, 1, 0))
        self.assertEqual(len(self.store.updates), 1)
        self.assertEqual(self.store.writes, writes)

    def test_keys_are_read_once_per_batch_for_distinct_chunk_hashes_and_skipped_when_empty(self) -> None:
        first = chunk_for()
        self.record.chunk_rows["d" * 64] = (replace(first, doc_id="d" * 64, chunk_id="9" * 64),)
        self.run_build()
        self.assertEqual(self.record.key_reads, [(first.content_hash,)])
        self.record.key_reads.clear()
        self.record.chunk_rows = dict.fromkeys(self.record.chunk_rows, ())
        self.run_build()
        self.assertEqual(self.record.key_reads, [])

    def test_old_present_chunks_are_leveled_in_one_batch_and_update_failure_is_store(self) -> None:
        first = chunk_for()
        self.record.chunk_rows["d" * 64] = (replace(first, doc_id="d" * 64, chunk_id="9" * 64),)
        self.run_build()
        self.store.unknown_keys.update(self.store.rows)
        with patch.object(self.store, "bulk_update", wraps=self.store.bulk_update) as bulk:
            counts = self.run_build()
        self.assertEqual((counts.present, counts.leveled), (2, 2))
        self.assertEqual(bulk.call_count, 1)
        self.store.unknown_keys.update(self.store.rows)
        self.store.fail_at = "update"
        self.refusal("store")

    def test_bulk_conflict_is_counted_present_and_empty_scope_finishes(self) -> None:
        self.store.conflicts.add(chunk_for().chunk_id)
        counts = self.run_build()
        self.assertEqual((counts.indexed, counts.present), (0, 1))
        self.record.document_rows.clear()
        self.assertEqual(self.run_build(), lexical.BuildCounts())

    def test_document_batches_continue_after_progress_and_read_each_missing_text_once(self) -> None:
        digest = self.record.document_rows[0].canonical_text_sha256
        self.record.document_rows = [
            lexical.Document(f"{number:064x}", digest, "fictions", number + 1)
            for number in range(lexical.DOCUMENT_BATCH_SIZE + 1)
        ]
        self.record.chunk_rows = {
            document.doc_id: (replace(chunk_for(), doc_id=document.doc_id, chunk_id=f"{number + 100:064x}"),)
            for number, document in enumerate(self.record.document_rows)
        }
        ticks = iter((0.0, lexical.PROGRESS_SECONDS, lexical.PROGRESS_SECONDS * 2, lexical.PROGRESS_SECONDS * 2 + 1))
        with patch.object(self.store, "present", wraps=self.store.present) as presence, patch.object(self.store, "bulk_create", wraps=self.store.bulk_create) as bulk:
            counts = self.run_build(monotonic=lambda: next(ticks))
        self.assertEqual((presence.call_count, bulk.call_count), (2, 2))
        self.assertEqual(counts.ready, len(self.record.document_rows))
        self.assertEqual(counts.indexed, len(self.record.document_rows))
        self.assertEqual(len(self.host.reads), len(self.record.document_rows))
        self.assertEqual([row.ready for row in self.record.progress_rows], [lexical.DOCUMENT_BATCH_SIZE, counts.ready])

    def test_invalid_states_and_identity_mismatch_refuse_before_store_writes(self) -> None:
        original = self.record.generation
        assert original is not None
        for state in ("live", "retired", "unknown"):
            with self.subTest(state=state):
                self.record.generation = replace(original, state=state)
                self.refusal("invalid")
        for row in (None, replace(original, inputs_hash="f" * 64), replace(original, pipeline="1000.0.0")):
            with self.subTest(row=row):
                self.record.generation = row
                self.refusal("generation-mismatch")
        self.assertEqual(self.store.writes, 0)

    def test_each_argument_grammar_refuses_with_a_safe_reason(self) -> None:
        changes: tuple[dict[str, object], ...] = (
            {"collection": "unknown"}, {"label": "corpus-2099-02-30"}, {"snapshot": "fictions-2099-02-30"},
            {"pipeline": "1000.0.0"}, {"embedding_space": "Example"}, {"inputs_hash": "A" * 64},
            {"courts": {}}, {"courts": {"Court1": asdict(GEO["court1"])}},
            {"courts": {"court1": {"level": "unknown", "circuit": None, "state": None}}},
            {"courts": {"court1": {"level": "circuit", "circuit": "unknown", "state": None}}},
            {"courts": {"court1": {"level": "circuit", "circuit": "ca6", "state": "XX"}}},
            {"extra": "FICTITIOUS_PRIVATE_ARGUMENT"},
        )
        for change in changes:
            with self.subTest(change=change):
                self.input = {**inputs_for(), **change}
                self.refusal("invalid")
        self.assertEqual(self.store.writes, 0)
        for name in ("INVALID", NAME + "x" * 255):
            self.input = {**inputs_for(), "name": name}
            with self.assertRaises(lexical.LexicalFailure) as raised:
                self.run_build()
            self.assertEqual(raised.exception.reason, "invalid")

    def test_mapping_and_each_store_operation_failure_records_its_reason(self) -> None:
        self.store.version = lexical.LEXICAL_MAPPING_VERSION + 1
        self.refusal("mapping-mismatch")
        for operation in ("mapping", "create", "present", "bulk", "refresh", "bytes"):
            with self.subTest(operation=operation):
                self.store.version = None
                self.store.rows.clear()
                self.store.fail_at = operation
                self.refusal("store")
        self.store.fail_at = None
        self.record.fail_at = "read"
        self.refusal("database")

    def test_missing_canonical_text_corrupt_object_and_mismatched_slice(self) -> None:
        path = cas.object_path(self.record.document_rows[0].canonical_text_sha256, self.store_root)
        original = path.read_bytes()
        path.unlink()
        self.refusal("missing-text")
        path.write_bytes(b"fictitious corrupt bytes")
        self.refusal("text-mismatch")
        path.write_bytes(original)
        self.record.chunk_rows["a" * 64] = (replace(chunk_for(), content_hash="f" * 64),)
        self.refusal("text-mismatch")

    def test_lock_is_under_work_root_busy_when_held_and_safe_against_symlinks(self) -> None:
        path = self.work / f"{NAME}{lexical.LOCK_SUFFIX}"
        with path.open("w") as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(lexical.LexicalFailure) as raised:
                self.run_build()
            self.assertEqual(raised.exception.reason, "busy")
            # The job holding the lock owns the row, so a busy job leaves it.
            self.assertIsNone(self.record.failure)
            assert self.record.generation is not None
            self.assertEqual(self.record.generation.state, "building")
        path.unlink()
        path.symlink_to(self.root / "outside")
        self.refusal("local")
        self.assertFalse((self.root / "outside").exists())

    def test_progress_and_real_log_handler_never_emit_text_cites_captions_or_paths(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        ticks = iter((0.0, lexical.PROGRESS_SECONDS, lexical.PROGRESS_SECONDS + 1))
        try:
            logs.install_handler(output)
            counts = self.run_build(monotonic=lambda: next(ticks))
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertEqual(len(self.record.progress_rows), 1)
        self.assertEqual(set(asdict(counts)), {"ready", "chunked", "unchunked", "indexed", "present", "seconds", "leveled"})
        for sentinel in (
            "FICTITIOUS_TEXT_SENTINEL", "FICTITIOUS_CITE_SENTINEL", "FICTITIOUS_CAPTION_SENTINEL",
            "FICTITIOUS_CASE_NAME_SENTINEL", str(self.root),
        ):
            self.assertNotIn(sentinel, output.getvalue())
        self.assertIn("job_id=17", output.getvalue())
        self.assertIn(f"generation={NAME}", output.getvalue())
        self.assertIn(f"seconds={round(lexical.PROGRESS_SECONDS)}", output.getvalue())

    def test_failed_build_logs_through_the_real_handler_without_exception_content(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        self.record.fail_at = "finish"
        try:
            logs.install_handler(output)
            self.refusal("database")
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertIn(f"generation={NAME}", output.getvalue())
        self.assertIn("reason=database", output.getvalue())
        for sentinel in ("FICTITIOUS_EXCEPTION_SENTINEL", "FICTITIOUS_TEXT_SENTINEL", "FICTITIOUS_CITE_SENTINEL", "FICTITIOUS_CAPTION_SENTINEL", str(self.root)):
            self.assertNotIn(sentinel, output.getvalue())

    def test_local_failure_and_cleanup_do_not_replace_original_reason(self) -> None:
        self.work.rmdir()
        self.refusal("local")
        self.work.mkdir()
        self.store.fail_at = "bulk"
        with patch.object(self.record, "fail", side_effect=lexical.LexicalFailure("database")), patch.object(self.store, "close", side_effect=OSError("private cleanup")), self.assertRaises(lexical.LexicalFailure) as raised:
            self.run_build()
        self.assertEqual(raised.exception.reason, "store")


def configuration(password_file: Path) -> settings.Settings:
    return settings.Settings("db.example.test", 5432, "example", "example-worker", password_file, 2,
                             "http://store.example.test:9200", "example-user", password_file,
                             "http://vectors.example.test:6333", password_file,
                             "http://embed.example.test:8000", password_file,
                             "corpus.example.test", 5432, "example-corpus", "example-reader", password_file)


class StreamConnection(_CapturedConnection):
    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []
        self.itersize = 0
        self.cursor_closed = False

    def cursor(self, name: str | None = None) -> "StreamConnection":
        if name is not None:
            self.names.append(name)
        return self

    def __iter__(self) -> Iterator[tuple[object, ...]]:
        for row in self.rows:
            if self.commits:
                raise AssertionError("stream transaction committed before the cursor was consumed")
            yield row

    def __exit__(self, *_args: object) -> None:
        self.cursor_closed = True


class RecordAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictitious-password")
        self.writer, self.stream = _CapturedConnection(), StreamConnection()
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

        self.record = lexical.PsycopgGenerations(connect=connect, worker_settings=worker_settings)
        self.addCleanup(self.record.close)

    def test_failure_update_protects_live_state_and_promoted_timestamps(self) -> None:
        self.record.fail(NAME, "store")
        sql, parameters = self.writer.statements[-1]
        self.assertEqual(parameters, ("store", NAME))
        self.assertIn("WHERE gen_id = %s AND state IN ('building', 'built', 'failed')", sql)
        self.assertNotIn("'live'", sql)
        for timestamp in ("lexical_built_at", "dense_built_at", "built_at", "promoted_at"):
            self.assertNotIn(timestamp, sql)
        self.assertEqual(self.writer.commits, 1)

    def test_progress_finish_and_failure_commit_on_the_other_connection(self) -> None:
        generation = lexical.Generation(NAME, "caselaw", "e" * 64, PIPELINE_VERSION, "example-space", "built")
        self.writer.rows = [astuple(generation)]
        self.assertEqual(self.record.read(NAME), generation)
        self.stream.rows = [("a" * 64, "b" * 64, "fictions", 1), ("c" * 64, "d" * 64, "fictions", 2)]
        stream = self.record.documents("caselaw", "fictions", NOW.date(), ("court1",))
        self.assertEqual(next(stream), lexical.Document(*cast(tuple[str, str, str, int], self.stream.rows[0])))
        counts = lexical.BuildCounts(2, 1, 1, 4, 3, 7)
        self.record.progress(NAME, counts)
        self.record.finish(NAME, counts, 4096, NOW)
        self.record.fail(NAME, "store")
        self.record.resume(NAME)
        self.assertEqual(self.stream.commits, 0)
        self.assertEqual(self.writer.commits, 5)
        self.assertEqual(next(stream), lexical.Document(*cast(tuple[str, str, str, int], self.stream.rows[1])))
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertEqual(self.stream.commits, 1)
        self.assertTrue(self.stream.cursor_closed)
        self.assertEqual(self.stream.names, ["lexical_documents"])
        self.assertEqual(self.stream.itersize, lexical.DOCUMENT_BATCH_SIZE)
        self.assertEqual(self.stream.statements, [(lexical.DOCUMENTS_SQL, ("caselaw", "fictions", NOW.date(), ["court1"]))])
        self.assertEqual(json.loads(cast(str, self.writer.statements[1][1][0])), asdict(counts))
        self.assertEqual(json.loads(cast(str, self.writer.statements[2][1][0])), {**asdict(counts), "lexical_bytes": 4096})
        self.assertEqual(self.writer.statements[2][1][1:], (4096, NOW, NOW, NAME))
        self.assertIn("counts = counts || %s::jsonb", lexical.PROGRESS_SQL)
        self.assertIn("counts = counts || %s::jsonb", lexical.FINISH_SQL)
        self.assertIn("bytes = %s + COALESCE((counts->>'dense_bytes')::bigint, 0)", lexical.FINISH_SQL)
        self.assertIn("state = CASE WHEN state = 'building' AND dense_built_at IS NOT NULL THEN 'built' ELSE state END", lexical.FINISH_SQL)
        self.assertIn("dense_built_at IS NOT NULL", lexical.FINISH_SQL)
        self.assertIn("AND state = 'failed'", lexical.RESUME_SQL)
        self.assertIn("d.superseded_by IS NULL", lexical.DOCUMENTS_SQL)
        self.record.close()
        self.assertTrue(self.stream.closed and self.writer.closed)
        self.assertEqual(len(self.calls), 2)

    def test_chunk_citation_and_opinion_projections_and_scope_are_bound(self) -> None:
        chunk, citation, opinion = chunk_for(), citation_for(10, 20, "7 Fiction 11", None), opinion_for()
        for value, operation in ((chunk, lambda: self.record.chunks(chunk.doc_id, chunk.pipeline)),
                                 (citation, lambda: self.record.citations(citation.doc_id, chunk.pipeline))):
            self.stream.rows = [astuple(value)]
            self.assertEqual(operation(), (value,))
        projection, source = lexical.OPINION_SQL.split(" FROM ", 1)
        self.assertEqual(projection, "SELECT " + ", ".join(LEXICAL_OPINION_FIELDS))
        self.assertEqual(source, "opinions WHERE doc_id = %s")
        for author, en_banc in ((opinion.author, True), ("", False), (None, None)):
            with self.subTest(author=author, en_banc=en_banc):
                expected = replace(opinion, author=author, en_banc=en_banc)
                self.stream.rows = [opinion_row(expected)]
                self.assertEqual(self.record.opinion(opinion.doc_id), expected)
        self.assertEqual(self.stream.statements[0], (lexical.CHUNKS_SQL, (chunk.doc_id, chunk.pipeline)))
        self.assertEqual(self.stream.statements[1], (caselaw.READ_CITATIONS_SQL, (citation.doc_id, chunk.pipeline)))
        self.assertEqual(self.stream.statements[2:], [(lexical.OPINION_SQL, (opinion.doc_id,))] * 3)

    def test_corpus_lookups_and_record_commits_leave_the_document_stream_readable(self) -> None:
        """Corpus reads share the cursor transaction; record commits do not."""

        documents = (lexical.Document("a" * 64, "b" * 64, "fictions", 1), lexical.Document("c" * 64, "d" * 64, "fictions", 2))
        self.stream.rows = [astuple(document) for document in documents]
        stream = self.record.documents("caselaw", "fictions", NOW.date(), ("court1",))
        self.addCleanup(getattr(stream, "close", lambda: None))
        self.assertEqual(next(stream), documents[0])
        config = self.configuration
        self.assertEqual(self.calls, [{
            "host": config.corpus_database_host, "port": config.corpus_database_port,
            "dbname": config.corpus_database_name, "user": config.corpus_database_role,
            "password": "fictitious-password", "autocommit": False,
        }])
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
        generation = lexical.Generation(NAME, "caselaw", "e" * 64, PIPELINE_VERSION, "example-space", "built")
        self.writer.rows = [astuple(generation)]
        self.assertEqual(self.record.read(NAME), generation)
        self.assertEqual(self.writer.commits, 1)
        self.assertEqual(self.calls[1], {
            "host": config.database_host, "port": config.database_port,
            "dbname": config.database_name, "user": config.database_role,
            "password": "fictitious-password", "autocommit": False,
        })
        counts = lexical.BuildCounts(ready=2, indexed=3)
        for write in (
            lambda: self.record.resume(NAME),
            lambda: self.record.progress(NAME, counts),
            lambda: self.record.finish(NAME, counts, 4096, NOW),
            lambda: self.record.fail(NAME, "store"),
        ):
            before = self.writer.commits
            write()
            self.assertEqual(self.writer.commits, before + 1)
            self.assertEqual(self.stream.commits, 0)
        self.assertEqual(next(stream), documents[1])
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertEqual(len(self.calls), 2)

    def test_database_failure_rolls_back_and_exposes_only_the_class(self) -> None:
        self.writer.fail_execute = True
        with self.assertRaises(lexical.LexicalFailure) as raised:
            self.record.progress(NAME, lexical.BuildCounts())
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertNotIn("private database detail", str(raised.exception))
        self.assertEqual(self.writer.rollbacks, 1)

    def test_keys_statement_preserves_exact_copy_flags_and_binds_generation_twice(self) -> None:
        hashes = ("a" * 64, "b" * 64)
        self.writer.rows = [(hashes[0], "c" * 64, False), (hashes[1], hashes[1], True)]
        self.assertEqual(self.record.keys_for(NAME, hashes), {
            hashes[0]: lexical.TextKeys("c" * 64, False), hashes[1]: lexical.TextKeys(hashes[1], True),
        })
        statement, parameters = self.writer.statements[-1]
        self.assertEqual(statement, lexical.KEYS_SQL)
        self.assertEqual(parameters, (list(hashes), NAME, NAME))
        self.assertIn("unnest(%s::text[])", statement)
        self.assertIn("COALESCE(m.cluster_id, h.content_hash)", statement)
        self.assertIn("COALESCE(k.boilerplate, false)", statement)
        self.assertIn("LEFT JOIN dupe_members", statement)
        self.assertIn("LEFT JOIN dupe_clusters", statement)

    def test_keys_refuse_missing_or_unasked_hashes_as_database(self) -> None:
        hashes = ("a" * 64, "b" * 64)
        for rows in ([(hashes[0], hashes[0], False)],
                     [(hashes[0], hashes[0], False), ("c" * 64, "c" * 64, True)]):
            with self.subTest(rows=rows):
                self.writer.rows = [tuple(row) for row in rows]
                with self.assertRaises(lexical.LexicalFailure) as raised:
                    self.record.keys_for(NAME, hashes)
                self.assertEqual(raised.exception.reason, "database")


class StoreAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.password = Path(temporary.name) / "password"
        self.password.write_text("fictitious-store-password")
        self.configuration = configuration(self.password)
        self.requests: list[httpx.Request] = []
        self.waits: list[float] = []

    def store(self, respond: Callable[[httpx.Request], httpx.Response]) -> lexical.HttpxStore:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return respond(request)

        store = lexical.HttpxStore(self.configuration, transport=httpx.MockTransport(handler), sleep=self.waits.append)
        self.addCleanup(store.close)
        return store

    def response(self, value: object = None, *, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json=value)

        return respond

    def test_requests_use_file_auth_mapping_and_key_presence(self) -> None:
        document = lexical.serving_document(chunk_for(), lexical.slice_for(TEXT, chunk_for()), opinion_for(), (), GEO, lexical.TextKeys(chunk_for().content_hash, False))

        def respond(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path.endswith("/_mapping"):
                return httpx.Response(404)
            if path.endswith("/_mget"):
                ids = json.loads(request.content)["ids"]
                return httpx.Response(200, json={"docs": [{"_id": identifier, "found": False} for identifier in ids]})
            if path.endswith("/_bulk"):
                identifier = json.loads(request.content.splitlines()[0])["create"]["_id"]
                return httpx.Response(200, json={"items": [{"create": {"_id": identifier, "status": 201}}]})
            if path.endswith(("/_refresh", "/_flush")):
                return httpx.Response(200, json={"_shards": {"failed": 0}})
            if path.endswith("/_stats/store"):
                return httpx.Response(200, json={"_shards": {"failed": 0}, "indices": {NAME: {"total": {"store": {"size_in_bytes": 4096}}}}})
            return httpx.Response(200, json={"acknowledged": True})

        store = self.store(respond)
        self.assertIsNone(store.mapping_version(NAME))
        store.create(NAME)
        self.assertEqual(store.present(NAME, (chunk_for().chunk_id,)), {})
        self.assertEqual(store.bulk_create(NAME, ((chunk_for().chunk_id, document),)), (1, 0))
        store.refresh(NAME)
        self.assertEqual(store.bytes(NAME), 4096)
        self.assertEqual([(request.method, request.url.path) for request in self.requests], [
            ("GET", f"/{NAME}/_mapping"), ("PUT", f"/{NAME}"), ("POST", f"/{NAME}/_mget"),
            ("POST", f"/{NAME}/_bulk"), ("PUT", f"/{NAME}/_settings"),
            ("POST", f"/{NAME}/_refresh"), ("POST", f"/{NAME}/_flush"),
            ("GET", f"/{NAME}/_stats/store"),
        ])
        self.assertEqual(json.loads(self.requests[1].content), {"settings": lexical.INDEX_SETTINGS, "mappings": lexical.INDEX_MAPPING})
        self.assertEqual(self.requests[2].url.params["_source_includes"], "dupe_cluster,boilerplate")
        self.assertNotIn("_source", self.requests[2].url.params)
        payload = self.requests[3].content
        self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(self.requests[3].headers["Content-Type"], "application/x-ndjson")
        self.assertEqual(dict(self.requests[3].url.params), {})
        self.assertEqual(json.loads(payload.splitlines()[1]), json.loads(json.dumps(asdict(document))))
        self.assertEqual(json.loads(self.requests[4].content), lexical.FINISH_SETTINGS)
        self.assertEqual(self.requests[0].extensions["timeout"], lexical.HTTP_TIMEOUT.as_dict())
        for request in self.requests:
            auth = request.headers["Authorization"].removeprefix("Basic ")
            self.assertEqual(base64.b64decode(auth).decode(), f"{self.configuration.opensearch_user}:{self.password.read_text()}")
            self.assertIsNone(request.url.userinfo or None)

    def test_new_client_reads_rotated_password_and_existing_mapping_version(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={NAME: {"mappings": {"_meta": {"mapping_version": lexical.LEXICAL_MAPPING_VERSION}}}})

        first = self.store(respond)
        self.assertEqual(first.mapping_version(NAME), lexical.LEXICAL_MAPPING_VERSION)
        first_auth = self.requests[-1].headers["Authorization"]
        self.password.write_text("fictitious-rotated-password")
        self.assertEqual(self.store(respond).mapping_version(NAME), lexical.LEXICAL_MAPPING_VERSION)
        self.assertNotEqual(self.requests[-1].headers["Authorization"], first_auth)
        self.assertEqual(base64.b64decode(self.requests[-1].headers["Authorization"].split()[1]).decode(),
                         f"{self.configuration.opensearch_user}:{self.password.read_text()}")

    def test_http_pressure_is_retried_bounded_and_other_statuses_refuse(self) -> None:
        replies = iter((429, 503, 200))
        store = self.store(lambda request: httpx.Response(next(replies), json={"acknowledged": True}))
        store.create(NAME)
        self.assertEqual(self.waits, list(lexical.RETRY_WAITS[:2]))
        exhausted = self.store(lambda request: httpx.Response(429))
        before = len(self.requests)
        with self.assertRaises(lexical.LexicalFailure) as raised:
            exhausted.create(NAME)
        self.assertEqual(raised.exception.reason, "store")
        self.assertEqual(len(self.requests) - before, len(lexical.RETRY_WAITS) + 1)
        for status in (301, 400, 401, 500):
            with self.subTest(status=status):
                rejected = self.store(self.response(status=status))
                before = len(self.requests)
                with self.assertRaises(lexical.LexicalFailure):
                    rejected.create(NAME)
                self.assertEqual(len(self.requests) - before, 1)

    def test_request_failures_keep_their_kind_under_the_store_reason(self) -> None:
        def raising(error: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
            def respond(request: httpx.Request) -> httpx.Response:
                raise error("fictitious failure", request=request)

            return respond

        cases: tuple[tuple[str, Callable[[httpx.Request], httpx.Response], str], ...] = (
            ("transport", raising(httpx.ConnectError), "ConnectError"),
            ("timeout", raising(httpx.ReadTimeout), "ReadTimeout"),
            ("busy", self.response(status=503), "HttpStatus"),
            ("busy", self.response(status=429), "HttpStatus"),
            ("rejected", self.response(status=400), "HttpStatus"),
        )
        for kind, respond, error in cases:
            with self.subTest(kind=kind, error=error):
                with self.assertRaises(lexical.LexicalFailure) as raised:
                    self.store(respond).count(NAME, {"kb_id": "matter-a"})
                self.assertEqual((raised.exception.reason, raised.exception.kind, raised.exception.error),
                                 ("store", kind, error))

    def test_bulk_item_failures_are_busy_when_throttled_and_rejected_otherwise(self) -> None:
        def bulk(statuses: Callable[[list[str]], list[int]], *, short: bool = False) -> Callable[[httpx.Request], httpx.Response]:
            def respond(request: httpx.Request) -> httpx.Response:
                ids = [json.loads(line)["update"]["_id"] for line in request.content.splitlines()[::2]]
                items = [
                    {"update": {"_id": identifier, "status": status, **({"result": "updated"} if status == 200 else {})}}
                    for identifier, status in zip(ids, statuses(ids), strict=True)
                ]
                return httpx.Response(200, json={"items": items[:-1] if short else items})

            return respond

        cases: tuple[tuple[Callable[[httpx.Request], httpx.Response], str, str], ...] = (
            (bulk(lambda ids: [200 if identifier == "a" else 429 for identifier in ids]), "busy", "BulkRetriesExhausted"),
            (bulk(lambda ids: [200 if identifier == "a" else 400 for identifier in ids]), "rejected", "BulkItemError"),
            (bulk(lambda ids: [200 for _ in ids], short=True), "rejected", "InvalidBulkReply"),
        )
        for respond, kind, error in cases:
            with self.subTest(error=error):
                self.requests.clear()
                with self.assertRaises(lexical.LexicalFailure) as raised:
                    self.store(respond).set_cluster(NAME, ("a", "b"), "c" * 64)
                self.assertEqual((raised.exception.reason, raised.exception.kind, raised.exception.error),
                                 ("store", kind, error))
        self.assertEqual(len(self.requests), 1)

    def test_set_cluster_writes_one_field_by_id(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            ids = [json.loads(line)["update"]["_id"] for line in request.content.splitlines()[::2]]
            return httpx.Response(200, json={"items": [
                {"update": {"_id": identifier, "status": 200, "result": "updated"}} for identifier in ids
            ]})

        self.assertEqual(self.store(respond).set_cluster(NAME, ("a", "b"), "c" * 64), 2)
        lines = [json.loads(line) for line in self.requests[-1].content.splitlines()]
        self.assertEqual(lines, [
            {"update": {"_id": "a"}}, {"doc": {"dupe_cluster": "c" * 64}},
            {"update": {"_id": "b"}}, {"doc": {"dupe_cluster": "c" * 64}},
        ])

    def test_matter_points_walk_one_tenant_in_chunk_order(self) -> None:
        def hit(chunk_id: str, kb_id: str = "matter-a") -> dict[str, object]:
            source = {"chunk_id": chunk_id, "doc_id": "d" * 64, "kb_id": kb_id, "dupe_cluster": "e" * 64}
            return {"_id": f"key-{chunk_id}", "_source": source, "sort": [chunk_id]}

        pages = iter(([hit("c1"), hit("c2")], [hit("c3")]))

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"_shards": {"failed": 0}, "timed_out": False, "hits": {"hits": next(pages)}})

        points = list(self.store(respond).matter_points(NAME, "matter-a", 2))
        self.assertEqual([(point.point_id, point.chunk_id) for point in points],
                         [("key-c1", "c1"), ("key-c2", "c2"), ("key-c3", "c3")])
        bodies = [json.loads(request.content) for request in self.requests]
        self.assertEqual(bodies[0], {
            "query": {"bool": {"filter": [{"term": {"kb_id": "matter-a"}}]}},
            "_source": list(lexical.MATTER_FIELDS), "size": 2, "sort": [{"chunk_id": "asc"}],
        })
        self.assertEqual(bodies[1]["search_after"], ["c2"])
        refused = (
            [hit("c1", kb_id="matter-b")],
            [{**hit("c1"), "sort": ["c0"]}],
            [hit("c2"), hit("c1")],
        )
        for rows in refused:
            with self.subTest(rows=rows):
                store = self.store(self.response({"_shards": {"failed": 0}, "timed_out": False, "hits": {"hits": rows}}))
                with self.assertRaises(lexical.LexicalFailure) as raised:
                    list(store.matter_points(NAME, "matter-a", 5))
                self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "InvalidSearchReply"))

    def test_bulk_conflicts_and_item_pressure_preserve_successes(self) -> None:
        document = lexical.serving_document(chunk_for(), TEXT, opinion_for(), (), GEO, lexical.TextKeys(chunk_for().content_hash, False))
        identifiers = ("1" * 64, "2" * 64, "3" * 64)

        def respond(request: httpx.Request) -> httpx.Response:
            ids = [json.loads(line)["create"]["_id"] for line in request.content.splitlines()[::2]]
            statuses = (201, 409, 429) if len(ids) == 3 else (201,)
            return httpx.Response(200, json={"errors": True, "items": [
                {"create": {"_id": identifier, "status": status}} for identifier, status in zip(ids, statuses, strict=True)
            ]})

        self.assertEqual(self.store(respond).bulk_create(NAME, [(identifier, document) for identifier in identifiers]), (2, 1))
        retry_ids = [json.loads(line)["create"]["_id"] for line in self.requests[1].content.splitlines()[::2]]
        self.assertEqual(retry_ids, [identifiers[-1]])
        self.assertEqual(self.waits, [lexical.RETRY_WAITS[0]])

    def test_bulk_update_sends_only_keys_and_counts_updated_and_noop(self) -> None:
        updates = (("1" * 64, lexical.TextKeys("a" * 64, True)),
                   ("2" * 64, lexical.TextKeys("b" * 64, False)))

        def respond(request: httpx.Request) -> httpx.Response:
            lines = [json.loads(line) for line in request.content.splitlines()]
            self.assertEqual(lines, [
                {"update": {"_id": updates[0][0]}}, {"doc": asdict(updates[0][1])},
                {"update": {"_id": updates[1][0]}}, {"doc": asdict(updates[1][1])},
            ])
            return httpx.Response(200, json={"items": [
                {"update": {"_id": identifier, "status": 200, "result": result}}
                for (identifier, _keys), result in zip(updates, ("updated", "noop"), strict=True)
            ]})

        self.assertEqual(self.store(respond).bulk_update(NAME, updates), len(updates))
        self.assertTrue(self.requests[0].content.endswith(b"\n"))
        self.assertEqual(self.requests[0].headers["Content-Type"], "application/x-ndjson")
        self.assertEqual(dict(self.requests[0].url.params), {})

    def test_bulk_index_writes_plain_fields_and_overwrites_the_same_ids_on_rerun(self) -> None:
        name = "matters__m1__fictitious-space"
        documents = (
            ("fictitious-point-one", {"kb_id": "fictitious-tenant", "text": TEXT, "ordinal": 0}),
            ("fictitious-point-two", {"kb_id": "fictitious-tenant", "text": "Fictitious second chunk", "boilerplate": False}),
        )
        stored: dict[str, dict[str, object]] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            lines = [json.loads(line) for line in request.content.splitlines()]
            items = []
            for action, mapping in zip(lines[::2], lines[1::2], strict=True):
                identifier = action["index"]["_id"]
                status = 200 if identifier in stored else 201
                stored[identifier] = mapping
                items.append({"index": {"_id": identifier, "status": status}})
            return httpx.Response(200, json={"items": items})

        store = self.store(respond)
        self.assertEqual(store.bulk_index(name, documents), len(documents))
        self.assertEqual(stored, dict(documents))
        rerun = tuple((identifier, {**mapping, "text": "Fictitious refreshed chunk"}) for identifier, mapping in documents)
        self.assertEqual(store.bulk_index(name, rerun), len(rerun))
        self.assertEqual(stored, dict(rerun))
        for request, expected in zip(self.requests, (documents, rerun), strict=True):
            self.assertEqual((request.method, request.url.path), ("POST", f"/{name}/_bulk"))
            self.assertEqual(dict(request.url.params), {"refresh": "wait_for"})
            self.assertEqual(request.headers["Content-Type"], "application/x-ndjson")
            self.assertTrue(request.content.endswith(b"\n"))
            lines = [line for identifier, mapping in expected for line in ({"index": {"_id": identifier}}, mapping)]
            self.assertEqual([json.loads(line) for line in request.content.splitlines()], lines)
        self.requests.clear()
        self.assertEqual(store.bulk_index(name, ()), 0)
        self.assertFalse(self.requests)

    def test_bulk_index_retries_pressed_items_and_obeys_the_byte_bound(self) -> None:
        name = "matters__m1__fictitious-space"
        documents = (("fictitious-first", {"text": TEXT}), ("fictitious-second", {"text": TEXT}))

        def respond(request: httpx.Request) -> httpx.Response:
            ids = [json.loads(line)["index"]["_id"] for line in request.content.splitlines()[::2]]
            return httpx.Response(200, json={"items": [
                {"index": {"_id": identifier, "status": 503 if len(ids) == 2 and identifier == documents[1][0] else 201}}
                for identifier in ids
            ]})

        store = self.store(respond)
        self.assertEqual(store.bulk_index(name, documents), len(documents))
        self.assertEqual(self.waits, [lexical.RETRY_WAITS[0]])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[1].content, lexical._bulk_lines("index", documents[1]))
        bound = max(len(lexical._bulk_lines("index", item)) for item in documents)
        self.requests.clear()
        with patch.object(lexical, "BULK_BYTES", bound):
            self.assertEqual(store.bulk_index(name, documents), len(documents))
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(len(request.content) <= bound for request in self.requests))
        self.assertTrue(all(dict(request.url.params) == {"refresh": "wait_for"} for request in self.requests))
        self.requests.clear()
        with patch.object(lexical, "BULK_BYTES", len(lexical._bulk_lines("index", documents[0])) - 1), self.assertRaises(lexical.LexicalFailure) as raised:
            store.bulk_index(name, documents)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "BulkDocumentTooLarge"))
        self.assertFalse(self.requests)

    def test_bulk_index_refuses_bad_items_and_exhausted_pressure(self) -> None:
        name = "matters__m1__fictitious-space"
        identifier = "fictitious-point"
        documents = ((identifier, {"text": TEXT}),)
        for items in (
            None, [], [{"create": {"_id": identifier, "status": 201}}],
            [{"index": {"_id": "fictitious-other", "status": 200}}],
            [{"index": {"_id": identifier, "status": True}}],
            [{"index": {"_id": identifier, "status": 201, "error": "FICTITIOUS_PRIVATE_ERROR"}}],
            [{"index": {"_id": identifier, "status": 409}}],
            [{"index": {"_id": identifier, "status": 400}}],
        ):
            with self.subTest(items=items), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.response({"items": items})).bulk_index(name, documents)
            self.assertEqual(raised.exception.reason, "store")
            self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))
        self.requests.clear()
        with self.assertRaises(lexical.LexicalFailure) as raised:
            self.store(self.response({"items": [{"index": {"_id": identifier, "status": 429}}]})).bulk_index(name, documents)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "BulkRetriesExhausted"))
        self.assertEqual(len(self.requests), len(lexical.RETRY_WAITS) + 1)
        self.assertTrue(all(dict(request.url.params) == {"refresh": "wait_for"} for request in self.requests))

    def test_filtered_count_and_delete_use_the_same_query(self) -> None:
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "session:fictitious-chat", "doc_id": "a" * 64}
        replies = iter((
            {"count": 7, "_shards": {"failed": 0}}, {"_shards": {"failed": 0}},
            {"failures": [], "timed_out": False}, {"count": 0, "_shards": {"failed": 0}},
        ))
        store = self.store(lambda request: httpx.Response(200, json=next(replies)))
        self.assertEqual(store.count(name, terms), 7)
        store.delete_matching(name, terms)
        self.assertEqual(store.count(name, terms), 0)
        query = {"query": {"bool": {"filter": [{"term": {key: value}} for key, value in terms.items()]}}}
        self.assertEqual([(request.method, request.url.path, dict(request.url.params),
                           json.loads(request.content) if request.content else None)
                          for request in self.requests], [
            ("POST", f"/{name}/_count", {}, query),
            # An acknowledged write whose refresh never ran is made visible before the delete searches.
            ("POST", f"/{name}/_refresh", {}, None),
            ("POST", f"/{name}/_delete_by_query", {"refresh": "true"}, query),
            ("POST", f"/{name}/_count", {}, query),
        ])

    @staticmethod
    def replies(*bodies: object) -> Callable[[httpx.Request], httpx.Response]:
        pending = iter(bodies)
        return lambda request: httpx.Response(200, json=next(pending))

    def test_index_can_disappear_between_refresh_and_delete(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/_refresh"):
                return httpx.Response(200, json={"_shards": {"failed": 0}})
            return httpx.Response(404)

        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "fictitious-tenant"}
        store = self.store(respond)
        with self.assertRaises(lexical.LexicalFailure):
            store.delete_matching(name, terms)
        store.delete_matching(name, terms, absent=True)
        self.assertEqual([request.url.path for request in self.requests], [f"/{name}/_refresh", f"/{name}/_delete_by_query"] * 2)

    def test_only_absent_tolerant_count_and_delete_accept_a_missing_store(self) -> None:
        """Unbind can revisit a generation already collected by gc."""
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "fictitious-tenant", "doc_id": "a" * 64}
        for status in (404, 403, 500):
            with self.subTest(status=status):
                store = self.store(self.response(status=status))
                with self.assertRaises(lexical.LexicalFailure):
                    store.count(name, terms)
                with self.assertRaises(lexical.LexicalFailure):
                    store.delete_matching(name, terms)
                if status == 404:
                    self.assertEqual(store.count(name, terms, absent=True), 0)
                    store.delete_matching(name, terms, absent=True)
                else:
                    with self.assertRaises(lexical.LexicalFailure):
                        store.count(name, terms, absent=True)
                    with self.assertRaises(lexical.LexicalFailure):
                        store.delete_matching(name, terms, absent=True)

    def test_filtered_count_and_delete_refuse_invalid_and_partial_replies(self) -> None:
        name = "matters__m1__fictitious-space"
        terms = {"kb_id": "fictitious-tenant"}
        count_replies: tuple[object, ...] = (
            None, [], {}, {"count": -1}, {"count": True}, {"count": "7"}, {"count": 1.5},
            {"count": 0, "_shards": {"failed": 1}}, {"count": 0, "_shards": {}}, {"count": 0},
        )
        for reply in count_replies:
            with self.subTest(count=reply), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.response(reply)).count(name, terms)
            self.assertEqual(raised.exception.reason, "store")
        for reply in (None, [], {}, {"failures": [], "timed_out": True}, {"failures": []},
                      {"failures": None, "timed_out": False}, {"failures": [], "timed_out": 0},
                      {"failures": [{"reason": "FICTITIOUS_PRIVATE_ERROR"}], "timed_out": False}):
            with self.subTest(delete=reply), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.replies({"_shards": {"failed": 0}}, reply)).delete_matching(name, terms)
            self.assertEqual(raised.exception.reason, "store")
            self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))
        with self.subTest(refresh="shard failure"), self.assertRaises(lexical.LexicalFailure):
            self.store(self.response({"_shards": {"failed": 1}})).delete_matching(name, terms)
        for method in ("count", "delete_matching"):
            for respond in (self.response(status=500), lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY")):
                with self.subTest(method=method), self.assertRaises(lexical.LexicalFailure) as raised:
                    getattr(self.store(respond), method)(name, terms)
                self.assertEqual(raised.exception.reason, "store")

    def test_bulk_update_retries_only_pressed_items_and_obeys_byte_bound(self) -> None:
        updates = (("1" * 64, lexical.TextKeys("a" * 64, True)),
                   ("2" * 64, lexical.TextKeys("b" * 64, False)))

        def respond(request: httpx.Request) -> httpx.Response:
            ids = [json.loads(line)["update"]["_id"] for line in request.content.splitlines()[::2]]
            return httpx.Response(200, json={"items": [
                {"update": {"_id": identifier, "status": 429 if len(ids) == 2 and identifier == updates[1][0] else 200,
                            "result": "updated"}} for identifier in ids
            ]})

        self.assertEqual(self.store(respond).bulk_update(NAME, updates), 2)
        self.assertEqual(self.waits, [lexical.RETRY_WAITS[0]])
        self.assertEqual(json.loads(self.requests[1].content.splitlines()[0]), {"update": {"_id": updates[1][0]}})
        bound = len(self.requests[1].content)
        self.requests.clear()
        with patch.object(lexical, "BULK_BYTES", bound):
            self.assertEqual(self.store(respond).bulk_update(NAME, updates), 2)
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(len(request.content) <= bound for request in self.requests))

    def test_bulk_update_refuses_errors_missing_items_and_wrong_actions(self) -> None:
        identifier = "1" * 64
        replies: tuple[dict[str, object], ...] = (
            {"items": [{"update": {"_id": identifier, "status": 400, "error": "FICTITIOUS_PRIVATE_ERROR"}}]},
            {"items": [{"update": {"_id": identifier, "status": 200, "result": "updated", "error": "FICTITIOUS_PRIVATE_ERROR"}}]},
            {"items": [{"create": {"_id": identifier, "status": 201}}]},
            {"items": [{"update": {"_id": "wrong", "status": 200, "result": "updated"}}]},
            {"items": [{"update": {"_id": identifier, "status": 200, "result": "created"}}]},
            {"items": []},
        )
        for reply in replies:
            with self.subTest(reply=reply), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.response(reply)).bulk_update(NAME, ((identifier, lexical.TextKeys("a" * 64, False)),))
            self.assertEqual(raised.exception.reason, "store")
            self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))

    def test_every_other_bulk_item_error_is_raised(self) -> None:
        document = lexical.serving_document(chunk_for(), TEXT, opinion_for(), (), GEO, lexical.TextKeys(chunk_for().content_hash, False))
        for status in (400, 401, 404, 500):
            with self.subTest(status=status):
                def respond(request: httpx.Request, status=status) -> httpx.Response:
                    return httpx.Response(200, json={"errors": False, "items": [
                        {"create": {"_id": "1" * 64, "status": 201}},
                        {"create": {"_id": "2" * 64, "status": status, "error": "FICTITIOUS_PRIVATE_ERROR"}},
                    ]})

                with self.assertRaises(lexical.LexicalFailure) as raised:
                    self.store(respond).bulk_create(NAME, [("1" * 64, document), ("2" * 64, document)])
                self.assertEqual(raised.exception.reason, "store")
                self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))

    def test_bulk_item_pressure_is_bounded_and_requests_obey_the_byte_bound(self) -> None:
        document = lexical.serving_document(chunk_for(), TEXT, opinion_for(), (), GEO, lexical.TextKeys(chunk_for().content_hash, False))

        def busy(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": [{"create": {"_id": "1" * 64, "status": 503}}]})

        with self.assertRaises(lexical.LexicalFailure):
            self.store(busy).bulk_create(NAME, [("1" * 64, document)])
        self.assertEqual(len(self.requests), len(lexical.RETRY_WAITS) + 1)
        self.requests.clear()

        def created(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": [{"create": {"_id": json.loads(request.content.splitlines()[0])["create"]["_id"], "status": 201}}]})

        first = ("1" * 64, document)
        bound = len(lexical._bulk_lines("create", first))
        with patch.object(lexical, "BULK_BYTES", bound):
            self.assertEqual(self.store(created).bulk_create(NAME, [first, ("2" * 64, document)]), (2, 0))
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(len(request.content) <= bound for request in self.requests))

    def test_presence_is_bounded_and_item_errors_cannot_mean_absent(self) -> None:
        ids = [f"{number:064x}" for number in range(lexical.MGET_BATCH_SIZE + 1)]

        def found(request: httpx.Request) -> httpx.Response:
            selected = json.loads(request.content)["ids"]
            self.assertLessEqual(len(selected), lexical.MGET_BATCH_SIZE)
            return httpx.Response(200, json={"docs": [{"_id": identifier, "found": True, "_source": {}} for identifier in selected]})

        self.assertEqual(self.store(found).present(NAME, ids), dict.fromkeys(ids))
        self.assertEqual(len(self.requests), 2)
        for row in ({"_id": ids[0], "error": "FICTITIOUS_PRIVATE_ERROR"}, {"_id": ids[0], "found": "false"}, {"_id": "wrong", "found": False}):
            with self.subTest(row=row), self.assertRaises(lexical.LexicalFailure):
                self.store(self.response({"docs": [row]})).present(NAME, ids[:1])

    def test_presence_returns_stored_pairs_and_unknown_pairs_only_for_present_ids(self) -> None:
        ids = tuple(f"{number:064x}" for number in range(6))
        rows = [
            {"_id": ids[0], "found": True, "_source": {"dupe_cluster": "a" * 64, "boilerplate": True}},
            {"_id": ids[1], "found": True, "_source": {"dupe_cluster": "b" * 64}},
            {"_id": ids[2], "found": True, "_source": {"dupe_cluster": 17, "boilerplate": False}},
            {"_id": ids[3], "found": True, "_source": {"dupe_cluster": "c" * 64, "boilerplate": 1}},
            {"_id": ids[4], "found": True},
            {"_id": ids[5], "found": False},
        ]
        self.assertEqual(self.store(self.response({"docs": rows})).present(NAME, ids), {
            ids[0]: lexical.TextKeys("a" * 64, True), **dict.fromkeys(ids[1:5]),
        })
        self.assertEqual(dict(self.requests[-1].url.params), {"_source_includes": "dupe_cluster,boilerplate"})
        sources: tuple[object, ...] = (None, [], "FICTITIOUS_PRIVATE_TEXT")
        for source in sources:
            with self.subTest(source=source), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.response({"docs": [{"_id": ids[0], "found": True, "_source": source}]})).present(NAME, ids[:1])
            self.assertEqual(raised.exception.reason, "store")

    def test_malformed_mapping_stats_refresh_and_transport_failures_refuse(self) -> None:
        mapping_replies: tuple[dict[str, object], ...] = ({NAME: {"mappings": {}}}, {NAME: {"mappings": {"_meta": {"mapping_version": True}}}})
        for reply in mapping_replies:
            with self.subTest(reply=reply), self.assertRaises(lexical.LexicalFailure) as raised:
                self.store(self.response(reply)).mapping_version(NAME)
            self.assertEqual(raised.exception.reason, "mapping-mismatch")
        stats_replies: tuple[dict[str, object], ...] = (
            {"_shards": {"failed": 1}}, {"_shards": {"failed": 0}, "indices": {}},
            {"_shards": {"failed": 0}, "indices": {NAME: {"total": {"store": {"size_in_bytes": -1}}}}},
        )
        for reply in stats_replies:
            with self.subTest(reply=reply), self.assertRaises(lexical.LexicalFailure):
                self.store(self.response(reply)).bytes(NAME)
        with self.assertRaises(lexical.LexicalFailure):
            self.store(lambda request: httpx.Response(200, text="FICTITIOUS_INVALID_REPLY")).create(NAME)

        def disconnected(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("FICTITIOUS_PRIVATE_ERROR", request=request)

        with self.assertRaises(lexical.LexicalFailure) as raised:
            self.store(disconnected).create(NAME)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("store", "ConnectError"))
        self.assertNotIn("FICTITIOUS_PRIVATE_ERROR", str(raised.exception))
