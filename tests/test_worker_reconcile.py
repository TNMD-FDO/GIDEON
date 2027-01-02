"""Frontend membership changes and the bindings a worker may correct."""

import tempfile
import unittest
from collections.abc import Sequence, Set
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg
import psycopg.errors
from test_worker_caselaw import _CapturedConnection
from test_worker_lexical import configuration

from gideon.host import owuitables
from gideon.worker import binding, reconcile, room, settings

KB = "fictional-matter"
FILE = "fictional-file-a"
OTHER_FILE = "fictional-file-b"
DOC = "a" * 64
OTHER_DOC = "b" * 64
ADDER = "fictional-adder"
OWNER = "fictional-owner"
MEMBERSHIP = (KB, FILE, ADDER, 10)
DOCUMENTS = {FILE: DOC, OTHER_FILE: DOC}
PENDING, INDEXED, REMOVING = binding.BINDING_STATES
LEARNED = reconcile.Binding(KB, DOC, INDEXED, True, True)
IMPORTED = replace(LEARNED, learned=False)
MEMBER = replace(IMPORTED, own=False)


def snapshot(
    *memberships: tuple[str, str, str, int], tenants: tuple[str, ...] = (KB,),
    claims: tuple[tuple[str, str], ...] = (),
) -> owuitables.Snapshot:
    files = {row[1] for row in memberships} | {file_id for _, file_id in claims}
    return owuitables.build_snapshot(
        [(tenant, OWNER, 1) for tenant in tenants], memberships,
        [(file_id, OWNER) for file_id in files], [], claims,
    )


class FrontendConnection(_CapturedConnection):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.results: dict[str, list[tuple[object, ...]]] = {
            owuitables.STATEMENTS["public.knowledge"]: [(KB, OWNER, 1)],
            owuitables.STATEMENTS["public.knowledge_file"]: [MEMBERSHIP],
            owuitables.STATEMENTS["public.file"]: [(FILE, OWNER), (OTHER_FILE, OWNER)],
            owuitables.CLAIMS_STATEMENT: [(KB, OTHER_FILE)],
        }

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.results[self.statements[-1][0]]

    def commit(self) -> None:
        super().commit()
        self.events.append("commit")

    def close(self) -> None:
        super().close()
        self.events.append("close")


class FrontendAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "reader-password"
        password.write_text("fictional-password", encoding="utf-8")
        self.configuration = replace(
            configuration(password), reader_database_host="frontend.example.test",
            reader_database_port=6544, reader_database_name="fictional-frontend",
            reader_database_role="fictional-reader", reader_password_file=password,
        )
        self.connection = FrontendConnection()
        self.connect = Mock(return_value=self.connection)
        self.reader = reconcile.PsycopgFrontendReader(self.configuration, connect=self.connect)
        self.addCleanup(self.reader.close)

    def test_one_read_only_snapshot_commits_before_close_and_skips_chat(self) -> None:
        self.assertEqual(self.reader.read(), snapshot(MEMBERSHIP, claims=((KB, OTHER_FILE),)))
        self.connect.assert_called_once_with(
            **settings.reader_connection_kwargs(self.configuration),
            connect_timeout=reconcile.CONNECT_TIMEOUT, autocommit=False,
        )
        self.assertGreater(reconcile.CONNECT_TIMEOUT, 0)
        self.assertEqual(self.connection.statements, [
            ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY", ()),
            (owuitables.STATEMENTS["public.knowledge"], ()),
            (owuitables.STATEMENTS["public.knowledge_file"], ()),
            (owuitables.STATEMENTS["public.file"], ()),
            (owuitables.CLAIMS_STATEMENT, ()),
        ])
        self.assertEqual(self.connection.events, ["commit", "close"])

    def test_failed_claim_query_discards_the_three_table_reads(self) -> None:
        with patch.object(self.connection, "fetchall", side_effect=[
            [], [], [], psycopg.OperationalError("private claim detail"),
        ]), self.assertRaises(reconcile.ReconcileFailure) as caught:
            self.reader.read()
        self.assertEqual(self.connection.statements[-1], (owuitables.CLAIMS_STATEMENT, ()))
        self.assertEqual(self.connection.events, ["close"])
        self.assertEqual((caught.exception.reason, caught.exception.error), ("frontend", "OperationalError"))
        self.assertNotIn("private", repr(caught.exception))

    def test_read_failures_expose_only_the_class_and_release_the_connection(self) -> None:
        for point in ("connect", "execute", "commit", "close"):
            with self.subTest(point=point):
                connection = FrontendConnection()
                connect = Mock(return_value=connection)
                if point == "connect":
                    connect.side_effect = psycopg.OperationalError("private frontend detail")
                else:
                    setattr(connection, f"fail_{point}", True)
                reader = reconcile.PsycopgFrontendReader(self.configuration, connect=connect)
                with self.assertRaises(reconcile.ReconcileFailure) as caught:
                    reader.read()
                failure = caught.exception
                self.assertEqual((failure.reason, failure.error), ("frontend", psycopg.OperationalError.__name__))
                self.assertEqual(str(failure), failure.reason)
                self.assertNotIn("private", repr(failure))
                self.assertTrue(failure.__suppress_context__)
                connect.assert_called_once()
                if point in ("execute", "commit"):
                    self.assertEqual(connection.events, ["close"])


