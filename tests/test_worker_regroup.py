"""One matter's near-duplicate names."""

import hashlib
import itertools
import tempfile
import unittest
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import astuple, replace
from pathlib import Path
from unittest.mock import patch

import httpx
import psycopg
from test_worker_binding import (
    CANDIDATE,
    DIGEST,
    DOC_ID,
    JOB_ID,
    NAME,
    OTHER,
    PREVIOUS,
    SLICES,
    SPACE,
    TENANT,
    TEXT,
    chunks_for,
)
from test_worker_caselaw import _CapturedConnection
from test_worker_lexical import configuration

from gideon.host import cas
from gideon.worker import binding, chunker, dense, dupes, lexical, regroup


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def names(tenant: str, texts: tuple[str, ...]) -> dict[str, str]:
    signatures = {digest(text): dupes.signature(text) for text in texts}
    with tempfile.TemporaryDirectory() as directory:
        store = dupes.FileSignatures()
        store.open(Path(directory) / "invented.sigs", len(signatures))
        try:
            for index, sig in enumerate(signatures.values()):
                store.put(index, sig)
            return regroup.cluster_names(tenant, {key: i for i, key in enumerate(signatures)}, store)
        finally:
            store.close(remove=True)


class Grouping(unittest.TestCase):
    """Each matter has its own near-copy components, named privately to it."""

    def test_redated_form_groups_in_each_matter_and_lookalike_keeps_its_hash(self) -> None:
        form = "Inspection of the imaginary orchard on {}. " + " ".join(
            f"Tree {index} bore purple pears beside the winding path." for index in range(60)
        )
        original, copy = form.format("Monday"), form.format("Tuesday")
        other = form.format("Monday").replace("purple pears", "silver apples")
        smallest = min(digest(original), digest(copy))
        for tenant in ("orchard", "garden"):
            with self.subTest(tenant=tenant):
                group = digest(f"{tenant}\n{smallest}")
                self.assertEqual(names(tenant, (original, copy, other, original)), {
                    digest(original): group, digest(copy): group, digest(other): digest(other),
                })

    def test_removing_the_smallest_hash_renames_the_remaining_pair(self) -> None:
        texts = sorted(("Purple pears", "PURPLE PEARS", "purple   pears"), key=digest)
        before = names("orchard", tuple(texts))
        after = names("orchard", tuple(texts[1:]))
        self.assertEqual(before, dict.fromkeys(map(digest, texts), digest(f"orchard\n{digest(texts[0])}")))
        self.assertEqual(after, dict.fromkeys(map(digest, texts[1:]), digest(f"orchard\n{digest(texts[1])}")))
        self.assertEqual(names("orchard", (texts[2],)), {digest(texts[2]): digest(texts[2])})
        self.assertEqual(names("orchard", ()), {})

    def test_bucket_first_member_is_independent_of_arrival_order(self) -> None:
        report = " ".join(f"fable{i}" for i in range(64))
        copy = report.replace("fable30", "owl")
        outsider = copy.replace("fable31", "rose")
        first, second, third = map(dupes.signature, (report, copy, outsider))
        self.assertGreaterEqual(dupes.agreement(first, second), dupes.AGREEMENT_SLOTS)
        self.assertLess(dupes.agreement(first, third), dupes.AGREEMENT_SLOTS)
        self.assertLess(dupes.agreement(second, third), dupes.AGREEMENT_SLOTS)
        shared = [band for band in range(dupes.LSH_BANDS) if dupes.band_key(first, band) == dupes.band_key(second, band)]
        self.assertTrue(shared)
        for band in shared:
            self.assertEqual(dupes.band_key(first, band), dupes.band_key(third, band))
        self.assertLess(digest(outsider), min(digest(report), digest(copy)))
        # The outsider leads every shared bucket, so the pair never gets compared.
        for order in itertools.permutations((report, copy, outsider)):
            with self.subTest(order=order):
                self.assertEqual(names("orchard", order), {digest(text): digest(text) for text in order})


