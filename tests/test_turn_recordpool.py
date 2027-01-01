"""Record checkout, deadlines and the Legal read and audit contracts."""

import asyncio
import tempfile
import time
import unittest
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import test_turn_canonical as spans
import test_turn_risk as treatment
from psycopg import OperationalError, pq
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_generation import MATTERS_COLLECTION, TURN_COLLECTION, record_with_rows
from test_turn_opinions import _ROW

from gideon.api.settings import RecordCoordinates
from gideon.guardrail import writer
from gideon.host.engine import CONCURRENT_SESSIONS_CEILING
from gideon.host.index import matters
from gideon.turn import (
    canonical,
    carry,
    casenameread,
    latercopy,
    opinions,
    recordpool,
    risk,
)
from gideon.turn.auditlog import write_row
from gideon.turn.caller import Denial
from gideon.turn.denial import build_row
from gideon.turn.generation import Connect, read_generation, read_matters_generation
from gideon.turn.snapshotvolumes import SnapshotVolumeCache
from gideon.turn.states import State, TurnFailure


def borrow[T: unittest.TestCase](test: unittest.TestCase, fixture: T) -> T:
    """Set up another module's case with its cleanups on the borrowing test.

    An asynchronous case never run has no event loop to run its own cleanups,
    so its patches would outlive the test that borrowed it.
    """
    with patch.object(fixture, "addCleanup", test.addCleanup):
        fixture.setUp()
    return fixture


class Driver:
    """Stand in for libpq and the wire, retaining the driver's lock and physical close."""

    def __init__(self) -> None:
        self.sockets: list[Mock] = []
        self.passwords: list[str] = []
        self.cursor = record_with_rows(())[1]
        self.refuse = False
        self.cursors: dict[str, AsyncMock] = {}
        self.statement_started = asyncio.Event()
        self.stall = False

    async def connect(self, *, password: str, dbname: str, host: str, port: int, user: str, **_: object) -> recordpool._Connection:
        if self.refuse:
            raise OperationalError("fixture record refused")
        self.passwords.append(password)
        socket = Mock(
            status=pq.ConnStatus.OK, transaction_status=pq.TransactionStatus.IDLE, pipeline_status=pq.PipelineStatus.OFF,
            host=host.encode(), port=str(port).encode(), user=user.encode(), db=dbname.encode(),
        )
        socket.finish.side_effect = lambda: setattr(socket, "status", pq.ConnStatus.BAD)
        self.sockets.append(socket)
        connection = recordpool._Connection(socket)

        async def execute(*_: object) -> None:
            async with connection.lock:
                if self.refuse:
                    raise OperationalError("fixture record offline")
                if self.stall:
                    self.statement_started.set()
                    await asyncio.Future[None]()

        vars(connection).update(
            cursor=Mock(return_value=self.cursors.get(dbname, self.cursor)), execute=AsyncMock(side_effect=execute),
        )
        return connection


