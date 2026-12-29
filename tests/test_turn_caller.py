"""The turn's caller rule, its fail-closed re-check, and the floor, over a fake frontend adapter."""

import asyncio
import unittest
from dataclasses import replace
from itertools import product
from typing import cast
from unittest.mock import AsyncMock, Mock, call, patch

from gideon.turn import frontend
from gideon.turn.caller import (
    Caller,
    CallerRefusal,
    Denial,
    DenialReason,
    Floor,
    KnowledgeFailures,
    _knowledge_denial_reason,
    admit_caller,
)
from gideon.turn.generation import MATTERS_COLLECTION, TURN_COLLECTION
from gideon.turn.states import State

TOKEN = "fixture.session.secret"
BAD_TOKEN = "sk-fictitious-key"
USER_ID = "fixture-user"
KB_IDS = ("fixture-kb",)
FILES = tuple(f"feedface-0000-4000-8000-{i:012x}" for i in range(4))


class CallerRule(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = Mock()
        self.session = AsyncMock(return_value=(USER_ID, 200))
        self.knowledge = AsyncMock(return_value=(True, 200))
        self.file = AsyncMock(return_value=(True, 200, "settled"))
        self.enterContext(patch.object(frontend, "read_file", self.file))
        self.enterContext(patch.object(frontend, "read_session", self.session))
        self.enterContext(patch.object(frontend, "read_knowledge", self.knowledge))

    async def test_claim_token_and_named_ids_decide_admission(self) -> None:
        collections = frozenset({TURN_COLLECTION})
        empty_floor = Floor(collections, frozenset())
        named_floor = Floor(collections | {MATTERS_COLLECTION}, frozenset(KB_IDS))
        eval_caller = Caller("eval", None, empty_floor)
        verified_user = Caller("user", USER_ID, empty_floor)
        user_with_grant = Caller("user", USER_ID, named_floor)
        eval_with_grant = Caller("eval", USER_ID, named_floor)
        no_token = (State.CALLER_NOT_ADMITTED, None, None)
        malformed = (State.SESSION_NOT_VERIFIED, "session_token", None)
        no_token_with_kb = (State.CALLER_NOT_ADMITTED, None, Denial("no_session", None, None, KB_IDS, ()))
        malformed_with_kb = (
            State.SESSION_NOT_VERIFIED, "session_token", Denial("session_not_verified", None, "invalid", KB_IDS, ()),
        )
        for claim, token, named, expected in (
            ("eval", None, (), eval_caller),
            ("eval", BAD_TOKEN, (), eval_caller),
            ("eval", TOKEN, (), eval_caller),
            ("eval", None, KB_IDS, no_token_with_kb),
            ("eval", BAD_TOKEN, KB_IDS, malformed_with_kb),
            ("eval", TOKEN, KB_IDS, eval_with_grant),
            ("user", None, (), no_token),
            ("user", BAD_TOKEN, (), malformed),
            ("user", TOKEN, (), verified_user),
            ("user", None, KB_IDS, no_token_with_kb),
            ("user", BAD_TOKEN, KB_IDS, malformed_with_kb),
            ("user", TOKEN, KB_IDS, user_with_grant),
        ):
            with self.subTest(claim=claim, token=token, named=named):
                self.session.reset_mock()
                self.knowledge.reset_mock()
                if isinstance(expected, Caller):
                    result = await admit_caller(claim, token, named, self.client)
                    self.assertEqual(result, expected)
                    if named:
                        tenants = result.floor.tenants
                        assert tenants is not None
                        self.assertEqual(tenants.ids, named)
                    else:
                        self.assertIsNone(result.floor.tenants)
                else:
                    with self.assertRaises(CallerRefusal) as raised:
                        await admit_caller(claim, token, named, self.client)
                    failure = raised.exception
                    self.assertEqual((failure.state, failure.word, failure.denial), expected)

                if isinstance(expected, Caller) and expected.user_id is not None:
                    self.session.assert_awaited_once_with(self.client, token)
                else:
                    self.session.assert_not_called()
                if expected in (user_with_grant, eval_with_grant):
                    self.knowledge.assert_awaited_once_with(self.client, token, KB_IDS[0])
                else:
                    self.knowledge.assert_not_called()

    async def test_files_require_a_verified_session_even_for_eval_and_create_no_denial(self) -> None:
        self.session.return_value = (None, 401)
        for token, state in (
            (None, State.CALLER_NOT_ADMITTED), (BAD_TOKEN, State.SESSION_NOT_VERIFIED), (TOKEN, State.SESSION_NOT_VERIFIED),
        ):
            with self.assertRaises(CallerRefusal) as raised:
                await admit_caller("eval", token, (), self.client, file_ids=FILES)
            self.assertEqual(raised.exception.state, state)
            self.assertIsNone(raised.exception.denial)
        self.file.assert_not_called()

    async def test_file_checks_share_the_knowledge_deadline_and_keep_only_timely_confirmations_in_order(self) -> None:
        started = asyncio.Event()
        answered = asyncio.Event()

        async def knowledge(*args: object) -> tuple[bool, int]:
            await started.wait()
            answered.set()
            return True, 200

        async def read(_client: object, _token: str, file_id: str) -> tuple[bool, int, frontend.FileStatus | None]:
            if file_id == FILES[0]:
                await answered.wait()
                return True, 200, "pending"
            if file_id == FILES[1]:
                return False, 404, None
            if file_id == FILES[2]:
                started.set()
                return True, 200, "failed"
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return True, 200, "settled"
            raise AssertionError("The stalled check unexpectedly resumed.")

        self.file.side_effect = read
        self.knowledge.side_effect = knowledge
        result = await admit_caller("eval", TOKEN, KB_IDS, self.client, file_ids=FILES, timeout=0.1)
        self.assertEqual(result.confirmed, ((FILES[0], "pending"), (FILES[2], "failed")))
        self.assertEqual(result.unconfirmed, 2)
        self.assertEqual(result.floor.granted, frozenset(KB_IDS))
        self.assertEqual(result.kind, "eval")
        self.file.assert_has_awaits([call(self.client, TOKEN, file_id) for file_id in FILES], any_order=True)

    async def test_an_unanswered_file_alone_neither_refuses_nor_grants_matter_access(self) -> None:
        async def stalled(*args: object) -> None:
            await asyncio.Future()

        self.file.side_effect = stalled
        result = await admit_caller("user", TOKEN, (), self.client, file_ids=FILES, timeout=0.05)
        self.assertEqual((result.confirmed, result.unconfirmed), ((), len(FILES)))
        self.assertIsNone(result.floor.tenants)
        self.assertNotIn(MATTERS_COLLECTION, result.floor.collections)

    async def test_file_failures_never_join_a_knowledge_denial(self) -> None:
        self.file.return_value = (False, 403, None)
        self.knowledge.return_value = (False, 503)
        with self.assertRaises(CallerRefusal) as raised:
            await admit_caller("user", TOKEN, KB_IDS, self.client, file_ids=FILES)
        self.assertEqual(raised.exception.denial, Denial("frontend_unavailable", USER_ID, None, KB_IDS, ((KB_IDS[0], 503),)))

    async def test_only_the_bound_documents_join_the_floor_and_ids_stay_out_of_reprs(self) -> None:
        for named in ((), KB_IDS):
            result = await admit_caller("user", TOKEN, named, self.client, file_ids=FILES)
            self.assertEqual(result.confirmed, tuple((file_id, "settled") for file_id in FILES))
            self.assertEqual(result.unconfirmed, 0)
            self.assertIsNone(result.floor.session)
            doc_id = "feedface" * 8
            floor = result.floor.with_session("fixture-chat", (doc_id,))
            self.assertEqual(floor.granted, frozenset((*named, "session:fixture-chat")))
            self.assertIn(MATTERS_COLLECTION, floor.collections)
            tenants = floor.tenants
            assert tenants is not None
            self.assertEqual(tenants.restriction, ("session:fixture-chat", (doc_id,)))
            for value in (result, floor, tenants):
                for secret in (*FILES, USER_ID, TOKEN, *named, "fixture-chat", doc_id):
                    self.assertNotIn(secret, repr(value))

    async def test_failed_session_reply_is_kept_only_for_a_request_naming_knowledge(self) -> None:
        cases: tuple[tuple[frontend.ReplyWord, DenialReason, State, str], ...] = (
            (401, "session_not_verified", State.SESSION_NOT_VERIFIED, "session_token"),
            ("invalid", "session_not_verified", State.SESSION_NOT_VERIFIED, "session_token"),
            (503, "frontend_unavailable", State.FRONTEND_UNAVAILABLE, "admission"),
            ("none", "frontend_unavailable", State.FRONTEND_UNAVAILABLE, "admission"),
        )
        for reply, reason, state, word in cases:
            for named in ((), KB_IDS):
                with self.subTest(reply=reply, named=named):
                    self.session.return_value = (None, reply)
                    with self.assertRaises(CallerRefusal) as raised:
                        await admit_caller("user", TOKEN, named, self.client)
                    error = raised.exception
                    self.assertEqual((error.state, error.word), (state, word))
                    self.assertEqual(error.denial, Denial(reason, None, reply, named, ()) if named else None)
                    self.knowledge.assert_not_called()

    async def test_all_reads_run_concurrently_and_failures_keep_named_order(self) -> None:
        first, granted, last = "fixture-first", "fixture-granted", "fixture-last"
        named = (first, granted, last)
        later_answered = asyncio.Event()

        async def reply(_client: object, _token: str, kb_id: str) -> tuple[bool, frontend.ReplyWord]:
            if kb_id == first:
                await later_answered.wait()
                return False, 401
            if kb_id == last:
                later_answered.set()
                return False, 404
            return True, 200

        self.knowledge.side_effect = reply
        with self.assertRaises(CallerRefusal) as raised:
            await admit_caller("user", TOKEN, named, self.client)
        self.assertEqual(self.knowledge.await_count, len(named))
        self.knowledge.assert_has_awaits([call(self.client, TOKEN, kb_id) for kb_id in named], any_order=True)
        error = raised.exception
        self.assertEqual((error.state, error.status, error.word), (State.KB_ACCESS_DENIED, 403, "kb_ids"))
        self.assertEqual(error.denial, Denial("kb_not_readable", USER_ID, None, named, ((first, 401), (last, 404))))
        self.assertNotIn(first, repr(error.to_body()))
        self.assertNotIn("kb_not_readable", repr(error.to_body()))

    async def test_knowledge_denial_takes_priority_over_an_unavailable_reply(self) -> None:
        forbidden, offline = "fixture-forbidden", "fixture-offline"
        unavailable_replies: tuple[frontend.ReplyWord, ...] = (503, "none")
        for denied_reply, unavailable_reply, named in product(
            (401, 403), unavailable_replies, ((forbidden, offline), (offline, forbidden)),
        ):
            with self.subTest(denied_reply=denied_reply, unavailable_reply=unavailable_reply, named=named):
                replies = {forbidden: denied_reply, offline: unavailable_reply}
                failures = tuple((kb_id, replies[kb_id]) for kb_id in named)
                self.knowledge.side_effect = [(False, reply) for _, reply in failures]
                with self.assertRaises(CallerRefusal) as raised:
                    await admit_caller("user", TOKEN, named, self.client)
                error = raised.exception
                self.assertEqual((error.state, error.status, error.word), (State.KB_ACCESS_DENIED, 403, "kb_ids"))
                self.assertEqual(error.denial, Denial("kb_not_readable", USER_ID, None, named, failures))

    async def test_only_unavailable_knowledge_replies_refuse_as_an_outage(self) -> None:
        offline, unanswered = "fixture-offline", "fixture-unanswered"
        named = (offline, unanswered)
        self.knowledge.side_effect = [(False, 503), (False, "none")]
        with self.assertRaises(CallerRefusal) as raised:
            await admit_caller("user", TOKEN, named, self.client)
        error = raised.exception
        self.assertEqual((error.state, error.status, error.word), (State.FRONTEND_UNAVAILABLE, 503, "admission"))
        failures: KnowledgeFailures = ((offline, 503), (unanswered, "none"))
        self.assertEqual(error.denial, Denial("frontend_unavailable", USER_ID, None, named, failures))

    async def test_knowledge_deadline_keeps_a_denial_beside_an_unanswered_read(self) -> None:
        forbidden, unanswered = "fixture-forbidden", "fixture-unanswered"
        named = (forbidden, unanswered)
        for denied_reply in (401, 403):
            with self.subTest(denied_reply=denied_reply):
                async def reply(
                    _client: object, _token: str, kb_id: str, denied: int = denied_reply,
                ) -> tuple[bool, frontend.ReplyWord]:
                    if kb_id == unanswered:
                        await asyncio.Future()
                    return False, denied

                self.knowledge.side_effect = reply
                with self.assertRaises(CallerRefusal) as raised:
                    await admit_caller("user", TOKEN, named, self.client, timeout=0.05)
                error = raised.exception
                self.assertEqual((error.state, error.status, error.word), (State.KB_ACCESS_DENIED, 403, "kb_ids"))
                failures: KnowledgeFailures = ((forbidden, denied_reply), (unanswered, "none"))
                self.assertEqual(error.denial, Denial("kb_not_readable", USER_ID, None, named, failures))

    async def test_knowledge_deadline_keeps_each_answered_failure_and_marks_unanswered_ids(self) -> None:
        granted, slow, offline = "fixture-granted", "fixture-slow", "fixture-offline"
        named = (granted, slow, offline)
        finished = asyncio.Event()

        async def reply(_client: object, _token: str, kb_id: str) -> tuple[bool, frontend.ReplyWord]:
            if kb_id == slow:
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    finished.set()
                    return False, 404  # A result arriving during cancellation missed the deadline.
            return (True, 200) if kb_id == granted else (False, 503)

        self.knowledge.side_effect = reply
        with self.assertRaises(CallerRefusal) as raised:
            await admit_caller("eval", TOKEN, named, self.client, timeout=0.05)
        self.session.assert_awaited_once_with(self.client, TOKEN)
        self.assertEqual(self.knowledge.await_count, len(named))
        self.knowledge.assert_has_awaits([call(self.client, TOKEN, kb_id) for kb_id in named], any_order=True)
        self.assertTrue(finished.is_set())
        error = raised.exception
        self.assertEqual((error.state, error.word), (State.FRONTEND_UNAVAILABLE, "admission"))
        self.assertEqual(error.denial, Denial("frontend_unavailable", USER_ID, None, named, ((slow, "none"), (offline, 503))))

    async def test_session_deadline_refuses_before_any_knowledge_read(self) -> None:
        async def stalled(_client: object, _token: str) -> None:
            await asyncio.Future()

        async def late(_client: object, _token: str) -> tuple[str, int]:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return USER_ID, 200
            raise AssertionError("The stalled session unexpectedly resumed.")

        for answer in (stalled, late):
            self.session.side_effect = answer
            for named in ((), KB_IDS):
                with self.subTest(answer=answer.__name__, named=named):
                    with self.assertRaises(CallerRefusal) as raised:
                        await admit_caller("user", TOKEN, named, self.client, timeout=0)
                    error = raised.exception
                    self.assertEqual((error.state, error.word), (State.FRONTEND_UNAVAILABLE, "admission"))
                    self.assertEqual(error.denial, Denial("frontend_unavailable", None, "none", named, ()) if named else None)
                    self.knowledge.assert_not_called()

    def test_knowledge_deadline_with_no_failed_reads_refuses_as_an_outage(self) -> None:
        self.assertEqual(_knowledge_denial_reason(()), "frontend_unavailable")

    async def test_admission_values_keep_grants_and_leave_the_token_out_of_reprs(self) -> None:
        named = (*KB_IDS, "fixture-second-kb")
        result = await admit_caller("user", TOKEN, named, self.client)
        self.assertEqual(result.floor.collections, frozenset({TURN_COLLECTION, MATTERS_COLLECTION}))
        tenants = result.floor.tenants
        assert tenants is not None
        self.assertEqual(tenants.ids, tuple(sorted(named)))
        self.assertEqual(result.floor.granted, frozenset(named))

        self.knowledge.return_value = (False, 401)
        with self.assertRaises(CallerRefusal) as raised:
            await admit_caller("user", TOKEN, named, self.client)
        error = raised.exception
        self.assertIsNotNone(error.denial)
        for value in (result, result.floor, error.denial, error):
            self.assertNotIn(TOKEN, repr(value))


class DenialVocabulary(unittest.TestCase):
    def test_outside_reason_and_reply_words_are_refused(self) -> None:
        valid = Denial("kb_not_readable", USER_ID, None, KB_IDS, ((KB_IDS[0], 401),))
        with self.assertRaisesRegex(ValueError, "Unknown denial reason"):
            replace(valid, reason=cast(DenialReason, TOKEN))
        for value in (TOKEN, True, 99, 1000, 401.0):
            with self.subTest(value=value):
                reply = cast(frontend.ReplyWord, value)
                with self.assertRaisesRegex(ValueError, "Invalid session reply word"):
                    replace(valid, session_reply=reply)
                with self.assertRaisesRegex(ValueError, "Invalid knowledge-base reply word"):
                    replace(valid, failures=((KB_IDS[0], reply),))