class FakeRecord:
    def __init__(self, rows: list[tuple[str, chunker.NewChunk]]) -> None:
        self.rows = rows
        self.generation_rows: tuple[binding.Generation, ...] = (replace(CANDIDATE, state="live"),)
        self.reads: list[str] = []

    def generations(self) -> tuple[binding.Generation, ...]:
        return self.generation_rows

    def indexed_chunks(self, kb_id: str) -> list[tuple[str, chunker.NewChunk]]:
        self.reads.append(kb_id)
        return self.rows

    def close(self) -> None:
        pass


class FakeStore:
    """Retain acknowledged updates across attempts, including a partially applied bulk request."""

    def __init__(self, points: Sequence[lexical.MatterPoint]) -> None:
        self.rows = {point.point_id: point for point in points}
        self.probes: list[tuple[str, Mapping[str, str]]] = []
        self.scans: list[tuple[str, str]] = []
        self.writes: list[tuple[str, tuple[str, ...], str]] = []
        self.refreshes: list[str] = []
        self.throttled = False

    def count(self, name: str, terms: Mapping[str, str]) -> int:
        self.probes.append((name, terms))
        return len(self.rows)

    def matter_points(self, name: str, kb_id: str, size: int) -> Iterator[lexical.MatterPoint]:
        self.scans.append((name, kb_id))
        yield from self.rows.values()

    def set_payload(self, name: str, ids: Sequence[str], payload: Mapping[str, str | bool]) -> None:
        cluster = payload["dupe_cluster"]
        if set(payload) != {"dupe_cluster"} or not isinstance(cluster, str):
            raise AssertionError("expected one cluster name")
        self.writes.append((name, tuple(ids), cluster))
        for key in ids:
            self.rows[key] = replace(self.rows[key], dupe_cluster=cluster)

    def set_cluster(self, name: str, ids: Sequence[str], cluster: str) -> int:
        if self.throttled:
            self.set_payload(name, ids[:1], {"dupe_cluster": cluster})
            raise lexical.LexicalFailure("store", error="BulkRetriesExhausted", kind="busy")
        self.set_payload(name, ids, {"dupe_cluster": cluster})
        return len(ids)

    def refresh_index(self, name: str) -> None:
        self.refreshes.append(name)

    def close(self) -> None:
        pass