class RecordAdapter(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        password = Path(temporary.name) / "password"
        password.write_text("fictional-password", encoding="utf-8")
        self.connection = _CapturedConnection()
        self.record = reconcile.PsycopgReconcileRecord(
            connect=lambda **kwargs: self.connection, worker_settings=configuration(password),
        )
        self.addCleanup(self.record.close)

    def test_reads_non_session_bindings_recorded_files_and_live_binding_jobs(self) -> None:
        self.connection.rows = [(KB, DOC, INDEXED, True, True), (KB, OTHER_DOC, PENDING, False, False)]
        self.assertEqual(self.record.bindings(), (LEARNED, replace(MEMBER, doc_id=OTHER_DOC, state=PENDING)))
        self.connection.rows = [(FILE, DOC), (OTHER_FILE, DOC)]
        self.assertEqual(self.record.documents((FILE, OTHER_FILE)), DOCUMENTS)
        jobs = {(binding.BIND_TASK, KB, DOC), (binding.UNBIND_TASK, KB, OTHER_DOC)}
        self.connection.rows = list(jobs)
        self.assertEqual(self.record.live_jobs(), jobs)
        self.assertEqual(self.connection.statements, [
            (reconcile.BINDINGS_SQL, ()),
            (reconcile.FILES_SQL, ([FILE, OTHER_FILE],)),
            (reconcile.LIVE_JOBS_SQL, (binding.BINDING_QUEUE, binding.DROP_HOMES_TASK)),
        ])
        self.assertIn("SELECT kb_id, doc_id, state, learned, own FROM", reconcile.BINDINGS_SQL)
        self.assertIn("NOT starts_with(kb_id, 'session:')", reconcile.BINDINGS_SQL)
        self.assertIn("file_id = ANY(%s)", reconcile.FILES_SQL)
        self.assertIn("status IN ('todo', 'doing')", reconcile.LIVE_JOBS_SQL)
        self.assertIn("args->>'kb_id', args->>'doc_id'", reconcile.LIVE_JOBS_SQL)
        # A queued home drop carries no tenant, so the read leaves its task out.
        self.assertIn("task_name <> %s", reconcile.LIVE_JOBS_SQL)
        self.assertEqual(self.connection.commits, 3)

    def test_binding_holds_require_boolean_marks(self) -> None:
        for marks in ((False,), (0, True), (False, 1)):
            with self.subTest(marks=marks), self.assertRaises(reconcile.ReconcileFailure):
                self.connection.rows = [(KB, DOC, INDEXED, *marks)]
                self.record.bindings()

    def test_member_reads_cover_all_tenants_and_only_their_owed_and_stuck_pairs(self) -> None:
        session = "session:fictional"
        pairs = [(KB, DOC), (session, OTHER_DOC)]
        for read, statement, rows in (
            (self.record.owed_containers, reconcile.OWED_CONTAINERS_SQL, pairs),
            (self.record.held_pending, reconcile.HELD_PENDING_SQL, pairs),
            (self.record.session_removing, reconcile.SESSION_REMOVING_SQL, pairs[1:]),
        ):
            with self.subTest(statement=statement):
                self.connection.rows = list(rows)
                self.assertEqual(read(), tuple(rows))
                self.assertEqual(self.connection.statements[-1], (statement, ()))
                for row in ((KB,), (KB, DOC, True), (None, DOC), (KB, 1)):
                    with self.subTest(row=row), self.assertRaises(reconcile.ReconcileFailure):
                        self.connection.rows = [row]
                        read()
        owed = reconcile.OWED_CONTAINERS_SQL
        self.assertIn(f"b.state <> '{REMOVING}' AND d.status = 'ready' AND EXISTS", owed)
        self.assertIn("FROM public.document_members AS m", owed)
        self.assertIn("child.doc_id = m.member AND child.status = 'ready'", owed)
        self.assertIn("LEFT JOIN public.kb_documents AS held ON held.kb_id = b.kb_id AND held.doc_id = m.member", owed)
        self.assertIn(f"m.container = b.doc_id AND (held.doc_id IS NULL OR held.state = '{REMOVING}')", owed)
        self.assertNotIn("session:", owed)
        self.assertNotIn("session:", reconcile.HELD_PENDING_SQL)
        self.assertIn(f"WHERE state = '{PENDING}' AND NOT own", reconcile.HELD_PENDING_SQL)
        self.assertIn(f"WHERE state = '{REMOVING}' AND starts_with(kb_id, 'session:')", reconcile.SESSION_REMOVING_SQL)

    def test_members_and_ask_commit_separately_and_check_their_answers(self) -> None:
        self.connection.rows = [(3, 2)]
        self.assertEqual(self.record.binding_members(KB, DOC), (3, 2))
        self.assertEqual(self.connection.statements, [(reconcile.MEMBERS_SQL, (KB, DOC))])
        self.assertEqual(self.connection.commits, 1)
        for answer in ("asked", "waiting", "absent", INDEXED, "not-live"):
            self.connection.rows = [(answer,)]
            self.assertEqual(self.record.binding_ask(KB, OTHER_DOC), answer)
            self.assertEqual(self.connection.statements[-1], (reconcile.ASK_SQL, (KB, OTHER_DOC)))
            self.assertEqual(self.connection.commits, len(self.connection.statements))
        malformed: tuple[list[tuple[object, ...]], ...] = (
            [], [(0,)], [(0, 1, 2)], [(0, 0), (0, 0)], [(True, 1)], [(0, False)], [(-1, 0)], [(0, -1)], [("0", 1)],
        )
        for rows in malformed:
            with self.subTest(rows=rows), self.assertRaises(reconcile.ReconcileFailure):
                self.connection.rows = rows
                self.record.binding_members(KB, DOC)
        for row in ((), (None,), (1,), ("asked", 2), ("fictional",)):
            with self.subTest(row=row), self.assertRaises(reconcile.ReconcileFailure):
                self.connection.rows = [row]
                self.record.binding_ask(KB, DOC)

    def test_each_correction_commits_alone_and_passes_the_function_answer(self) -> None:
        for answer in (PENDING, INDEXED, room.ROOM_REASON):
            with self.subTest(answer=answer):
                self.connection.rows = [(answer,)]
                self.assertEqual(self.record.binding_open(KB, DOC, ADDER, True), answer)
                self.assertEqual(self.connection.statements[-1], (reconcile.OPEN_SQL, (KB, DOC, ADDER, True)))
                self.assertEqual(self.connection.commits, len(self.connection.statements))
        for answer in (REMOVING, "absent", "held"):
            with self.subTest(answer=answer):
                self.connection.rows = [(answer,)]
                self.assertEqual(self.record.binding_close(KB, DOC), answer)
                self.assertEqual(self.connection.statements[-1], (reconcile.CLOSE_SQL, (KB, DOC, None)))
                self.assertEqual(self.connection.commits, len(self.connection.statements))

    def test_claims_keep_pairs_aligned_and_commit_empty_reads_too(self) -> None:
        pairs = {(KB, OTHER_FILE), ("fictional-second", FILE)}
        self.connection.rows = [(1, 1, 2)]
        self.assertEqual(self.record.record_claims(pairs, False), (1, 1, 2))
        statement, (tenants, files, complete) = self.connection.statements[0]
        self.assertEqual(statement, reconcile.CLAIMS_SQL)
        self.assertIn("SELECT kept, unrecorded, removed FROM public.matter_claims_record(", statement)
        expected = sorted(pairs)
        self.assertEqual(tenants, [kb_id for kb_id, _ in expected])
        self.assertEqual(files, [file_id for _, file_id in expected])
        self.assertIs(complete, False)
        self.connection.rows = [(0, 0, 1)]
        self.assertEqual(self.record.record_claims(set(), True), (0, 0, 1))
        self.assertEqual(self.connection.statements[1], (statement, ([], [], True)))
        self.assertEqual(self.connection.commits, 2)

    def test_invalid_claim_counts_fail_the_run(self) -> None:
        malformed: tuple[list[tuple[object, ...]], ...] = (
            [], [(0, 0)], [(0, 0, 0, 0)], [(0, 0, 0), (0, 0, 0)],
            [(-1, 0, 0)], [(0, -1, 0)], [(0, 0, -1)], [(True, 0, 0)], [(0, "0", 0)], [(0, 0, None)],
        )
        for rows in malformed:
            with self.subTest(rows=rows), self.assertRaises(reconcile.ReconcileFailure) as caught:
                self.connection.rows = rows
                self.record.record_claims(set(), True)
            self.assertEqual(caught.exception.reason, "database")

    def test_refusal_rolls_back_only_its_own_correction(self) -> None:
        with patch.object(self.connection, "execute", side_effect=psycopg.errors.RaiseException("private detail")):
            self.assertIsNone(self.record.binding_open(KB, DOC, ADDER, True))
            self.assertIsNone(self.record.binding_close(KB, DOC))
            self.assertIsNone(self.record.binding_members(KB, DOC))
            self.assertIsNone(self.record.binding_ask(KB, DOC))
            self.assertIsNone(self.record.record_claims({(KB, FILE)}, True))
        self.assertEqual(self.connection.rollbacks, 5)
        self.connection.rows = [(PENDING,)]
        self.assertEqual(self.record.binding_open(KB, OTHER_DOC, ADDER, True), PENDING)
        self.assertEqual(self.connection.commits, 1)

    def test_a_lost_connection_ends_the_run_instead_of_refusing_one_binding(self) -> None:
        self.connection.fail_execute = True
        for correct in (lambda: self.record.binding_open(KB, DOC, ADDER, True),
                        lambda: self.record.binding_close(KB, DOC), lambda: self.record.binding_members(KB, DOC),
                        lambda: self.record.binding_ask(KB, DOC), lambda: self.record.record_claims(set(), True)):
            with self.subTest(correct=correct), self.assertRaises(reconcile.ReconcileFailure) as caught:
                correct()
            self.assertEqual((caught.exception.reason, caught.exception.error), ("database", "OperationalError"))
            self.assertNotIn("private", str(caught.exception))

    def test_a_guarded_close_checks_the_locked_row_before_closing(self) -> None:
        for guard in reconcile.CLOSE_GUARDS:
            with self.subTest(guard=guard):
                self.connection.statements.clear()
                self.connection.rows = [(reconcile.CLOSE_CHANGED,)]
                self.assertEqual(self.record.binding_close(KB, DOC, guard), reconcile.CLOSE_CHANGED)
                self.assertEqual(self.connection.statements, [(reconcile.CLOSE_SQL, (KB, DOC, guard))])

    def test_a_failed_record_read_refuses_the_run(self) -> None:
        self.connection.fail_execute = True
        for read in (self.record.bindings, lambda: self.record.documents([FILE]), self.record.live_jobs,
                     self.record.owed_containers, self.record.held_pending, self.record.session_removing):
            with self.subTest(read=read), self.assertRaises(reconcile.ReconcileFailure) as caught:
                read()
            self.assertEqual(caught.exception.reason, "database")
            self.assertNotIn("private", str(caught.exception))
        self.assertEqual(self.connection.rollbacks, 6)
        self.assertEqual(self.connection.commits, 0)


class Planning(unittest.TestCase):
    def test_a_claim_neither_opens_a_binding_nor_keeps_one_alive(self) -> None:
        frontend = snapshot(claims=((KB, FILE),))
        for bindings in ((), (LEARNED,)):
            with self.subTest(bindings=bindings):
                self.assertEqual(
                    reconcile.plan(frontend, bindings, DOCUMENTS, set()),
                    reconcile.plan(snapshot(), bindings, DOCUMENTS, set()),
                )

    def test_membership_and_knowledge_base_changes(self) -> None:
        wanted = snapshot(MEMBERSHIP)
        empty = snapshot()
        deleted = snapshot(tenants=())
        standing = reconcile.Plan("complete", tenants=frozenset({KB}))
        present = replace(standing, wanted=frozenset({(KB, DOC)}))
        opening = replace(present, opens=((KB, DOC, ADDER),))
        deletion = reconcile.Plan("complete", deletions=((KB, DOC),))
        unchanged = reconcile.Plan("complete")
        cases = (
            ("add", wanted, (), opening),
            ("add own hold", wanted, (MEMBER,), opening),
            ("container holds member", empty, (MEMBER,), standing),
            ("remove", empty, (LEARNED,), replace(standing, removals=((KB, DOC),))),
            ("add again", wanted, (replace(LEARNED, state=REMOVING),), opening),
            ("delete", deleted, (LEARNED,), deletion),
            ("converged", wanted, (LEARNED,), present),
            ("import remains", empty, (IMPORTED,), standing),
            ("import goes with its tenant", deleted, (IMPORTED,), deletion),
            ("session", deleted, (replace(LEARNED, kb_id="session:fictional"),), unchanged),
            ("failed", None, (LEARNED,), reconcile.Plan("failed")),
        )
        for change, frontend, rows, expected in cases:
            with self.subTest(change=change):
                self.assertEqual(reconcile.plan(frontend, rows, DOCUMENTS, set()), expected)

    def test_only_memberships_with_a_tenant_file_and_recorded_document_open(self) -> None:
        valid = snapshot(MEMBERSHIP)
        for name, frontend, documents, unmatched in (
            ("unrecorded", valid, {}, 1),
            ("missing file", replace(valid, files=frozenset()), DOCUMENTS, 0),
            ("missing tenant", replace(valid, knowledge_bases=frozenset()), DOCUMENTS, 0),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    reconcile.plan(frontend, (), documents, set()),
                    reconcile.Plan(
                        "complete", unmatched=unmatched,
                        tenants=frozenset(tenant for tenant, _, _ in frontend.knowledge_bases),
                    ),
                )

    def test_partial_read_opens_valid_rows_and_blocks_both_kinds_of_close(self) -> None:
        frontend = owuitables.build_snapshot(
            [(KB, OWNER, 1), (None, OWNER, 2)], [MEMBERSHIP], [(FILE, OWNER)], [],
        )
        rows = (replace(LEARNED, doc_id=OTHER_DOC), replace(IMPORTED, kb_id="fictional-deleted"))
        self.assertEqual(
            reconcile.plan(frontend, rows, DOCUMENTS, set()),
            reconcile.Plan("partial", opens=((KB, DOC, ADDER),), dropped=1,
                           wanted=frozenset({(KB, DOC)}), tenants=frozenset({KB})),
        )

    def test_uploads_of_one_document_share_a_binding_until_the_last_membership_goes(self) -> None:
        # The lower file id has the lexically later adder.
        other = "fictional-aaa"
        for created_at, expected in ((9, other), (10, ADDER), (11, ADDER)):
            with self.subTest(created_at=created_at):
                second = (KB, OTHER_FILE, other, created_at)
                self.assertEqual(
                    reconcile.plan(snapshot(MEMBERSHIP, second), (), DOCUMENTS, set()),
                    reconcile.Plan("complete", opens=((KB, DOC, expected),),
                                   wanted=frozenset({(KB, DOC)}), tenants=frozenset({KB})),
                )
                self.assertEqual(
                    reconcile.plan(snapshot(second), (LEARNED,), DOCUMENTS, set()),
                    reconcile.Plan("complete", wanted=frozenset({(KB, DOC)}), tenants=frozenset({KB})),
                )


class RetryWaits(unittest.TestCase):
    def setUp(self) -> None:
        self.retries = reconcile.RetryStore()
        self.wanted = snapshot(MEMBERSHIP)
        self.unwanted = snapshot()
        self.pending = replace(LEARNED, state=PENDING)
        self.removing = replace(LEARNED, state=REMOVING)
        self.interval = reconcile.INTERVAL_SECONDS

    def compare(
        self, now: float, frontend: owuitables.Snapshot, rows: Sequence[reconcile.Binding],
        *jobs: tuple[str, str, str],
    ) -> reconcile.Plan:
        return self.retries.compare(frontend, rows, DOCUMENTS, set(jobs), now)

    def test_first_interval_then_doubling_up_to_the_cap(self) -> None:
        now = 0
        wait = self.interval
        rows = (self.pending,)
        self.assertFalse(self.compare(now, self.wanted, rows).retry_opens)
        for attempt in range(1, reconcile.RETRY_CAP_SECONDS.bit_length() + 2):
            with self.subTest(attempt=attempt, wait=wait):
                now += wait
                self.assertFalse(self.compare(now - 1, self.wanted, rows).retry_opens)
                due = self.compare(now, self.wanted, rows)
                self.assertEqual(due.retry_opens, ((KB, DOC, ADDER),))
                wait = min(wait * 2, reconcile.RETRY_CAP_SECONDS)
                self.assertEqual(due.waits[(binding.BIND_TASK, KB, DOC)].attempts, attempt)
                self.assertNotIn(KB, repr(due))
                self.assertNotIn(DOC, repr(due))
        self.assertEqual(wait, reconcile.RETRY_CAP_SECONDS)

    def test_live_jobs_block_both_operations_and_the_first_wait_starts_without_a_job(self) -> None:
        rows = (self.pending, replace(self.removing, doc_id=OTHER_DOC))
        jobs = ((binding.BIND_TASK, KB, DOC), (binding.UNBIND_TASK, KB, OTHER_DOC))
        for now in (0, self.interval, 2 * self.interval):
            with self.subTest(now=now):
                busy = self.compare(now, self.wanted, rows, *jobs)
                self.assertEqual((busy.retry_opens, busy.retry_closes), ((), ()))
        first = self.compare(3 * self.interval, self.wanted, rows)
        self.assertEqual((first.retry_opens, first.retry_closes), ((), ()))
        due = self.compare(4 * self.interval, self.wanted, rows)
        self.assertEqual(due.retry_opens, ((KB, DOC, ADDER),))
        self.assertEqual(due.retry_closes, ((KB, OTHER_DOC),))

    def test_a_retry_spanning_a_run_keeps_its_longer_wait_after_failure(self) -> None:
        rows = (self.pending,)
        self.compare(0, self.wanted, rows)
        self.assertTrue(self.compare(self.interval, self.wanted, rows).retry_opens)
        job = (binding.BIND_TASK, KB, DOC)
        busy = self.compare(2 * self.interval, self.wanted, rows, job)
        self.assertFalse(busy.retry_opens)
        self.assertEqual(busy.waits[job].attempts, 1)
        for tick in (3, 4):
            self.assertFalse(self.compare(tick * self.interval, self.wanted, rows).retry_opens)
        self.assertEqual(self.compare(5 * self.interval, self.wanted, rows).retry_opens, ((KB, DOC, ADDER),))

    def test_indexed_missing_and_unwanted_pending_rows_clear_the_wait(self) -> None:
        for change, frontend, rows in (
            ("indexed", self.wanted, (LEARNED,)),
            ("gone", self.wanted, ()),
            ("membership removed", self.unwanted, (self.pending,)),
        ):
            with self.subTest(change=change):
                retries = reconcile.RetryStore()
                retries.compare(self.wanted, (self.pending,), DOCUMENTS, set(), 0)
                due = retries.compare(self.wanted, (self.pending,), DOCUMENTS, set(), self.interval)
                self.assertTrue(due.retry_opens)
                cleared = retries.compare(frontend, rows, DOCUMENTS, set(), 2 * self.interval)
                self.assertFalse(cleared.waits)
                first = retries.compare(self.wanted, (self.pending,), DOCUMENTS, set(), 3 * self.interval)
                self.assertFalse(first.retry_opens)
                due = retries.compare(self.wanted, (self.pending,), DOCUMENTS, set(), 4 * self.interval)
                self.assertEqual(due.retry_opens, ((KB, DOC, ADDER),))

    def test_operation_change_starts_the_other_wait_at_one_interval(self) -> None:
        self.compare(0, self.wanted, (self.pending,))
        self.assertTrue(self.compare(self.interval, self.wanted, (self.pending,)).retry_opens)
        changed = self.compare(2 * self.interval, self.unwanted, (self.removing,))
        self.assertFalse(changed.retry_closes)
        self.assertEqual(set(changed.waits), {(binding.UNBIND_TASK, KB, DOC)})
        due = self.compare(3 * self.interval, self.unwanted, (self.removing,))
        self.assertEqual(due.retry_closes, ((KB, DOC),))
        reopened = self.compare(4 * self.interval, self.wanted, (self.removing,))
        self.assertEqual(reopened.opens, ((KB, DOC, ADDER),))
        self.assertFalse(reopened.waits)

    def test_live_jobs_block_only_their_tenant_and_document(self) -> None:
        other = "fictional-second"
        rows = (self.pending, replace(self.pending, kb_id=other), replace(self.removing, doc_id=OTHER_DOC))
        frontend = snapshot(MEMBERSHIP, (other, FILE, ADDER, 1), tenants=(KB, other))
        self.compare(0, frontend, rows)
        busy = self.compare(self.interval, frontend, rows, (binding.UNBIND_TASK, KB, DOC))
        self.assertEqual(busy.retry_opens, ((other, DOC, ADDER),))
        self.assertEqual(busy.retry_closes, ((KB, OTHER_DOC),))

    def test_partial_read_can_retry_a_valid_membership_without_closing_another(self) -> None:
        rows = (self.pending, replace(self.removing, doc_id=OTHER_DOC))
        self.compare(0, self.wanted, rows)
        partial = replace(self.wanted, dropped_rows={"public.knowledge": 1})
        result = self.compare(self.interval, partial, rows)
        self.assertEqual(result.retry_opens, ((KB, DOC, ADDER),))
        self.assertFalse(result.retry_closes)
        self.assertEqual(self.compare(self.interval, self.wanted, rows).retry_closes, ((KB, OTHER_DOC),))

    def test_partial_and_failed_reads_preserve_a_close_until_a_complete_read(self) -> None:
        rows = (self.removing,)
        first = self.compare(0, self.unwanted, rows)
        partial = replace(self.unwanted, dropped_rows={"public.knowledge": 1})
        for frontend in (partial, None):
            with self.subTest(frontend=frontend):
                result = reconcile.plan(frontend, rows, DOCUMENTS, set(), waits=first.waits, now=self.interval)
                self.assertFalse(result.retry_closes)
                self.assertEqual(result.waits, first.waits)
        self.assertEqual(self.compare(self.interval, self.unwanted, rows).retry_closes, ((KB, DOC),))


class FakeRecord:
    def __init__(self, *rows: reconcile.Binding) -> None:
        self.rows = list(rows)
        self.reads: list[str] = []
        self.writes: list[tuple[object, ...]] = []
        self.claim_calls: list[tuple[Set[tuple[str, str]], bool]] = []
        self.files: dict[str, str] = {}
        self.answers: dict[str, str | None] = {}
        self.owed: list[tuple[str, str]] = []
        self.member_counts: dict[str, tuple[int, int] | None] = {}
        self.jobs: set[tuple[str, str, str]] = set()

    def owed_containers(self) -> list[tuple[str, str]]:
        self.reads.append("owed")
        return self.owed

    def held_pending(self) -> list[tuple[str, str]]:
        self.reads.append("pending")
        return [(row.kb_id, row.doc_id) for row in self.rows if row.state == PENDING and not row.own]

    def session_removing(self) -> list[tuple[str, str]]:
        self.reads.append("sessions")
        return [(row.kb_id, row.doc_id) for row in self.rows if row.state == REMOVING and row.kb_id.startswith("session:")]

    def binding_members(self, kb_id: str, doc_id: str) -> tuple[int, int] | None:
        self.writes.append(("members", kb_id, doc_id))
        return self.member_counts.get(doc_id, (0, 0))

    def binding_ask(self, kb_id: str, doc_id: str) -> str | None:
        self.writes.append(("ask", kb_id, doc_id))
        return self.answers.get(doc_id, "asked")

    def bindings(self) -> tuple[reconcile.Binding, ...]:
        self.reads.append("bindings")
        return tuple(self.rows)

    def documents(self, file_ids: Sequence[str]) -> dict[str, str]:
        self.reads.append("files")
        return {file_id: self.files[file_id] for file_id in file_ids if file_id in self.files}

    def live_jobs(self) -> set[tuple[str, str, str]]:
        self.reads.append("jobs")
        return self.jobs

    def binding_open(self, kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None:
        self.writes.append(("open", kb_id, doc_id, added_by, learned))
        return self.answers.get(doc_id, PENDING)

    def binding_close(self, kb_id: str, doc_id: str, guard: reconcile.CloseGuard | None = None) -> str | None:
        self.writes.append(("close", kb_id, doc_id))
        return self.answers.get(doc_id, REMOVING)

    def record_claims(self, pairs: Set[tuple[str, str]], complete: bool) -> tuple[int, int, int] | None:
        self.claim_calls.append((pairs, complete))
        kept = sum(file_id in self.files for _, file_id in pairs)
        return kept, len(pairs) - kept, 0

    def close(self) -> None:
        pass


class FakeReader:
    def __init__(self, record: FakeRecord, frontend: owuitables.Snapshot | None) -> None:
        self.record = record
        self.frontend = frontend
        self.concurrent: reconcile.Binding | None = None

    def read(self) -> owuitables.Snapshot:
        self.record.reads.append("frontend")
        if self.concurrent is not None:
            self.record.rows.append(self.concurrent)
        if self.frontend is None:
            raise reconcile.ReconcileFailure("frontend")
        return self.frontend

    def close(self) -> None:
        pass


class DeletionLag(unittest.TestCase):
    def setUp(self) -> None:
        self.record = FakeRecord(LEARNED)
        self.record.files = DOCUMENTS
        self.measures = reconcile.ReconcileMeasures()
        self.retries = reconcile.RetryStore()

    def read(self, frontend: owuitables.Snapshot, now: float) -> reconcile.Counts:
        return reconcile.run(
            FakeReader(self.record, frontend), self.record, retries=self.retries,
            measures=self.measures, clock=lambda: now,
        )

    def test_unbind_can_finish_before_the_close_returns(self) -> None:
        self.read(snapshot(MEMBERSHIP), 2)
        self.read(snapshot(MEMBERSHIP), 7)

        def finish(kb_id: str, doc_id: str, guard: reconcile.CloseGuard | None = None) -> str:
            self.measures.removed(kb_id, doc_id, 21)
            return REMOVING

        with patch.object(self.record, "binding_close", side_effect=finish):
            self.read(snapshot(), 19)
        self.measures.removed(KB, DOC, 22)
        figures = self.measures.snapshot()
        self.assertEqual(sum(figures.lag_buckets), 1)
        self.assertEqual(figures.lag_sum, 14)
        self.assertEqual(figures.unobserved, 0)

    def test_tenant_deletion_uses_the_last_sighting_even_for_an_import(self) -> None:
        self.record.rows = [IMPORTED]
        self.read(snapshot(), 3)
        self.read(snapshot(tenants=()), 15)
        self.measures.removed(KB, DOC, 45)
        figures = self.measures.snapshot()
        self.assertEqual(figures.lag_sum, 42)
        self.assertEqual(figures.unobserved, 0)

    def test_refused_close_and_later_retry_keep_the_first_start(self) -> None:
        self.read(snapshot(MEMBERSHIP), 1)
        self.record.answers[DOC] = None
        self.assertEqual(self.read(snapshot(), 11).refused, 1)
        self.record.answers.clear()
        self.assertEqual(self.read(snapshot(), 21).removed, 1)
        self.record.rows = [replace(LEARNED, state=REMOVING)]
        self.read(snapshot(), 25)
        self.assertEqual(self.read(snapshot(), 25 + reconcile.INTERVAL_SECONDS).asked_again, 1)
        end = 26 + reconcile.INTERVAL_SECONDS
        self.measures.removed(KB, DOC, end)
        self.assertEqual(self.measures.snapshot().lag_sum, end - 1)

    def test_open_from_partial_read_without_a_complete_start_counts_apart(self) -> None:
        self.record.rows.clear()
        self.read(snapshot(), 0)
        partial = replace(snapshot(MEMBERSHIP), dropped_rows={"public.knowledge": 1})
        self.assertEqual(self.read(partial, 4).opened, 1)
        self.record.rows.append(LEARNED)
        self.read(snapshot(), 7)
        self.assertEqual(self.measures.snapshot().unobserved, 0)
        self.measures.removed(KB, DOC, 9)
        figures = self.measures.snapshot()
        self.assertEqual((figures.unobserved, sum(figures.lag_buckets), figures.lag_sum), (1, 0, 0))
        self.assertEqual(figures.unobserved_sum, 9 - 7)

    def test_partial_read_cannot_replace_the_previous_complete_start(self) -> None:
        self.read(snapshot(MEMBERSHIP), 2)
        self.read(replace(snapshot(), dropped_rows={"public.knowledge": 1}), 8)
        self.read(snapshot(), 13)
        self.measures.removed(KB, DOC, 22)
        self.assertEqual(self.measures.snapshot().lag_sum, 20)

    def test_readd_absent_and_restart_discard_open_timings(self) -> None:
        for change in ("wanted", "absent", "restart"):
            with self.subTest(change=change):
                self.record.answers.clear()
                self.read(snapshot(MEMBERSHIP), 2)
                if change == "absent":
                    self.record.answers[DOC] = "absent"
                self.read(snapshot(), 8)
                if change == "wanted":
                    self.read(snapshot(MEMBERSHIP), 10)
                elif change == "restart":
                    self.measures.reset()
                self.measures.removed(KB, DOC, 20)
                figures = self.measures.snapshot()
                self.assertEqual((figures.unobserved, sum(figures.lag_buckets)), (0, 0))

    def test_each_close_rechecks_what_its_read_decided(self) -> None:
        gone = "fictional-deleted"
        self.record.rows = [LEARNED, replace(IMPORTED, kb_id=gone, doc_id=OTHER_DOC)]
        guards: list[tuple[str, reconcile.CloseGuard | None]] = []
        close = self.record.binding_close

        def capture(kb_id: str, doc_id: str, guard: reconcile.CloseGuard | None = None) -> str | None:
            guards.append((kb_id, guard))
            return close(kb_id, doc_id, guard)

        with patch.object(self.record, "binding_close", side_effect=capture):
            self.read(snapshot(), 0)
            self.assertEqual(guards, [(KB, "learned"), (gone, None)])
            guards.clear()
            self.record.rows = [replace(LEARNED, state=REMOVING)]
            self.read(snapshot(), 1)
            self.read(snapshot(), 1 + reconcile.INTERVAL_SECONDS)
        self.assertEqual(guards, [(KB, "removing")])

    def test_a_close_whose_row_changed_since_the_read_ends_its_timing(self) -> None:
        self.read(snapshot(MEMBERSHIP), 0)
        self.record.answers = {DOC: reconcile.CLOSE_CHANGED}
        self.assertEqual(self.read(snapshot(), 3).removed, 0)
        self.measures.removed(KB, DOC, 9)
        figures = self.measures.snapshot()
        self.assertEqual((sum(figures.lag_buckets), figures.unobserved), (0, 0))

    def test_a_held_removal_counts_and_ends_its_timing_without_an_unbind(self) -> None:
        self.read(snapshot(MEMBERSHIP), 1)
        self.record.answers[DOC] = "held"
        self.assertEqual(self.read(snapshot(), 3).removed, 1)
        self.measures.removed(KB, DOC, 9)
        figures = self.measures.snapshot()
        self.assertEqual((sum(figures.lag_buckets), figures.unobserved), (0, 0))

    def test_a_held_deletion_counts_and_waits_for_the_container_to_release_the_member(self) -> None:
        self.record.rows = [MEMBER, replace(IMPORTED, doc_id=OTHER_DOC)]
        self.read(snapshot(), 1)
        self.record.answers[DOC] = "held"
        self.assertEqual(self.read(snapshot(tenants=()), 3).deleted, 2)
        self.measures.removed(KB, DOC, 9)
        figures = self.measures.snapshot()
        self.assertEqual((sum(figures.lag_buckets), figures.lag_sum, figures.unobserved), (1, 8, 0))

    def test_the_read_time_is_taken_before_the_frontend_snapshot(self) -> None:
        def clock() -> float:
            self.record.reads.append("clock")
            return 0.0

        reconcile.run(FakeReader(self.record, snapshot(MEMBERSHIP)), self.record,
                      retries=self.retries, measures=self.measures, clock=clock)
        self.assertEqual(self.record.reads, [
            "owed", "pending", "sessions", "clock", "bindings", "clock", "frontend", "files", "jobs",
        ])

    def test_a_timing_reopened_from_a_stale_row_goes_when_the_row_does(self) -> None:
        pair = (KB, DOC)
        wanted = reconcile.Plan("complete", tenants=frozenset({KB}), wanted=frozenset({pair}), present=frozenset({pair}))
        lost = reconcile.Plan("complete", tenants=frozenset({KB}), removals=(pair,), present=frozenset({pair}))
        self.measures.begin(wanted, 0)
        self.measures.begin(lost, 1)
        self.measures.removed(*pair, 5)
        self.measures.begin(lost, 6)
        self.measures.begin(reconcile.Plan("complete", tenants=frozenset({KB})), 7)
        self.measures.removed(*pair, 9)
        figures = self.measures.snapshot()
        self.assertEqual((sum(figures.lag_buckets), figures.lag_sum, figures.unobserved), (1, 5, 0))

    def test_a_failed_run_leaves_the_waits_of_retries_it_never_reached(self) -> None:
        self.record.rows = [replace(LEARNED, state=PENDING), replace(LEARNED, doc_id=OTHER_DOC, state=PENDING)]
        self.record.files = {FILE: DOC, OTHER_FILE: OTHER_DOC}
        frontend = snapshot(MEMBERSHIP, (KB, OTHER_FILE, ADDER, 10))
        due = reconcile.INTERVAL_SECONDS
        self.read(frontend, 0)

        def lost(kb_id: str, doc_id: str, added_by: str, learned: bool) -> str | None:
            raise reconcile.ReconcileFailure("database")

        with patch.object(self.record, "binding_open", side_effect=lost), \
                self.assertRaises(reconcile.ReconcileFailure):
            self.read(frontend, due)
        self.assertEqual(self.read(frontend, due).asked_again, 2)

    def test_a_failed_run_keeps_the_corrections_it_committed(self) -> None:
        self.record.rows = [replace(LEARNED, doc_id=OTHER_DOC)]

        def lost(kb_id: str, doc_id: str, guard: reconcile.CloseGuard | None = None) -> str | None:
            raise reconcile.ReconcileFailure("database")

        with patch.object(self.record, "binding_close", side_effect=lost), \
                self.assertRaises(reconcile.ReconcileFailure):
            self.read(snapshot(MEMBERSHIP), 0)
        figures = self.measures.snapshot()
        self.assertEqual((figures.last["opened"], figures.totals["opened"]), (1, 1))
        self.assertEqual(figures.runs["failed", "database"], 1)

    def test_a_record_lost_during_the_corrections_counts_a_failed_run(self) -> None:
        def lost(kb_id: str, doc_id: str, guard: reconcile.CloseGuard | None = None) -> str | None:
            raise reconcile.ReconcileFailure("database")

        self.record.binding_close = lost  # type: ignore[method-assign]
        with self.assertRaises(reconcile.ReconcileFailure):
            self.read(snapshot(), 0)
        runs = self.measures.snapshot().runs
        self.assertEqual((runs["failed", "database"], runs["complete", ""]), (1, 0))


class MemberStep(unittest.TestCase):
    def setUp(self) -> None:
        self.record = FakeRecord()
        self.reader = FakeReader(self.record, snapshot())
        self.measures = reconcile.ReconcileMeasures()
        self.retries = reconcile.RetryStore()
        self.member_retries = reconcile.RetryStore()
        self.interval = reconcile.INTERVAL_SECONDS
        self.session = "session:fictional"

    def read(self, now: float) -> reconcile.Counts:
        self.record.writes.clear()
        return reconcile.run(
            self.reader, self.record, retries=self.retries, member_retries=self.member_retries,
            measures=self.measures, clock=lambda: now,
        )

    def test_a_ready_zip_is_asked_at_once_then_after_each_doubling_wait_until_the_cap(self) -> None:
        self.record.owed = [(self.session, DOC)]
        self.record.member_counts[DOC] = (0, 1)
        now = 0
        wait = self.interval
        self.assertEqual(self.read(now), reconcile.Counts(room=1))
        self.assertEqual(self.record.writes, [("members", self.session, DOC)])
        self.assertEqual(self.measures.snapshot().stuck, 0)
        for _ in range(reconcile.RETRY_CAP_SECONDS.bit_length() + 2):
            with self.subTest(now=now, wait=wait):
                now += wait
                self.assertEqual(self.read(now - 1), reconcile.Counts())
                self.assertEqual(self.record.writes, [])
                self.assertEqual(self.read(now), reconcile.Counts(room=1))
                self.assertEqual(self.record.writes, [("members", self.session, DOC)])
                wait = min(2 * wait, reconcile.RETRY_CAP_SECONDS)
        self.assertEqual(wait, reconcile.RETRY_CAP_SECONDS)
        self.assertEqual(self.measures.snapshot().stuck, 1)
        self.record.member_counts[DOC] = (1, 0)
        self.assertEqual(self.read(now + wait), reconcile.Counts(opened=1))
        self.record.owed.clear()
        self.read(now + wait)
        self.assertEqual(self.measures.snapshot().stuck, 0)
        self.record.owed.append((self.session, DOC))
        self.assertEqual(self.read(now + wait), reconcile.Counts(opened=1))

    def test_a_live_job_holds_the_member_wait_and_a_refused_ask_counts_apart(self) -> None:
        self.record.rows = [replace(MEMBER, state=PENDING)]
        self.assertEqual(self.read(0), reconcile.Counts())
        self.record.jobs = {(binding.UNBIND_TASK, KB, DOC)}
        self.assertEqual(self.read(self.interval), reconcile.Counts())
        self.assertEqual(self.record.writes, [])
        self.record.jobs.clear()
        self.assertEqual(self.read(2 * self.interval), reconcile.Counts())
        self.assertEqual(self.read(3 * self.interval), reconcile.Counts(asked_again=1))
        self.assertEqual(self.record.writes, [("ask", KB, DOC)])
        self.record.jobs = {(binding.BIND_TASK, KB, DOC)}
        self.assertEqual(self.read(5 * self.interval), reconcile.Counts())
        self.assertEqual(self.measures.snapshot().stuck, 1)
        self.record.jobs.clear()
        self.read(6 * self.interval)
        self.assertEqual(self.read(7 * self.interval), reconcile.Counts())
        self.record.answers[DOC] = None
        self.assertEqual(self.read(8 * self.interval), reconcile.Counts(refused=1))
        self.record.rows.clear()
        self.read(9 * self.interval)
        self.assertEqual(self.measures.snapshot().stuck, 0)

    def test_session_and_matter_stuck_rows_use_separate_paths_and_both_count(self) -> None:
        self.record.rows = [
            replace(MEMBER, state=PENDING, kb_id=self.session),
            replace(MEMBER, state=REMOVING, kb_id=self.session, doc_id=OTHER_DOC),
            replace(MEMBER, state=REMOVING, doc_id=OTHER_DOC),
            replace(IMPORTED, state=PENDING),
        ]
        self.read(0)
        self.assertEqual(self.record.writes, [])
        self.assertEqual(self.measures.snapshot().stuck, 0)
        self.assertEqual(self.read(self.interval), reconcile.Counts(asked_again=3))
        self.assertEqual(self.record.writes, [
            ("ask", self.session, DOC), ("ask", self.session, OTHER_DOC), ("close", KB, OTHER_DOC),
        ])
        self.assertEqual(self.measures.snapshot().stuck, 3)
        self.record.answers[OTHER_DOC] = "waiting"
        self.record.answers[DOC] = "not-live"
        self.assertEqual(self.read(3 * self.interval), reconcile.Counts())
        self.assertEqual(self.record.writes, [
            ("ask", self.session, DOC), ("ask", self.session, OTHER_DOC), ("close", KB, OTHER_DOC),
        ])

    def test_a_held_pending_row_wanted_on_its_own_gets_one_frontend_open_and_no_frontend_retry(self) -> None:
        self.record.rows = [replace(MEMBER, state=PENDING)]
        self.record.files = DOCUMENTS
        self.reader.frontend = snapshot(MEMBERSHIP)
        self.read(0)
        self.assertEqual(self.read(self.interval), reconcile.Counts(opened=1, asked_again=1))
        self.assertEqual(self.record.writes, [("ask", KB, DOC), ("open", KB, DOC, ADDER, True)])
        self.assertEqual(self.measures.snapshot().stuck, 1)

    def test_room_refusals_and_committed_opens_add_to_the_frontend_counts_without_ids(self) -> None:
        self.record.owed = [(self.session, DOC), (KB, OTHER_DOC)]
        self.record.member_counts = {DOC: (2, 3), OTHER_DOC: None}
        self.record.files = DOCUMENTS
        self.reader.frontend = snapshot(MEMBERSHIP)
        with self.assertLogs(reconcile.logger, level="INFO") as captured:
            counts = self.read(0)
        self.assertEqual(counts, reconcile.Counts(opened=3, room=3, refused=1))
        self.assertEqual(len(captured.records), 2)
        self.assertEqual(captured.records[0].getMessage(), "binding members owed=2 opened=2 room=3 asked_again=0 refused=1")
        figures = self.measures.snapshot()
        self.assertEqual((figures.last["opened"], figures.totals["opened"], figures.room), (3, 3, 3))
        for line in [*captured.output, repr(counts), repr(figures), repr(self.member_retries)]:
            for identifier in (KB, self.session, FILE, DOC, OTHER_DOC, ADDER, OWNER):
                self.assertNotIn(identifier, line)

    def test_database_failure_keeps_committed_members_and_restores_the_unreached_asks(self) -> None:
        self.record.owed = [(KB, DOC), (KB, OTHER_DOC), (self.session, OTHER_DOC)]
        self.record.member_counts[DOC] = (2, 1)
        with patch.object(self.record, "binding_members", side_effect=[
            (2, 1), reconcile.ReconcileFailure("database"),
        ]), self.assertRaises(reconcile.ReconcileFailure) as caught:
            self.read(0)
        self.assertEqual(caught.exception.reason, "database")
        self.assertNotIn("bindings", self.record.reads)
        figures = self.measures.snapshot()
        self.assertEqual(figures.runs["failed", "database"], 1)
        self.assertEqual((figures.last["opened"], figures.room, figures.stuck), (2, 1, 0))
        self.read(0)
        self.assertEqual(self.record.writes, [("members", KB, OTHER_DOC), ("members", self.session, OTHER_DOC)])


class Run(unittest.TestCase):
    def setUp(self) -> None:
        reconcile.reset_measures()
        self.addCleanup(reconcile.reset_measures)

    def test_claims_follow_corrections_once_and_only_the_kept_count_is_logged(self) -> None:
        record = FakeRecord()
        record.files = {FILE: DOC}
        claims = ((KB, OTHER_FILE), ("fictional-second", FILE))
        frontend = snapshot(MEMBERSHIP, tenants=(KB, claims[1][0]), claims=claims)

        def write(pairs: Set[tuple[str, str]], complete: bool) -> tuple[int, int, int] | None:
            self.assertEqual(record.writes, [("open", KB, DOC, ADDER, True)])
            return FakeRecord.record_claims(record, pairs, complete)

        with patch.object(record, "record_claims", side_effect=write), \
                self.assertLogs(reconcile.logger, level="INFO") as captured:
            counts = reconcile.run(FakeReader(record, frontend), record)
        self.assertEqual(record.claim_calls, [(frontend.claims, True)])
        self.assertEqual(counts, reconcile.Counts(opened=1))
        self.assertIn("claims=1", captured.output[-1])
        self.assertNotIn("fictional-", str(captured.output))

    def test_empty_complete_read_still_records_absence(self) -> None:
        record = FakeRecord()
        reconcile.run(FakeReader(record, snapshot()), record)
        self.assertEqual(record.claim_calls, [(frozenset(), True)])

    def test_table_or_claim_drops_keep_valid_pairs_without_establishing_absence(self) -> None:
        frontend = snapshot(claims=((KB, FILE),))
        for partial in (
            replace(frontend, dropped_claims=1),
            *(replace(frontend, dropped_rows={table: 1}) for table in reconcile.READ_TABLES),
        ):
            with self.subTest(partial=partial):
                record = FakeRecord()
                reconcile.run(FakeReader(record, partial), record)
                self.assertEqual(record.claim_calls, [(frontend.claims, False)])

    def test_claim_refusal_counts_one_correction_and_preserves_the_binding(self) -> None:
        record = FakeRecord()
        record.files = DOCUMENTS
        with patch.object(record, "record_claims", return_value=None), \
                self.assertLogs(reconcile.logger, level="INFO") as logs:
            counts = reconcile.run(FakeReader(record, snapshot(MEMBERSHIP)), record)
        self.assertEqual(counts, reconcile.Counts(opened=1, refused=1))
        self.assertIn("claims=0", logs.output[-1])
        self.assertEqual(reconcile.read_measures().runs["complete", ""], 1)

    def test_claim_database_failure_after_corrections_fails_the_run(self) -> None:
        record = FakeRecord()
        record.files = DOCUMENTS
        with patch.object(record, "record_claims", side_effect=reconcile.ReconcileFailure("database")), \
                self.assertRaises(reconcile.ReconcileFailure) as caught:
            reconcile.run(FakeReader(record, snapshot(MEMBERSHIP)), record)
        self.assertEqual(caught.exception.reason, "database")
        figures = reconcile.read_measures()
        self.assertEqual(figures.last["opened"], 1)
        self.assertEqual((figures.runs["failed", "database"], figures.runs["complete", ""]), (1, 0))

    def test_retries_follow_both_kinds_of_close_and_count_apart(self) -> None:
        gone = "fictional-deleted"
        removed = "c" * 64
        deleted = "d" * 64
        record = FakeRecord(replace(LEARNED, state=PENDING), replace(LEARNED, doc_id=OTHER_DOC, state=REMOVING))
        record.files = DOCUMENTS
        reader = FakeReader(record, snapshot(MEMBERSHIP))
        retries = reconcile.RetryStore()
        self.assertEqual(reconcile.run(reader, record, retries=retries, clock=lambda: 0), reconcile.Counts())
        self.assertEqual(record.writes, [])
        record.rows.extend([replace(LEARNED, doc_id=removed), replace(IMPORTED, kb_id=gone, doc_id=deleted)])
        counts = reconcile.run(reader, record, retries=retries, clock=lambda: reconcile.INTERVAL_SECONDS)
        self.assertEqual(counts, reconcile.Counts(removed=1, deleted=1, asked_again=2))
        self.assertEqual(record.writes, [
            ("close", KB, removed), ("close", gone, deleted),
            ("open", KB, DOC, ADDER, True), ("close", KB, OTHER_DOC),
        ])

    def test_partial_read_reports_drops_unmatched_files_and_outstanding_attempts(self) -> None:
        record = FakeRecord(replace(LEARNED, state=PENDING))
        record.files = {FILE: DOC}
        frontend = replace(snapshot(MEMBERSHIP, (KB, OTHER_FILE, ADDER, 1)), dropped_rows={"public.knowledge": 1})
        retries = reconcile.RetryStore()
        reader = FakeReader(record, frontend)
        reconcile.run(reader, record, retries=retries, clock=lambda: 0)
        self.assertEqual(reconcile.read_measures().stuck, 0)
        reconcile.run(reader, record, retries=retries, clock=lambda: reconcile.INTERVAL_SECONDS)
        figures = reconcile.read_measures()
        self.assertEqual((figures.stuck, figures.unmatched), (1, 1))
        self.assertEqual(figures.runs["partial", ""], 2)
        self.assertEqual(figures.dropped["public.knowledge"], 2)
        self.assertEqual(sum(figures.dropped.values()), 2)
        self.assertEqual(figures.last["asked_again"], 1)
        self.assertNotIn(KB, repr(figures))
        self.assertNotIn(DOC, repr(figures))

    def test_room_and_refusal_on_retries_are_counted_apart(self) -> None:
        record = FakeRecord(replace(LEARNED, state=PENDING), replace(LEARNED, doc_id=OTHER_DOC, state=REMOVING))
        record.files = DOCUMENTS
        record.answers = {DOC: room.ROOM_REASON, OTHER_DOC: None}
        reader = FakeReader(record, snapshot(MEMBERSHIP))
        retries = reconcile.RetryStore()
        reconcile.run(reader, record, retries=retries, clock=lambda: 0)
        counts = reconcile.run(reader, record, retries=retries, clock=lambda: reconcile.INTERVAL_SECONDS)
        self.assertEqual(counts, reconcile.Counts(room=1, refused=1))

    def test_binding_created_during_the_frontend_read_survives(self) -> None:
        record = FakeRecord(LEARNED)
        reader = FakeReader(record, snapshot(tenants=()))
        reader.concurrent = replace(IMPORTED, kb_id="fictional-new")
        self.assertEqual(reconcile.run(reader, record), reconcile.Counts(deleted=1))
        self.assertEqual(record.reads, ["owed", "pending", "sessions", "bindings", "frontend", "files", "jobs"])
        self.assertEqual(record.writes, [("close", KB, DOC)])

    def test_opens_are_marked_and_refusals_leave_later_corrections_to_run(self) -> None:
        gone = "fictional-deleted"
        third_doc = "c" * 64
        removed_doc = "d" * 64
        deleted_doc = "e" * 64
        record = FakeRecord(
            replace(IMPORTED, kb_id=gone, doc_id=deleted_doc), replace(LEARNED, doc_id=removed_doc),
        )
        record.files = {FILE: DOC, OTHER_FILE: OTHER_DOC, "fictional-file-c": third_doc}
        record.answers = {DOC: room.ROOM_REASON, OTHER_DOC: None, removed_doc: None}
        frontend = snapshot(*((KB, file_id, ADDER, 10) for file_id in record.files))
        counts = reconcile.run(FakeReader(record, frontend), record)
        self.assertEqual(counts, reconcile.Counts(opened=1, deleted=1, room=1, refused=2))
        figures = reconcile.read_measures()
        self.assertEqual(figures.room, counts.room)
        self.assertEqual(figures.last["opened"], counts.opened)
        self.assertEqual(figures.last, figures.totals)
        self.assertEqual(figures.runs["complete", ""], 1)
        record.rows.clear()
        reconcile.run(FakeReader(record, snapshot()), record)
        later = reconcile.read_measures()
        self.assertEqual(sum(later.last.values()), 0)
        self.assertEqual(later.totals, figures.last)
        self.assertEqual(figures.last["opened"], counts.opened)
        self.assertEqual(record.writes, [
            ("open", KB, DOC, ADDER, True),
            ("open", KB, OTHER_DOC, ADDER, True),
            ("open", KB, third_doc, ADDER, True),
            ("close", KB, removed_doc),
            ("close", gone, deleted_doc),
        ])

    def test_failed_frontend_read_propagates_after_reporting_the_member_step_once(self) -> None:
        record = FakeRecord(LEARNED)
        record.owed = [(KB, OTHER_DOC)]
        record.member_counts[OTHER_DOC] = (3, 2)
        with self.assertLogs(reconcile.logger, level="INFO") as captured, self.assertRaises(reconcile.ReconcileFailure) as caught:
            reconcile.run(FakeReader(record, None), record, member_retries=reconcile.RetryStore())
        self.assertEqual(caught.exception.reason, "frontend")
        self.assertEqual(record.writes, [("members", KB, OTHER_DOC)])
        self.assertEqual(record.reads, ["owed", "pending", "sessions", "bindings", "frontend"])
        self.assertEqual(record.claim_calls, [])
        self.assertEqual([row.getMessage() for row in captured.records], [
            "binding members owed=1 opened=3 room=2 asked_again=0 refused=0",
        ])
        figures = reconcile.read_measures()
        self.assertEqual(figures.runs["failed", "frontend"], 1)
        self.assertEqual((figures.last["opened"], figures.totals["opened"], figures.room), (3, 3, 2))

    def test_failed_frontend_read_propagates_without_writing_or_logging_twice(self) -> None:
        record = FakeRecord(LEARNED)
        with self.assertLogs(reconcile.logger, level="INFO") as captured, \
                self.assertRaises(reconcile.ReconcileFailure) as caught:
            reconcile.run(FakeReader(record, None), record, member_retries=reconcile.RetryStore())
        self.assertEqual(caught.exception.reason, "frontend")
        self.assertEqual(record.writes, [])
        self.assertEqual(
            [entry.getMessage() for entry in captured.records],
            ["binding members owed=0 opened=0 room=0 asked_again=0 refused=0"],
        )
        self.assertEqual(reconcile.read_measures().runs["failed", "frontend"], 1)

    def test_logs_and_representations_omit_identifiers(self) -> None:
        gone = replace(IMPORTED, kb_id="fictional-deleted")
        removed = replace(LEARNED, doc_id=OTHER_DOC)
        record = FakeRecord(gone, removed)
        record.files = DOCUMENTS
        frontend = snapshot(MEMBERSHIP)
        corrections = reconcile.plan(frontend, record.rows, record.files, set())
        with self.assertLogs(reconcile.logger, level="INFO") as captured:
            counts = reconcile.run(FakeReader(record, frontend), record)
        self.assertEqual(counts, reconcile.Counts(opened=1, removed=1, deleted=1))
        for line in [*captured.output, repr(frontend), repr(gone), repr(removed), repr(corrections), repr(counts)]:
            for identifier in (KB, gone.kb_id, FILE, DOC, OTHER_DOC, ADDER, OWNER):
                with self.subTest(identifier=identifier):
                    self.assertNotIn(identifier, line)
