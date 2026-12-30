"""Upload homes over the binding fakes and an injected monotonic clock."""

import hashlib
import threading
import unittest
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import psycopg
from test_worker_binding import (
    CANDIDATE,
    DOC_ID,
    JOB_ID,
    NAME,
    PREVIOUS,
    SLICES,
    SPACE,
    TEXT,
    FakeEmbedder,
    FakeRecord,
    FakeVectorStore,
    chunks_for,
)
from test_worker_lexical import configuration

from gideon.host.index import header
from gideon.worker import binding, dense, homes


class HomeWriter(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[str] = []
        self.store = FakeVectorStore(self.events)
        unrelated = binding.point_id(chunks_for()[0].chunk_id, "another")
        self.store.rows[NAME, unrelated] = dense.Point(unrelated, (0.1, 0.2, 0.3), {"doc_id": "another"})
        self.record = FakeRecord(self.store, self.events)
        self.embedder = FakeEmbedder(self.events)
        self.build_record = Mock(return_value=self.record)
        self.build_store = Mock(return_value=self.store)
        self.build_embedder = Mock(return_value=self.embedder)
        self.configuration = replace(configuration(Path("fictional-password")), embed_model="fictional", embed_space=SPACE,
                                     embed_dimensions=3)
        self.now = 10.0
        self.cutoff = self.now + 4
        self.chunks = chunks_for()
        self.text = TEXT
        self.wait: Callable[[threading.Event, float], bool] = threading.Event.wait

    def clock(self) -> float:
        return self.now

    def write(self) -> homes.Counts:
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store,
                              embedder=self.build_embedder, wait=self.wait)
        with factory(DOC_ID, JOB_ID, self.chunks, self.text, self.cutoff + homes.FINISH_SHARE_SECONDS, self.clock) as handle:
            return handle.counts

    def refusal(self, reason: str) -> homes.Counts:
        with self.assertLogs(homes.logger, "INFO") as logs:
            counts = self.write()
        self.assertIn(reason, homes.REASONS)
        self.assertEqual(counts.reason, reason)
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        for field in (f"job_id={JOB_ID}", f"doc_id={DOC_ID}", f"reason={reason}", f"texts={counts.texts}",
                      f"embedded={counts.embedded}", f"held={counts.held}", f"points={counts.points}"):
            self.assertIn(field, line)
        for private in (*SLICES, self.chunks[0].content_hash, "(0.1, 0.2, 0.3)"):
            self.assertNotIn(private, line + repr(counts))
        return counts

    def test_distinct_texts_have_one_keyless_point_and_one_committed_row_each(self) -> None:
        with self.assertNoLogs(homes.logger, "INFO"):
            counts = self.write()
        distinct = tuple(dict.fromkeys(SLICES))
        size = len(distinct)
        self.assertEqual(counts, homes.Counts(texts=size, embedded=size, points=size))
        self.assertEqual(self.embedder.calls, [distinct])
        self.assertEqual(len(self.store.keyless_ids(NAME, DOC_ID)), size)
        points = sum(point.payload.get("doc_id") == DOC_ID for point in self.store.rows.values())
        self.assertEqual(points, counts.points)
        self.assertLess(points, len(self.chunks))
        self.assertEqual(len(self.record.ledger), size)
        for digest, identifier in binding.home_point_ids(DOC_ID, self.chunks).items():
            point = self.store.rows[NAME, identifier]
            self.assertEqual(point.payload, {"profile": "matter", "doc_id": DOC_ID, "dupe_cluster": digest, "boilerplate": False})
            self.assertEqual(self.record.ledger[SPACE, digest, header.BARE_HEADER_HASH],
                             dense.LedgerRow(digest, header.BARE_HEADER_HASH, NAME, identifier))
        self.assertLess(self.events.index("upsert"), self.events.index("ledger commit"))
        self.build_store.assert_called_once_with(self.configuration, monotonic=self.clock, cutoff=self.cutoff)
        self.build_embedder.assert_called_once_with(self.configuration.embed_model, self.configuration.embed_dimensions,
                                                    self.configuration, retry_waits=(), monotonic=self.clock, cutoff=self.cutoff)

    def test_no_time_or_missing_identity_builds_nothing(self) -> None:
        self.now = self.cutoff
        self.refusal("deadline")
        self.now -= 1
        original = self.configuration
        for incomplete in (replace(original, embed_model=None), replace(original, embed_space=None),
                           replace(original, embed_dimensions=None)):
            self.configuration = incomplete
            self.refusal("local")
        for builder in (self.build_record, self.build_store, self.build_embedder):
            builder.assert_not_called()

    def test_record_connect_uses_the_remaining_time_and_its_own_transaction(self) -> None:
        def build(remaining: Callable[[], float], *, connect: Callable[..., object], worker_settings: object) -> FakeRecord:
            self.now = self.cutoff - 2.5
            self.assertEqual(remaining(), 2.5)
            connect(autocommit=False)
            return self.record

        self.build_record.side_effect = build
        with patch.object(psycopg, "connect") as opened:
            self.assertIsNone(self.write().reason)
            opened.assert_called_once_with(autocommit=False, connect_timeout=2)

    def test_each_record_transaction_is_bounded_by_the_time_left(self) -> None:
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [("fictional-row",)]
        left = iter((2.5, 0.25))
        record = homes._BoundedRecord(lambda: next(left), worker_settings=self.configuration)
        record._connection = connection
        for _ in range(2):
            self.assertEqual(record._run((("SELECT 1", ()),), read=True), [("fictional-row",)])
        self.assertEqual([call.args for call in cursor.execute.call_args_list], [
            (homes.STATEMENT_TIMEOUT_SQL, ("2500",)), ("SELECT 1", ()),
            (homes.STATEMENT_TIMEOUT_SQL, ("250",)), ("SELECT 1", ()),
        ])

    def test_target_refusals_precede_store_calls(self) -> None:
        for rows, reason in (
            ([], "not-live"),
            ([replace(CANDIDATE, state="live", embedding_space="fictional-other")], "space-mismatch"),
            ([PREVIOUS, CANDIDATE], "candidate"),
        ):
            self.record.generation_rows = rows
            self.refusal(reason)
        self.build_store.assert_not_called()
        self.build_embedder.assert_not_called()

    def test_builder_and_record_failures_are_content_free(self) -> None:
        for builder, failure, reason in (
            (self.build_record, psycopg.OperationalError(TEXT), "database"),
            (self.build_store, dense.DenseFailure("store", error=TEXT), "store"),
            (self.build_embedder, ValueError(TEXT), "local"),
        ):
            builder.side_effect = failure
            self.refusal(reason)
            builder.side_effect = None
        with patch.object(self.record, "generations", side_effect=binding.BindingFailure("database", TEXT)):
            self.refusal("database")
        self.assertFalse(self.store.upserts)

    def test_bad_chunk_or_text_is_refused_before_any_write(self) -> None:
        original = self.chunks
        self.chunks = (replace(original[0], doc_id="wrong"),)
        self.refusal("invalid")
        self.chunks = original
        self.text = TEXT.lower()
        self.refusal("text-mismatch")
        self.build_store.assert_not_called()

    def test_record_and_lexical_reasons_stay_in_the_closed_vocabulary(self) -> None:
        for reason in ("missing-text", "count-mismatch"):
            with patch.object(self.record, "generations", side_effect=binding.BindingFailure(reason, TEXT)):
                self.refusal(reason)

    def test_embed_once_and_store_failure_keeps_the_embedding_count(self) -> None:
        with patch.object(self.embedder, "embed", side_effect=dense.DenseFailure("embed", error=TEXT)) as send:
            self.refusal("embed")
            send.assert_called_once()
        self.store.fail_upsert = 1
        counts = self.refusal("store")
        self.assertEqual((counts.embedded, counts.points), (len(set(SLICES)), 0))
        self.assertFalse(self.record.commits)

    def test_second_upsert_failure_preserves_the_first_acknowledgement_and_no_unwritten_pointer(self) -> None:
        self.store.fail_upsert = 2
        with patch.object(binding, "UPSERT_POINTS", 1):
            counts = self.refusal("store")
        self.assertEqual(counts.points, 1)
        self.assertFalse(self.record.commits)
        self.assertEqual(len(self.store.keyless_ids(NAME, DOC_ID)), 1)
        self.assertEqual(self.write(), homes.Counts(texts=2, held=1, embedded=1, points=1))
        self.assertEqual(len(self.record.ledger), len(set(SLICES)))

    def test_acknowledged_points_survive_a_failed_commit_and_are_repaired_without_embedding(self) -> None:
        with patch.object(self.record, "write_ledger", side_effect=binding.BindingFailure("database")):
            counts = self.refusal("database")
        self.assertEqual(counts.points, len(set(SLICES)))
        self.assertFalse(self.record.ledger)
        self.embedder.calls.clear()
        self.assertEqual(self.write(), homes.Counts(texts=counts.texts, held=counts.texts))
        self.assertFalse(self.embedder.calls)
        self.assertEqual(len(self.record.ledger), counts.texts)

    def test_listed_point_and_another_documents_live_ledger_point_hold_the_texts(self) -> None:
        first, _, last = self.chunks
        identifier = binding.home_point_id(DOC_ID, first.content_hash)
        self.store.rows[NAME, identifier] = dense.Point(identifier, (0.4, 0.5, 0.6), {"doc_id": DOC_ID})
        other_doc = hashlib.sha256(b"fictional other document").hexdigest()
        other = binding.home_point_id(other_doc, last.content_hash)
        self.store.rows[PREVIOUS.gen_id, other] = dense.Point(other, (0.7, 0.8, 0.9), {"doc_id": other_doc})
        self.record.homes[PREVIOUS.gen_id] = self.record.homes[NAME]
        key = (SPACE, last.content_hash, header.BARE_HEADER_HASH)
        self.record.ledger[key] = dense.LedgerRow(*key[1:], PREVIOUS.gen_id, other)
        self.assertEqual(self.write(), homes.Counts(texts=2, held=2))
        self.assertEqual(self.store.retrievals, [(PREVIOUS.gen_id, (other,))])
        self.assertEqual(self.record.ledger[SPACE, first.content_hash, header.BARE_HEADER_HASH].point_id, identifier)
        self.assertEqual(self.record.ledger[key].point_id, other)
        self.assertFalse(self.embedder.calls)
        self.assertFalse(self.store.upserts)

    def test_changed_text_at_the_same_offsets_settles_before_deletion_and_rewrites(self) -> None:
        self.write()
        old = self.chunks[-1]
        old_id = binding.home_point_id(DOC_ID, old.content_hash)
        changed = SLICES[-1].upper()
        self.text = TEXT[:old.char_start] + changed
        new = replace(old, content_hash=hashlib.sha256(changed.encode()).hexdigest())
        self.chunks = (*self.chunks[:-1], new)
        self.events.clear()
        counts = self.write()
        self.assertEqual((counts.embedded, counts.held), (1, 1))
        self.assertLess(self.events.index("settle homes"), self.events.index("delete homes"))
        self.assertLess(self.events.index("delete homes"), self.events.index("upsert"))
        self.assertNotIn((NAME, old_id), self.store.rows)
        self.assertNotIn((SPACE, old.content_hash, header.BARE_HEADER_HASH), self.record.ledger)
        self.assertIn((NAME, binding.home_point_id(DOC_ID, new.content_hash)), self.store.rows)

    def test_dead_ledger_point_moves_to_the_acknowledged_home(self) -> None:
        first = self.chunks[0]
        key = (SPACE, first.content_hash, header.BARE_HEADER_HASH)
        self.record.ledger[key] = dense.LedgerRow(*key[1:], NAME, binding.point_id(first.chunk_id, "fictional"))
        self.write()
        row = self.record.ledger[key]
        self.assertEqual(row.point_id, binding.home_point_id(DOC_ID, first.content_hash))
        self.assertEqual(self.record.commits[0][1], (row,))

    def test_all_requests_are_packed_before_any_embedding(self) -> None:
        self.chunks = (*self.chunks[:-1], replace(self.chunks[-1], token_count=dense.EMBED_TEXT_TOKEN_CAP + 1))
        self.refusal("chunk-too-long")
        self.assertFalse(self.embedder.calls)
        self.assertFalse(self.store.upserts)

    def test_cutoff_between_requests_keeps_the_acknowledged_batch(self) -> None:
        commit = self.record.write_ledger

        def expire(inserts: Sequence[dense.LedgerRow], rehomes: Sequence[dense.LedgerRow]) -> None:
            commit(inserts, rehomes)
            self.now = self.cutoff

        with patch.object(dense, "EMBED_BATCH_TEXTS", 1), patch.object(self.record, "write_ledger", side_effect=expire):
            counts = self.refusal("deadline")
        self.assertEqual((counts.embedded, counts.points), (1, 1))
        self.assertEqual(len(self.record.ledger), 1)
        self.assertEqual(self.embedder.calls, [(SLICES[0],)])

    def test_finish_starts_at_cutoff_and_exit_joins_before_closing_clients(self) -> None:
        in_call, release, returned = threading.Event(), threading.Event(), threading.Event()

        def blocked(texts: Sequence[str]) -> dense.EmbedReply:
            in_call.set()
            release.wait(5)
            returned.set()
            return dense.EmbedReply(tuple((0.1, 0.2, 0.3) for _ in texts), len(texts))

        def wait(done: threading.Event, seconds: float) -> bool:
            if not in_call.wait(2):
                raise RuntimeError
            self.now = self.cutoff
            return False

        self.wait = wait
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store,
                              embedder=self.build_embedder, wait=self.wait)
        closed: list[bool] = []
        with (
            patch.object(self.embedder, "embed", side_effect=blocked),
            patch.object(self.record, "close", side_effect=lambda: closed.append(returned.is_set())),
            patch.object(self.store, "close", side_effect=lambda: closed.append(returned.is_set())),
            patch.object(self.embedder, "close", side_effect=lambda: closed.append(returned.is_set())),
            self.assertLogs(homes.logger, "INFO") as logs,
        ):
            with factory(DOC_ID, JOB_ID, self.chunks, TEXT, self.cutoff + homes.FINISH_SHARE_SECONDS, self.clock) as answer:
                release.set()
                self.assertEqual((answer.counts.reason, answer.counts.seconds), ("deadline", self.cutoff - 10.0))
                self.assertFalse(closed)
            self.assertEqual(len(logs.output), 1)
        self.assertEqual(closed, [True, True, True])
        self.assertFalse(self.store.upserts)
        self.assertFalse(self.record.commits)

    def test_standalone_drop_settles_only_listed_live_pairs_before_deleting(self) -> None:
        self.write()
        self.record.generation_rows.append(replace(PREVIOUS, state="retired"))
        identifier = next(iter(self.store.keyless_ids(NAME, DOC_ID)))
        self.store.rows[PREVIOUS.gen_id, identifier] = self.store.rows[NAME, identifier]
        other = replace(next(iter(self.record.ledger.values())), gen_id=PREVIOUS.gen_id, point_id=identifier)
        other_key = ("fictional-old-space", other.content_hash, other.header_hash)
        self.record.ledger[other_key] = other
        self.events.clear()
        self.build_record.reset_mock()
        self.build_store.reset_mock()
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store)
        self.assertTrue(factory.drop(DOC_ID))
        self.assertEqual(self.events, ["generations", "list homes", "settle homes", "delete homes"])
        self.assertEqual(self.record.ledger, {other_key: other})
        self.assertIn((PREVIOUS.gen_id, identifier), self.store.rows)
        self.assertFalse(self.store.keyless_ids(NAME, DOC_ID))
        self.build_record.assert_called_once_with(None, connect=psycopg.connect, worker_settings=self.configuration)
        self.build_store.assert_called_once_with(self.configuration)
        self.assertTrue(factory.drop(DOC_ID))

    def test_drop_logs_one_safe_failure_and_keeps_points_if_settlement_fails(self) -> None:
        self.write()
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store)
        with (
            patch.object(self.record, "settle_homes", side_effect=binding.BindingFailure("database", TEXT)),
            self.assertLogs(homes.logger, "INFO") as logs,
        ):
            self.assertFalse(factory.drop(DOC_ID))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("reason=database", logs.output[0])
        self.assertNotIn(SLICES[0], repr(logs.output))
        self.assertNotIn(self.chunks[0].content_hash, repr(logs.output))
        self.assertNotIn("delete homes", self.events)
        self.assertTrue(self.record.ledger)
        self.assertTrue(self.store.keyless_ids(NAME, DOC_ID))

    def test_cutoff_before_store_start_leaves_no_cleanup_to_run(self) -> None:
        self.now = self.cutoff
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store)
        with (
            self.assertLogs(homes.logger, "INFO") as logs,
            factory(DOC_ID, JOB_ID, self.chunks, TEXT, self.cutoff + homes.FINISH_SHARE_SECONDS, self.clock) as written,
        ):
            self.assertFalse(written.drop())
            self.assertNotIn(SLICES[0], repr(written))
        self.assertEqual(len(logs.output), 1)
        self.build_store.assert_not_called()
        self.build_record.assert_not_called()

    def test_store_built_after_the_cutoff_is_still_dropped(self) -> None:
        building, release = threading.Event(), threading.Event()
        store = self.store

        def late(*args: object, **kwargs: object) -> object:
            building.set()
            release.wait(5)
            return store

        def wait(done: threading.Event, seconds: float) -> bool:
            if not building.wait(2):
                raise RuntimeError
            self.now = self.cutoff
            return False

        self.build_store.side_effect = late
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store, wait=wait)
        with (
            self.assertLogs(homes.logger, "INFO"),
            patch.object(factory, "drop", return_value=True) as dropped,
            factory(DOC_ID, JOB_ID, self.chunks, TEXT, self.cutoff + homes.FINISH_SHARE_SECONDS, self.clock) as written,
        ):
            self.assertEqual(written.counts.reason, "deadline")
            release.set()
            self.assertTrue(written.drop())
            dropped.assert_called_once_with(DOC_ID)

    def test_drop_refuses_to_treat_a_candidate_as_live(self) -> None:
        self.record.generation_rows = [PREVIOUS, CANDIDATE]
        factory = homes.Homes(self.configuration, record=self.build_record, store=self.build_store)
        with self.assertLogs(homes.logger, "INFO") as logs:
            self.assertFalse(factory.drop(DOC_ID))
        self.assertEqual(len(logs.output), 1)
        self.build_store.assert_not_called()

    def test_drop_never_applies_the_writers_statement_bound(self) -> None:
        connection = MagicMock()
        record = homes._BoundedRecord(None, worker_settings=self.configuration)
        record._connection = connection
        record._run((("SELECT 1", ()),))
        connection.cursor.return_value.__enter__.return_value.execute.assert_called_once_with("SELECT 1", ())

    def test_cancellation_propagates(self) -> None:
        with patch.object(self.record, "generations", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.write()
