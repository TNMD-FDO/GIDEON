"""The parent-row read, held thread, and carried passage selection."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, patch

import anyio
from psycopg import DataError, OperationalError
from test_turn_generation import record_with_rows

from gideon.api.settings import RecordCoordinates
from gideon.host.render.api import TURN_READER_ROLE
from gideon.turn import carry
from gideon.turn.finalset import FinalHit, FinalSet
from gideon.turn.fusion import PoolEntry
from gideon.turn.matterlegs import MatterPassageWithMetadata
from gideon.turn.passages import Passage, PassageWithMetadata
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import Jurisdiction, authority_tier


def chunk(label: str) -> str:
    return sha256(f"Fictitious passage {label}".encode()).hexdigest()


_CHAT = "fictitious-chat"
_PARENT = "fictitious-parent"
_FIRST = chunk("first")
_SECOND = chunk("second")
_OTHER = chunk("other")


class ParentRead(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fictitious-record-password\n")
        self.record = RecordCoordinates("record.example.invalid", 6543, "fictitious-db", TURN_READER_ROLE, password)
        self.connection, self.cursor = record_with_rows(())
        self.connect = AsyncMock(return_value=self.connection)

    async def test_found_row_binds_both_ids_and_projects_only_the_latest_thread(self) -> None:
        self.cursor.fetchall.return_value = [([_SECOND, _FIRST, _SECOND], [_OTHER], [_FIRST, _OTHER])]
        thread = await carry.read_thread(self.record, _CHAT, _PARENT, connect=self.connect)
        self.assertEqual(thread, carry.Thread("cited", (_SECOND, _FIRST), frozenset({_FIRST})))
        self.connect.assert_awaited_once_with(
            host=self.record.host, port=self.record.port, dbname=self.record.database_name,
            user=self.record.role, password=self.record.password_file.read_text().strip(), autocommit=True,
        )
        self.cursor.execute.assert_awaited_once()
        sql, bindings = self.cursor.execute.await_args.args
        self.assertEqual(bindings, (_CHAT, _PARENT))
        self.assertIn("WHERE chat_id = %s AND message_id = %s", sql)
        self.assertIn("ORDER BY at DESC, id DESC", sql)
        self.assertIn("LIMIT 1", sql)
        self.assertIn("provenance #> '{carry,held_matter_ids}'", sql)
        self.assertIn("jsonb_array_elements(evidence)", sql)
        self.assertIn("hit ->> 'authority_tier' = 'matter'", sql)
        self.assertIn("hit -> 'chunk_id'", sql)
        self.assertIn("gate_report #> '{citations,pincite_hits}'", sql)
        self.assertIn("provenance #> '{carry,held_ids}'", sql)
        self.assertIn("ORDER BY hit -> 'number', ordinal", sql)
        self.connection.close.assert_awaited_once()
        for identifier in (_CHAT, _PARENT, _FIRST, _SECOND, _OTHER):
            self.assertNotIn(identifier, repr(thread))
            self.assertNotIn(identifier, sql)

    async def test_only_an_absent_row_is_polled_on_the_same_connection(self) -> None:
        for appears in (True, False):
            with self.subTest(appears=appears):
                self.cursor.reset_mock()
                self.connect.reset_mock()
                self.connection.close.reset_mock()
                self.cursor.fetchall.side_effect = [[], [([_FIRST], None, [])] if appears else []]
                ticks = iter((0.0, carry.CARRY_ROW_WAIT_SECONDS / 2, carry.CARRY_ROW_WAIT_SECONDS))
                with patch.object(carry.asyncio, "sleep", new_callable=AsyncMock) as sleep:
                    result = await carry.read_thread(
                        self.record, _CHAT, _PARENT, connect=self.connect, clock=ticks.__next__,
                    )
                self.assertEqual(result, carry.Thread("cited", (_FIRST,)) if appears else carry.Thread("no_row"))
                self.connect.assert_awaited_once()
                self.assertEqual(self.cursor.execute.await_count, 2)
                self.assertEqual(self.cursor.execute.await_args_list[0], self.cursor.execute.await_args_list[1])
                self.assertEqual(self.cursor.fetchall.await_count, 2)
                sleep.assert_awaited_once_with(min(carry.CARRY_POLL_INTERVAL_SECONDS, carry.CARRY_ROW_WAIT_SECONDS / 2))
                self.connection.close.assert_awaited_once()
                self.cursor.fetchall.side_effect = None

    async def test_thread_passes_through_or_is_empty_and_caps_unique_ids_in_order(self) -> None:
        ids = [chunk(str(index)) for index in range(carry.THREAD_CAP + 2)]
        for cited, held, expected in (
            (None, [_SECOND, _FIRST, _SECOND], carry.Thread("held", (_SECOND, _FIRST))),
            ([], [], carry.Thread("empty")),
            (None, None, carry.Thread("empty")),
            ([ids[0], *ids], [_OTHER], carry.Thread("cited", tuple(ids[:carry.THREAD_CAP]))),
            ([], [ids[0], *ids], carry.Thread("held", tuple(ids[:carry.THREAD_CAP]))),
        ):
            with self.subTest(state=expected.state):
                self.cursor.reset_mock()
                self.cursor.fetchall.return_value = [(cited, held, [])]
                self.assertEqual(await carry.read_thread(self.record, _CHAT, _PARENT, connect=self.connect), expected)
                self.cursor.execute.assert_awaited_once()

    async def test_held_matter_ids_survive_long_evidence_and_only_the_kept_thread_counts(self) -> None:
        ids = [chunk(str(index)) for index in range(carry.THREAD_CAP + 1)]
        self.cursor.fetchall.return_value = [(None, ids, [*ids, _OTHER])]
        thread = await carry.read_thread(self.record, _CHAT, _PARENT, connect=self.connect)
        self.assertEqual(thread, carry.Thread("held", tuple(ids[:-1]), frozenset(ids[:-1])))
        self.cursor.fetchall.return_value = [(None, [_FIRST], [*ids, _FIRST])]
        thread = await carry.read_thread(self.record, _CHAT, _PARENT, connect=self.connect)
        self.assertEqual(thread, carry.Thread("held", (_FIRST,), frozenset({_FIRST})))

    async def test_malformed_reply_is_a_refusal_even_when_the_other_path_is_valid(self) -> None:
        bad_ids: tuple[object, ...] = (False, {}, "fictitious text", (_FIRST,), [True], [None], [""], [_FIRST.upper()], [_FIRST + "\n"])
        replies: tuple[object, ...] = (
            None, {}, [[[], [], []]], [(None,)], [(None, None)], [(None, None, None, None)],
            [(None, None, [])] * 2,
        )
        for reply in replies:
            with self.subTest(reply=reply):
                self.cursor.fetchall.return_value = reply
                await self.assert_failure(State.RECORD_REPLY_INVALID)
        for bad in bad_ids:
            for row in ((bad, [_FIRST], None), ([_FIRST], bad, None), ([_FIRST], None, bad)):
                with self.subTest(row=row):
                    self.cursor.fetchall.return_value = [row]
                    await self.assert_failure(State.RECORD_REPLY_INVALID)
        self.cursor.fetchall.side_effect = DataError(_FIRST)
        await self.assert_failure(State.RECORD_REPLY_INVALID)

    async def assert_failure(self, state: State, *, timeout: float = carry.CARRY_TIMEOUT_SECONDS) -> None:
        with self.assertRaises(TurnFailure) as caught:
            await carry.read_thread(self.record, _CHAT, _PARENT, connect=self.connect, timeout=timeout)
        self.assertEqual((caught.exception.state, caught.exception.word), (state, "carry"))
        for identifier in (_CHAT, _PARENT, _FIRST):
            self.assertNotIn(identifier, str(caught.exception.to_body()))

    async def test_connect_statement_and_fetch_errors_are_not_retried(self) -> None:
        for operation, connected in ((self.connect, False), (self.cursor.execute, True), (self.cursor.fetchall, True)):
            with self.subTest(operation=operation):
                self.connect.reset_mock()
                self.cursor.reset_mock()
                self.connection.close.reset_mock()
                operation.side_effect = OperationalError(_FIRST)
                await self.assert_failure(State.RECORD_UNAVAILABLE)
                operation.assert_awaited_once()
                self.connect.assert_awaited_once()
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_empty_and_missing_password_refuse_before_connection(self) -> None:
        self.record.password_file.write_text(" \n")
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.record.password_file.unlink()
        await self.assert_failure(State.RECORD_UNAVAILABLE)
        self.connect.assert_not_awaited()

    async def test_deadline_covers_connection_statement_and_fetch(self) -> None:
        async def stall(*args: object, **kwargs: object) -> None:
            await asyncio.Future()

        for operation, connected in ((self.connect, False), (self.cursor.execute, True), (self.cursor.fetchall, True)):
            with self.subTest(operation=operation):
                operation.side_effect = stall
                self.connection.close.reset_mock()
                await self.assert_failure(State.RETRIEVAL_TIMEOUT, timeout=0)
                self.assertEqual(self.connection.close.await_count, int(connected))
                operation.side_effect = None

    async def test_hangup_closes_the_socket_before_waiting_for_driver(self) -> None:
        reading, closed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stall(*args: object) -> None:
            reading.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.wait_for(closed.wait(), timeout=1)
                cancelled.set()

        async def close() -> None:
            await asyncio.sleep(0)
            closed.set()

        self.cursor.execute.side_effect = stall
        self.connection.close.side_effect = close
        async with anyio.create_task_group() as group:
            group.start_soon(partial(carry.read_thread, self.record, _CHAT, _PARENT, connect=self.connect))
            await reading.wait()
            group.cancel_scope.cancel()
        self.connection.close.assert_awaited_once()
        self.assertTrue(cancelled.is_set())


_COURT = "fixture-circuit"
_OTHER_COURT = "fixture-outside"
_OWN = chunk("own")
_OWN_CLUSTER = "fictitious-own-cluster"
_JURISDICTION = Jurisdiction((), (_COURT,), (), ())


def candidate(label: str, tokens: int = 5, *, cluster: str | None = None, court: str = _COURT) -> PassageWithMetadata:
    return PassageWithMetadata(
        Passage(chunk(label), 0, "majority", f"Fictitious {label} passage.", f"fixture-doc-{label}",
                f"fixture-section-{label}", tokens),
        court, "published", cluster or f"fixture-cluster-{label}", False,
    )


class CarrySelection(unittest.TestCase):
    def setUp(self) -> None:
        self.own_hit = FinalHit(1, _OWN, 2, 1, 0.8, "persuasive", "score", None, "fixture-own-doc", 7)
        self.own = FinalSet((self.own_hit,), {"size": 1, "tokens": 7, "budget_dropped": 0}, "thin", (_OTHER,))
        self.existing = candidate("existing")
        self.pool = (
            PoolEntry(_OWN, 2, 0.5, (("dense", 1),), _OWN_CLUSTER, False, "persuasive", rank=1, stage2_score=0.8),
            PoolEntry(self.existing.passage.chunk_id, 1, 0.4, (("lexical", 1),), self.existing.dupe_cluster,
                      False, "circuit_published", rank=2, stage2_score=0.3),
        )

    def choose(self, ids: tuple[str, ...], read: tuple[PassageWithMetadata, ...] = (), *,
               missing: frozenset[str] = frozenset(), courts: tuple[str, ...] | None = None,
               budget: int = 100, own: FinalSet | None = None) -> carry.Selection:
        return carry.select(
            carry.Thread("cited", ids), self.own if own is None else own, self.pool,
            {item.passage.chunk_id: item for item in read}, missing, matter={}, courts=courts,
            tier_for=lambda court, precedential: authority_tier("caselaw", court, precedential, _JURISDICTION),
            budget=budget,
        )

    def test_matter_in_own_set_precedes_a_grant_miss_which_precedes_a_corpus_duplicate(self) -> None:
        duplicate = candidate("dup", cluster=_OWN_CLUSTER)
        identifier = duplicate.passage.chunk_id
        for ids in ((identifier,), (_OWN, identifier)):
            with self.subTest(ids=ids):
                result = carry.select(
                    carry.Thread("cited", ids, frozenset(ids)), self.own, self.pool,
                    {identifier: duplicate}, frozenset(), matter={}, courts=None,
                    tier_for=lambda court, precedential: self.fail("unexpected tier lookup"), budget=100,
                )
                self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0) | {
                    "outside_grant": 1, "in_set": int(_OWN in ids),
                })
                self.assertEqual(result.final_set, self.own)

    def test_matter_shares_only_matter_clusters_and_ignores_court_scope(self) -> None:
        upload = MatterPassage(_FIRST, 0, "body", "Fictitious ledger.", "fixture-upload", 4)
        first = MatterPassageWithMetadata(upload, _OWN_CLUSTER, True)
        second = replace(first, passage=replace(upload, chunk_id=_SECOND))
        ids = (_FIRST, _SECOND)
        thread = carry.Thread("cited", ids, frozenset(ids))
        choose = partial(
            carry.select, thread, found={}, missing_ids=frozenset(), matter={_FIRST: first, _SECOND: second},
            courts=(_COURT,), tier_for=lambda *_: self.fail("unexpected court lookup"), budget=100,
        )
        result = choose(self.own, self.pool)
        self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0) | {"duplicate": 1})
        hit = result.final_set.hits[-1]
        self.assertEqual((hit.chunk_id, hit.number, hit.seat, hit.authority_tier), (
            _FIRST, self.own_hit.number + 1, "carried", "matter",
        ))
        entry, = result.final_set.appended_entries
        rank = max(item.pool_rank for item in self.pool) + 1
        self.assertEqual(entry, PoolEntry(
            _FIRST, rank, 0.0, (), first.dupe_cluster, first.boilerplate, "matter", rank=rank, carried=True,
        ))
        self.assertEqual(entry.to_wire()["reserved"], "carried")
        self.assertEqual(result.passages, (replace(upload, pool_rank=entry.pool_rank),))
        own = replace(self.own, hits=(replace(self.own_hit, authority_tier="matter", seat="matter"),))
        seated = replace(self.pool[0], dupe_cluster=carry.matter_cluster(first.dupe_cluster), matter_rank=1, authority_tier="matter")
        repeated = choose(own, (seated,))
        self.assertEqual(repeated.left_out["duplicate"], len(ids))
        self.assertEqual(repeated.passages, ())

    def test_mixed_thread_keeps_pool_ranks_and_drops_the_tail_at_the_budget_edge(self) -> None:
        upload = MatterPassage(_FIRST, 0, "body", "Fictitious inventory.", "fixture-upload", 4)
        matter = MatterPassageWithMetadata(upload, "fixture-inventory", False)
        existing = replace(self.pool[1], chunk_id=_FIRST, authority_tier="matter", matter_rank=1)
        corpus = candidate("tail")
        tail = corpus.passage.chunk_id
        ids = (_FIRST, tail)
        budget = self.own_hit.tokens + upload.token_count + corpus.passage.token_count
        for remaining, expected in ((budget, ids), (budget - 1, ids[:1]), (budget - corpus.passage.token_count - 1, ())):
            with self.subTest(budget=remaining):
                result = carry.select(
                    carry.Thread("held", ids, frozenset({_FIRST})), self.own, (self.pool[0], existing),
                    {tail: corpus}, frozenset(), matter={_FIRST: matter}, courts=None,
                    tier_for=lambda *_: "persuasive", budget=remaining,
                )
                self.assertEqual(tuple(item.chunk_id for item in result.passages), expected)
                self.assertEqual(result.left_out["budget"], len(ids) - len(expected))
                if expected:
                    hit = result.final_set.hits[1]
                    self.assertEqual((hit.pool_rank, hit.rank, hit.stage2_score), (existing.pool_rank, existing.rank, existing.stage2_score))
                    self.assertEqual(hit.authority_tier, "matter")

    def test_each_reason_alone_and_precedence(self) -> None:
        duplicate = candidate("dup", cluster=_OWN_CLUSTER, court=_OTHER_COURT)
        outside = candidate("outside", court=_OTHER_COURT)
        cases: tuple[tuple[carry.LeftOutReason, str, tuple[PassageWithMetadata, ...], frozenset[str]], ...] = (
            ("in_set", _OWN, (), frozenset({_OWN})),
            ("not_in_generation", duplicate.passage.chunk_id, (duplicate,), frozenset({duplicate.passage.chunk_id})),
            ("duplicate", duplicate.passage.chunk_id, (duplicate,), frozenset()),
            ("outside_scope", outside.passage.chunk_id, (outside,), frozenset()),
            ("budget", self.existing.passage.chunk_id, (self.existing,), frozenset()),
        )
        for reason, identifier, read, missing in cases:
            with self.subTest(reason=reason):
                result = self.choose((identifier,), read, missing=missing, courts=(_COURT,), budget=self.own_hit.tokens)
                self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0) | {reason: 1})
                self.assertEqual(result.final_set, self.own)

    def test_combined_reasons_ranks_pool_tail_and_scope(self) -> None:
        duplicate = candidate("dup", cluster=_OWN_CLUSTER)
        outside = candidate("outside", court=_OTHER_COURT)
        second_duplicate = candidate("second-dup", cluster=self.existing.dupe_cluster)
        new = replace(candidate("new"), boilerplate=True)
        tail = candidate("tail")
        read = (duplicate, outside, self.existing, second_duplicate, new, tail)
        ids = (_OWN, _FIRST, *(item.passage.chunk_id for item in read))
        budget = self.own_hit.tokens + self.existing.passage.token_count + new.passage.token_count
        result = self.choose(ids, read, missing=frozenset({_FIRST}), courts=(_COURT,), budget=budget)
        self.assertEqual(result.left_out, {"in_set": 1, "not_in_generation": 1, "outside_grant": 0, "duplicate": 2, "outside_scope": 1, "budget": 1})
        final = result.final_set
        self.assertEqual(final.hits[0], self.own_hit)
        self.assertEqual((final.counts, final.support_level, final.floor_dropped), (self.own.counts, self.own.support_level, self.own.floor_dropped))
        self.assertEqual(final.carried_count, 2)
        self.assertEqual([hit.number for hit in final.hits], [1, 2, 3])
        existing, appended = final.hits[1:]
        self.assertEqual((existing.rank, existing.pool_rank, existing.stage2_score), (self.pool[1].rank, self.pool[1].pool_rank, self.pool[1].stage2_score))
        self.assertEqual((existing.seat, existing.object, existing.authority_tier), ("carried", None, "circuit_published"))
        pool_rank = max(entry.pool_rank for entry in self.pool) + 1
        self.assertEqual((appended.rank, appended.pool_rank, appended.stage2_score), (pool_rank, pool_rank, None))
        self.assertEqual(len(final.appended_entries), 1)
        self.assertEqual(final.appended_entries[0].to_wire(), {
            "chunk_id": new.passage.chunk_id, "pool_rank": pool_rank, "rank": pool_rank, "score": 0.0,
            "stage2_score": None, "leg_ranks": {}, "dupe_cluster": new.dupe_cluster, "boilerplate": new.boilerplate,
            "authority_tier": "circuit_published", "pinned": False, "object": None, "reserved": "carried", "controlling_rank": None,
            "matter_rank": None,
        })
        self.assertEqual([(p.chunk_id, p.pool_rank) for p in result.passages], [(h.chunk_id, h.pool_rank) for h in final.hits[1:]])
        for identifier in ids:
            self.assertNotIn(identifier, repr(result))
        self.assertNotIn(new.passage.chunk_id, repr(new))
        unrestricted = self.choose((outside.passage.chunk_id,), (outside,))
        self.assertEqual(unrestricted.final_set.hits[-1].authority_tier, "persuasive")
        self.assertEqual(unrestricted.final_set.carried_count, 1)
        self.assertEqual(self.choose((outside.passage.chunk_id,), (outside,), courts=()).left_out["outside_scope"], 1)

    def test_carried_tail_follows_an_amendment_tail_and_skips_its_seats(self) -> None:
        amendment_entry = PoolEntry(chunk("amendment"), 3, 0.0, (), "fixture-amendment-cluster", False, "persuasive",
                                    rank=3, stage2_score=0.9, appended=True)
        amendment_hit = FinalHit(2, amendment_entry.chunk_id, 3, 3, 0.9, "persuasive", "amendment", None,
                                 "fixture-amendment-doc", 7)
        own = replace(self.own, hits=(self.own_hit, amendment_hit), appended_entries=(amendment_entry,))
        same_cluster = candidate("amendment-copy", cluster=amendment_entry.dupe_cluster)
        new = candidate("new")
        read = (same_cluster, new)
        result = carry.select(
            carry.Thread("cited", (amendment_entry.chunk_id, *(item.passage.chunk_id for item in read))), own,
            (*self.pool, amendment_entry), {item.passage.chunk_id: item for item in read}, frozenset(), matter={}, courts=None,
            tier_for=lambda court, precedential: authority_tier("caselaw", court, precedential, _JURISDICTION), budget=100,
        )
        self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0) | {"in_set": 1, "duplicate": 1})
        final = result.final_set
        self.assertEqual([(hit.chunk_id, hit.seat) for hit in final.hits], [
            (_OWN, "score"), (amendment_entry.chunk_id, "amendment"), (new.passage.chunk_id, "carried"),
        ])
        self.assertEqual([(entry.chunk_id, entry.pool_rank, entry.reserved) for entry in final.appended_entries], [
            (amendment_entry.chunk_id, 3, "amendment"), (new.passage.chunk_id, 4, "carried"),
        ])
        self.assertEqual((final.hits[-1].pool_rank, final.carried_count), (4, 1))

    def test_cited_case_seats_are_kept_once_and_carried_tail_uses_the_remaining_budget(self) -> None:
        earlier = candidate("cited-case")
        new, bottom = candidate("new-carry"), candidate("bottom-carry")
        rank = max(item.pool_rank for item in self.pool) + 1
        case_entry = PoolEntry(earlier.passage.chunk_id, rank, 0.0, (), earlier.dupe_cluster, False, "persuasive",
                               rank=rank, cited_case=True)
        hit = FinalHit(2, case_entry.chunk_id, rank, rank, 0.2, "persuasive", "cited_case", None,
                       earlier.passage.doc_id, earlier.passage.token_count)
        own = replace(self.own, hits=(*self.own.hits, hit), cited_case_count=1, appended_entries=(case_entry,))
        read = (earlier, new, bottom)
        result = carry.select(
            carry.Thread("cited", tuple(item.passage.chunk_id for item in read)), own,
            (*self.pool, case_entry), {item.passage.chunk_id: item for item in read}, frozenset(), matter={}, courts=None,
            tier_for=lambda court, precedential: authority_tier("caselaw", court, precedential, _JURISDICTION),
            budget=sum(hit.tokens for hit in own.hits) + new.passage.token_count,
        )
        self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0) | {"in_set": 1, "budget": 1})
        self.assertEqual(result.final_set.hits[:2], own.hits)
        self.assertEqual(result.final_set.cited_case_count, 1)
        self.assertEqual(result.final_set.carried_count, 1)
        self.assertEqual([(entry.chunk_id, entry.reserved, entry.pool_rank) for entry in result.final_set.appended_entries],
                         [(case_entry.chunk_id, "cited_case", rank), (new.passage.chunk_id, "carried", rank + 1)])

    def test_budget_exact_one_over_and_own_over_budget(self) -> None:
        first, second, third = candidate("large", 9), candidate("middle", 4), candidate("tail", 2)
        read = (first, second, third)
        ids = tuple(item.passage.chunk_id for item in read)
        exact = self.own_hit.tokens + sum(item.passage.token_count for item in read)
        for budget, survivors in ((exact, 3), (exact - 1, 2), (self.own_hit.tokens + first.passage.token_count, 1),
                                  (self.own_hit.tokens - 1, 0)):
            with self.subTest(budget=budget):
                result = self.choose(ids, read, budget=budget)
                self.assertEqual(result.final_set.hits[:1], self.own.hits)
                self.assertEqual([hit.chunk_id for hit in result.final_set.hits[1:]], list(ids[:survivors]))
                self.assertEqual(result.left_out["budget"], len(ids) - survivors)
                start = max(entry.pool_rank for entry in self.pool) + 1
                self.assertEqual([entry.pool_rank for entry in result.final_set.appended_entries], list(range(start, start + survivors)))
        unsupported = replace(self.own, hits=(), support_level="none")
        result = self.choose(ids, own=unsupported)
        self.assertEqual(result.final_set, unsupported)
        self.assertEqual(result.left_out, dict.fromkeys(carry.LEFT_OUT_REASONS, 0))

    def test_provenance_is_counts_and_words_only(self) -> None:
        thread = carry.Thread("held", (_FIRST, _SECOND))
        empty_counts = dict.fromkeys(carry.LEFT_OUT_REASONS, 0)
        self.assertEqual(carry.provenance_entry(thread, seated=0), {
            "state": "held", "thread_size": 2, "seated": 0, "left_out": empty_counts,
        })
        counts = empty_counts | {"budget": 1}
        entry = carry.provenance_entry(thread, seated=1, left_out=counts)
        self.assertEqual(entry, {"state": "held", "thread_size": 2, "seated": 1, "left_out": counts})
        counts["budget"] = 0
        self.assertEqual(entry["left_out"], empty_counts | {"budget": 1})
        self.assertNotIn(_FIRST, repr(entry))
        self.assertNotIn(_SECOND, repr(entry))