class RecordPool(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.driver = Driver()
        self.enterContext(patch.object(recordpool._Connection, "connect", self.driver.connect))
        self.pools = recordpool.RecordPools()
        self.addAsyncCleanup(self.pools.close)
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-password", encoding="utf-8")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fixture-db", "fixture-reader", password)
        self.enterContext(patch.object(writer, "TRIP_PASSWORD_PATH", str(password)))
        self.row = build_row(Denial("kb_not_readable", "fixture-user", None, ("fixture-kb",), (("fixture-kb", 401),)),
                             "user", "fixture-chat")

    async def take(self, password: str = "fixture-password", user: str = "fixture-reader") -> recordpool._Connection:
        connection = await self.pools.connect(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=user, password=password, autocommit=True,
        )
        assert isinstance(connection, recordpool._Connection)
        return connection

    async def test_places_are_per_role_and_a_cancelled_waiter_leaves_capacity_for_the_next(self) -> None:
        self.assertEqual(recordpool.SESSIONS_CEILING, CONCURRENT_SESSIONS_CEILING)
        self.assertEqual(recordpool.RECORD_POOL_MAX_SIZE, 2 * CONCURRENT_SESSIONS_CEILING)
        held = [await self.take() for _ in range(recordpool.RECORD_POOL_MAX_SIZE)]
        first = asyncio.create_task(self.take())
        second = asyncio.create_task(self.take())
        await asyncio.sleep(0)
        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.assertEqual(len(self.driver.sockets), len(held))
        other = await asyncio.wait_for(self.take(user="fixture-writer"), 1)
        await other.close()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await held.pop().close()
        returned = await asyncio.wait_for(second, 1)
        self.assertEqual(len(self.driver.sockets), recordpool.RECORD_POOL_MAX_SIZE + 1)
        await returned.close()
        for connection in held:
            await connection.close()

    async def test_rotation_applies_at_growth_and_shutdown_closes_idle_and_late_returns(self) -> None:
        original, rotated = "fixture-old-password", "fixture-replacement-password"
        first = await self.take(original)
        await first.close()
        self.assertFalse(first.closed)
        reused = await self.take(rotated)
        extra = await self.take(rotated)
        self.assertEqual(self.driver.passwords, [original, rotated])
        await reused.close()
        for value in (self.pools, reused, extra):
            for secret in (original, rotated):
                self.assertNotIn(secret, repr(value))
        await self.pools.close()
        self.assertTrue(reused.closed)
        await extra.close()
        self.assertTrue(extra.closed)

    async def test_close_during_a_statement_discards_the_socket(self) -> None:
        connection = await self.take()
        self.driver.stall = True
        task = asyncio.create_task(connection.execute("SELECT 1"))
        try:
            await asyncio.wait_for(self.driver.statement_started.wait(), 1)
            await connection.close()
            self.assertTrue(connection.closed)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.driver.stall = False
        await (await self.take()).close()
        self.assertEqual(len(self.driver.sockets), 2)

    async def test_dead_and_expired_sockets_are_replaced_before_use(self) -> None:
        failed = await self.take()
        await failed.close()
        self.enterContext(patch.object(failed, "execute", AsyncMock(side_effect=OperationalError("fixture restart"))))
        stale = await self.take()
        self.assertTrue(failed.closed)
        await stale.close()
        expired = time.monotonic() + recordpool.RECORD_POOL_IDLE_SECONDS + 1
        with patch.object(recordpool, "time", Mock(monotonic=Mock(return_value=expired))):
            replacement = await self.take()
        self.assertTrue(stale.closed)
        self.assertFalse(replacement.closed)
        await replacement.close()

    async def test_stalled_checkout_closes_before_draining_at_the_read_deadline(self) -> None:
        connection = await self.take()
        await connection.close()
        started = asyncio.Event()
        socket = self.driver.sockets[0]
        drained = asyncio.Event()

        async def stalled(_: str) -> None:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                if socket.status == pq.ConnStatus.BAD:
                    drained.set()

        self.enterContext(patch.object(connection, "execute", AsyncMock(side_effect=stalled)))
        deadline = 0.1
        before = time.monotonic()
        with self.assertRaises(TurnFailure) as failed:
            await asyncio.wait_for(read_generation(self.record, connect=self.pools.connect, timeout=deadline), 1)
        elapsed = time.monotonic() - before
        self.assertTrue(started.is_set())
        self.assertTrue(drained.is_set())
        self.assertEqual((failed.exception.state, failed.exception.word), (State.RETRIEVAL_TIMEOUT, "record"))
        self.assertTrue(connection.closed)
        self.assertGreaterEqual(elapsed, deadline - time.get_clock_info("monotonic").resolution)
        self.assertLess(elapsed, deadline + 0.5)
        async with asyncio.timeout(1):
            replacements = [await self.take() for _ in range(recordpool.RECORD_POOL_MAX_SIZE)]
            for replacement in replacements:
                await replacement.close()

    async def test_outage_before_and_after_reuse_and_recovery(self) -> None:
        generation_row = ("fixture-gen", TURN_COLLECTION, "fixture-space", ["fixture-lock"], FICTITIOUS_PIPELINE)
        self.driver.cursor.fetchall.return_value = [generation_row]
        for warm in (False, True):
            with self.subTest(warm=warm):
                self.driver.refuse = True
                async with asyncio.timeout(1):
                    for _ in range(2):
                        with self.assertRaises(TurnFailure) as failed:
                            await read_generation(self.record, connect=self.pools.connect)
                        self.assertEqual(failed.exception.state, State.RECORD_UNAVAILABLE)
                    self.assertEqual(await write_row(self.row, connect=self.pools.connect), "not_kept")
                self.driver.refuse = False
                selected = await read_generation(self.record, connect=self.pools.connect)
                self.assertEqual(selected.gen_id, generation_row[0])
                self.assertEqual(await write_row(self.row, connect=self.pools.connect), "kept")

    async def compare(
        self, read: Callable[[Connect], Awaitable[object]], replies: Sequence[Sequence[object]],
    ) -> None:
        """Replay each result set, then refuse the same read on both paths."""
        self.driver.cursor.fetchall.side_effect = replies
        expected = await read(self.driver.connect)
        self.driver.cursor.fetchall.side_effect = replies
        self.assertEqual(await read(self.pools.connect), expected)
        self.driver.refuse = True
        try:
            failures = []
            for connect in (self.driver.connect, self.pools.connect):
                with self.assertRaises(TurnFailure) as failed:
                    await read(connect)
                failures.append((failed.exception.state, failed.exception.word))
            self.assertEqual(failures[0], failures[1])
            self.assertEqual(failures[0][0], State.RECORD_UNAVAILABLE)
        finally:
            self.driver.refuse = False

    async def test_pooled_reads_match_the_driver_on_rows_and_refusals(self) -> None:
        row = ("fixture-gen", TURN_COLLECTION, "fixture-space", ["fixture-lock"], FICTITIOUS_PIPELINE)
        await self.compare(lambda connect: read_generation(self.record, connect=connect), [[row]])
        upload = (matters.generation_name(row[2]), MATTERS_COLLECTION, row[2], list[str](), None)
        await self.compare(lambda connect: read_matters_generation(self.record, connect=connect), [[upload]])
        await self.compare(lambda connect: opinions.read_opinions(
            self.record, [_ROW[0]], (), pipeline=FICTITIOUS_PIPELINE, connect=connect,
        ), [[_ROW], [], []])
        await self.compare(lambda connect: casenameread.read_case_names(
            self.record, [_ROW[0]], connect=connect, clock=lambda: 0,
        ), [[_ROW[:2]]])
        await self.compare(lambda connect: latercopy.read_later_copies(
            self.record, row[0], ["fixture-chunk"], connect=connect, clock=lambda: 0,
        ), [[]])
        await self.compare(lambda connect: carry.read_thread(
            self.record, "fixture-chat", "fixture-parent", connect=connect, row_wait=0,
        ), [[(None, None, None)]])
        await self.compare(lambda connect: canonical.read_bound_documents(
            self.record, [_ROW[0]], kb_ids=("fixture-kb",), word="carry", connect=connect,
        ), [[_ROW[:2]]])

    async def test_canonical_spans_match_with_the_same_objects(self) -> None:
        fixture = borrow(self, spans.TurnCanonical())
        await self.compare(lambda connect: canonical.read_canonical(
            fixture.record, fixture.request, fixture.cas_root, connect=connect,
        ), [[fixture.row], [], []])

    async def test_treatment_matches_with_both_databases_in_use(self) -> None:
        fixture = borrow(self, treatment.TurnRisk())
        self.driver.cursors = {
            fixture.record.database_name: fixture.cursor, fixture.corpus.database_name: fixture.source_cursor,
        }
        await self.compare(lambda connect: risk.read_treatment(
            fixture.record, fixture.corpus, fixture.binding, fixture.clusters.values(), connect=connect,
        ), [])

    async def test_a_full_pool_of_treatment_reads_on_one_record_all_finish(self) -> None:
        """Production gives the corpus read the generation's coordinates, so both draw on one pool."""
        fixture = borrow(self, treatment.TurnRisk())
        shared = fixture.record
        replies = {**fixture.generation_replies, **fixture.corpus_replies}
        cursor = record_with_rows(())[1]
        self.driver.cursor = cursor

        async def reply(query: str, _: object) -> None:
            cursor.fetchall.return_value = replies[query]

        cursor.execute.side_effect = reply

        def read(connect: Connect) -> Awaitable[risk.TreatmentRead]:
            return risk.read_treatment(shared, shared, fixture.binding, fixture.clusters.values(), connect=connect)

        expected = await read(self.driver.connect)
        width = recordpool.RECORD_POOL_MAX_SIZE
        entered = 0
        everyone = asyncio.Event()

        async def held_reply(query: str, params: object) -> None:
            # Every read holds its generation connection before any asks for its corpus one.
            nonlocal entered
            if query == risk._PIPELINE_SQL:
                entered += 1
                if entered == width:
                    everyone.set()
                await everyone.wait()
            await reply(query, params)

        cursor.execute.side_effect = held_reply
        async with asyncio.timeout(risk.RISK_TIMEOUT_SECONDS + 1):
            results = await asyncio.gather(*(read(self.pools.connect) for _ in range(width)))
        self.assertEqual(results, [expected] * width)
        # The direct read's two sockets, then no more than the pool's places.
        self.assertLessEqual(len(self.driver.sockets), 2 + width)

    async def test_snapshot_cache_returns_the_same_counts_and_missing_result(self) -> None:
        self.driver.cursor.fetchall.return_value = [("Fixture Reporter", Decimal("42"))]
        labels = ("Fixture Reporter",)
        for refuse in (False, True):
            self.driver.refuse = refuse
            for connect in (self.driver.connect, self.pools.connect):
                cache = SnapshotVolumeCache(self.record, connect=connect)
                cache.start(labels, snapshot_dates=("2099-10-01",), court_ids=("fixture-court",))
                self.assertEqual(await cache.wait(labels, timeout=1), None if refuse else {labels[0]: 42})