class RegroupJob(unittest.TestCase):
    """A fresh pass levels a tenant even after a previous attempt wrote only part of it."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.work = root / "work"
        self.work.mkdir()
        password = root / "password"
        password.write_text("fictitious-password")
        self.configuration = replace(configuration(password), upload_store_root=root / "cas", embed_space=SPACE)
        self.original = chunks_for()
        self.record = FakeRecord([(DIGEST, chunk) for chunk in self.original])
        copy = SLICES[0].lower()
        self.copy = replace(self.original[0], doc_id=digest("invented copy"), chunk_id=digest("copy chunk"),
                            content_hash=digest(copy))
        self.record.rows.append((digest(copy), self.copy))
        self.group = digest(f"{TENANT}\n{min(self.copy.content_hash, self.original[0].content_hash)}")
        for text in (TEXT, copy):
            path = cas.object_path(digest(text), self.configuration.upload_store_root)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.path = cas.object_path(DIGEST, self.configuration.upload_store_root)
        self.vectors = FakeStore(self.points(True))
        self.lexical = FakeStore(self.points(False))

    def points(self, vector: bool) -> list[lexical.MatterPoint]:
        identify = binding.point_id if vector else binding.point_key
        return [lexical.MatterPoint(identify(chunk.chunk_id, TENANT), chunk.chunk_id, chunk.doc_id, TENANT, chunk.content_hash)
                for _, chunk in self.record.rows]

    def run_job(self, tenant: str = TENANT) -> regroup.RegroupCounts:
        try:
            return regroup.regroup(self.configuration, tenant, JOB_ID, self.record, self.vectors, self.lexical, work_root=self.work)
        finally:
            self.assertEqual(list(self.work.iterdir()), [])

    def refused(self, reason: str, *, transient: bool = False, tenant: str = TENANT) -> None:
        with self.assertLogs(regroup.logger.name, "INFO") as logs, self.assertRaises(regroup.RegroupFailure) as raised:
            self.run_job(tenant)
        self.assertIs(type(raised.exception), regroup.TransientRegroupFailure if transient else regroup.RegroupFailure)
        self.assertEqual((raised.exception.reason, str(raised.exception)), (reason, reason))
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"reason={reason}", logs.output[0])
        for secret in (SLICES[0], DOC_ID, DIGEST, self.group, "FICTITIOUS_PRIVATE_DETAIL", str(self.work)):
            self.assertNotIn(secret, logs.output[0])

    def test_only_differences_in_the_snapshot_are_written_and_a_rerun_is_idle(self) -> None:
        for store, identify in ((self.vectors, binding.point_id), (self.lexical, binding.point_key)):
            key = next(iter(store.rows))
            store.rows[key] = replace(store.rows[key], dupe_cluster=self.group)
            outside = identify("outside", TENANT)
            store.rows[outside] = lexical.MatterPoint(outside, "outside", "other", TENANT, "old")
        with patch.object(lexical, "canonical_text", wraps=lexical.canonical_text) as read, self.assertLogs(
            regroup.logger.name, "INFO",
        ) as logs:
            counts = self.run_job()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(counts, regroup.RegroupCounts(2, 4, 3, 1, 3, 2, 2))
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"job_id={JOB_ID} kb_id={TENANT} documents=2 chunks=4 texts=3 groups=1 grouped_chunks=3", logs.output[0])
        for secret in (SLICES[0], DOC_ID, DIGEST, self.group, str(self.work)):
            self.assertNotIn(secret, logs.output[0])
        self.assertEqual(self.record.reads, [TENANT])
        for store, identify in ((self.vectors, binding.point_id), (self.lexical, binding.point_key)):
            self.assertEqual(store.probes, [(NAME, {"kb_id": TENANT})])
            self.assertEqual(store.scans, [(NAME, TENANT)])
            self.assertEqual(store.writes, [(NAME, (identify(self.original[1].chunk_id, TENANT),
                                                     identify(self.copy.chunk_id, TENANT)), self.group)])
            self.assertEqual(store.rows[identify("outside", TENANT)].dupe_cluster, "old")
        self.assertEqual(self.lexical.refreshes, [NAME])
        again = self.run_job()
        self.assertEqual((again.dense, again.lexical), (0, 0))
        self.assertEqual(self.lexical.refreshes, [NAME])

    def test_last_removal_and_single_text_restore(self) -> None:
        self.run_job()
        self.record.rows.pop()
        counts = self.run_job()
        self.assertEqual((counts.groups, counts.grouped_chunks, counts.dense, counts.lexical), (0, 0, 2, 2))
        for store in (self.vectors, self.lexical):
            self.assertEqual(next(iter(store.rows.values())).dupe_cluster, self.original[0].content_hash)
        self.record.rows.clear()
        self.assertEqual(self.run_job(), regroup.RegroupCounts())

    def test_one_name_crosses_the_write_bound_and_gets_one_plain_refresh(self) -> None:
        requests: list[tuple[str, str]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            return httpx.Response(200, json={"_shards": {"failed": 0}})

        client = lexical.HttpxStore(self.configuration, transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        with patch.object(regroup, "BATCH_SIZE", 2), patch.object(self.lexical, "refresh_index", client.refresh_index):
            self.run_job()
        for store in (self.vectors, self.lexical):
            self.assertEqual([(len(ids), cluster) for _, ids, cluster in store.writes], [(2, self.group), (1, self.group)])
        self.assertEqual(requests, [("POST", f"/{NAME}/_refresh")])

    def test_foreign_tenant_and_wrong_serving_id_are_refused_in_each_store(self) -> None:
        for store in (self.vectors, self.lexical):
            key = next(iter(store.rows))
            point = store.rows[key]
            for invalid in (replace(point, kb_id=OTHER), replace(point, point_id="foreign-id")):
                with self.subTest(point=invalid):
                    store.rows[key] = invalid
                    self.refused("store")
                    self.assertFalse(store.writes)
                    store.rows[key] = point

    def test_failed_alias_switch_levels_the_live_release_by_name(self) -> None:
        self.record.generation_rows = (replace(PREVIOUS, state="built"), replace(CANDIDATE, state="live"))
        self.check_release_writes()

    def test_built_release_is_grouped_while_the_previous_layout_is_live(self) -> None:
        self.record.generation_rows = (PREVIOUS, replace(CANDIDATE, state="built"))
        self.check_release_writes()

    def check_release_writes(self) -> None:
        self.run_job()
        self.assertEqual(self.record.reads, [TENANT])
        for store in (self.vectors, self.lexical):
            self.assertEqual(store.probes, [(NAME, {"kb_id": TENANT})])
            self.assertEqual(store.scans, [(NAME, TENANT)])
            self.assertEqual([(name, cluster) for name, _, cluster in store.writes], [(NAME, self.group)])
        self.assertEqual(self.lexical.refreshes, [NAME])

    def test_built_release_without_a_live_row_refuses_before_probing(self) -> None:
        self.record.generation_rows = (replace(CANDIDATE, state="built"),)
        self.refused("not-live")
        self.assertFalse(self.record.reads)
        self.assertFalse(self.vectors.probes)
        self.assertFalse(self.lexical.probes)

    def test_arguments_generation_and_unavailable_record(self) -> None:
        with patch.object(self.record, "generations") as generations:
            self.refused("invalid", tenant="FICTITIOUS_PRIVATE_DETAIL\n")
            generations.assert_not_called()
        self.record.generation_rows = (PREVIOUS,)
        self.refused("not-live")
        self.record.generation_rows = (binding.Generation(NAME, "fictitious-other-space", "live"),)
        self.refused("space-mismatch")
        with patch.object(self.record, "generations", side_effect=binding.BindingFailure("database")):
            self.refused("database")
        self.configuration = replace(self.configuration, embed_space=None)
        self.refused("local")
        self.assertFalse(self.record.reads)
        self.assertFalse(self.vectors.probes)

    def test_missing_object_corruption_and_wrong_span_hash_remove_the_sketch(self) -> None:
        self.path.unlink()
        self.refused("missing-text")
        self.path.write_text("FICTITIOUS_PRIVATE_DETAIL")
        self.refused("text-mismatch")
        self.path.write_text(TEXT)
        self.record.rows[1] = (DIGEST, replace(self.original[1], content_hash=digest("wrong span")))
        self.refused("text-mismatch")
        self.assertFalse(self.vectors.scans)
        self.assertFalse(self.lexical.scans)

    def test_signature_work_file_is_named_by_job_and_removed_on_a_local_failure(self) -> None:
        def fail(text: str) -> bytes:
            self.assertEqual(list(self.work.iterdir()), [self.work / f"regroup-{JOB_ID}.sigs"])
            raise OSError("FICTITIOUS_PRIVATE_DETAIL")

        with patch.object(dupes, "signature", side_effect=fail):
            self.refused("local")

    def test_each_store_is_probed_before_reading_the_record_spans_or_text(self) -> None:
        self.path.unlink()
        for store, failure in ((self.vectors, dense.DenseFailure("store", kind="transport")),
                               (self.lexical, lexical.LexicalFailure("store", kind="timeout"))):
            with self.subTest(failure=failure.kind), patch.object(store, "count", side_effect=failure):
                self.refused("store", transient=True)
            self.assertFalse(self.record.reads)

    def test_vector_success_then_lexical_outage_and_busy_probe_level_after_recovery(self) -> None:
        with patch.object(self.lexical, "set_cluster", side_effect=lexical.LexicalFailure("store", kind="transport")):
            self.refused("store", transient=True)
        self.assertEqual(len(self.vectors.writes), 1)
        self.assertFalse(self.lexical.writes)

        def unavailable(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, f"/{NAME}/_count")
            return httpx.Response(503)

        waits: list[float] = []
        client = lexical.HttpxStore(self.configuration, transport=httpx.MockTransport(unavailable), sleep=waits.append)
        self.addCleanup(client.close)
        with patch.object(self.lexical, "count", client.count):
            self.refused("store", transient=True)
        self.assertEqual(waits, list(lexical.RETRY_WAITS))
        self.assertEqual(self.record.reads, [TENANT])
        counts = self.run_job()
        self.assertEqual((counts.dense, counts.lexical), (0, 3))
        self.assertEqual(len(self.vectors.writes), 1)
        self.assertEqual(self.lexical.refreshes, [NAME])
        self.assertEqual([p.dupe_cluster for p in self.vectors.rows.values()], [p.dupe_cluster for p in self.lexical.rows.values()])

    def test_exhausted_bulk_throttling_leaves_only_unwritten_ids_for_the_next_run(self) -> None:
        self.lexical.throttled = True
        self.refused("store", transient=True)
        self.lexical.throttled = False
        counts = self.run_job()
        self.assertEqual((counts.dense, counts.lexical), (0, 2))
        self.assertEqual(self.lexical.refreshes, [NAME])
        self.assertEqual([p.dupe_cluster for p in self.vectors.rows.values()], [p.dupe_cluster for p in self.lexical.rows.values()])
        self.assertEqual([len(ids) for _, ids, _ in self.lexical.writes], [1, 2])

    def test_rejected_request_and_item_are_terminal(self) -> None:
        with patch.object(self.vectors, "set_payload", side_effect=dense.DenseFailure("store", error="HttpStatus4xx", kind="rejected")):
            self.refused("store")
        with patch.object(self.lexical, "set_cluster", side_effect=lexical.LexicalFailure("store", error="BulkItemError", kind="rejected")):
            self.refused("store")
        self.assertFalse(self.lexical.refreshes)

    def test_record_reads_generation_states_and_one_tenant_snapshot(self) -> None:
        connection = _CapturedConnection()
        record = regroup.PsycopgRegroupRecord(connect=lambda **kwargs: connection, worker_settings=self.configuration)
        self.addCleanup(record.close)
        connection.rows = [(PREVIOUS.gen_id, SPACE, "live"), (NAME, SPACE, "built")]
        self.assertEqual(record.generations(), (PREVIOUS, replace(CANDIDATE, state="built")))
        connection.rows = [(key, *astuple(chunk)) for key, chunk in self.record.rows]
        self.assertEqual(record.indexed_chunks(TENANT), tuple(self.record.rows))
        self.assertEqual(len(connection.statements), 2)
        query, arguments = connection.statements[-1]
        self.assertEqual(arguments, (TENANT,))
        self.assertIn("b.kb_id = %s", query)
        self.assertIn("b.state = 'indexed'", query)
        self.assertIn("ORDER BY c.doc_id", query)
        self.assertEqual(connection.commits, 2)

    def test_connection_outage_is_transient(self) -> None:
        def unavailable(**kwargs: object) -> None:
            raise psycopg.OperationalError("FICTITIOUS_PRIVATE_DETAIL")

        record = regroup.PsycopgRegroupRecord(connect=unavailable, worker_settings=self.configuration)
        with self.assertRaises(regroup.TransientRegroupFailure) as raised:
            record.generations()
        self.assertEqual(raised.exception.reason, "database")

    def test_a_lost_connection_mid_read_is_transient_and_a_refused_statement_is_not(self) -> None:
        class Cursor:
            def __init__(self, error: psycopg.Error) -> None:
                self.error = error

            def __enter__(self) -> "Cursor":
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def execute(self, statement: str, parameters: object) -> None:
                raise self.error

        class Connection:
            def __init__(self, error: psycopg.Error) -> None:
                self.error = error

            def cursor(self) -> Cursor:
                return Cursor(self.error)

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        for error, transient in ((psycopg.OperationalError("FICTITIOUS_PRIVATE_DETAIL"), True),
                                 (psycopg.errors.UndefinedTable("FICTITIOUS_PRIVATE_DETAIL"), False)):
            with self.subTest(error=type(error).__name__):
                record = regroup.PsycopgRegroupRecord(
                    connect=lambda error=error, **kwargs: Connection(error), worker_settings=self.configuration,
                )
                with self.assertRaises((binding.BindingFailure, regroup.TransientRegroupFailure)) as raised:
                    record.indexed_chunks(TENANT)
                self.assertEqual(isinstance(raised.exception, regroup.TransientRegroupFailure), transient)
                self.assertEqual(regroup.failure_of(raised.exception).reason, "database")
                self.assertNotIn("FICTITIOUS_PRIVATE_DETAIL", repr(raised.exception))
