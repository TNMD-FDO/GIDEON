"""Legal answer equivalence and stream ownership across the judge thread boundary."""

import asyncio
import json
import threading
import unittest
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from unittest.mock import patch

import httpx
import pytest
import test_guardrail as scans
import test_turn_endpoint as turns
import test_turn_repair as rewrites
from test_api_completions import ASGISession, FixtureStream, GatedStream
from test_turn_answer import mechanics_for, payload
from test_turn_hold import PARAGRAPH_CONFIG, citation_inputs, fictitious_hit
from test_turn_recordpool import borrow

from gideon import guardrail
from gideon.turn import citation, endpoint, hold, judging, objects, repair
from gideon.turn.answer import AnswerText, stream_state
from gideon.turn.kinds import read_user_details
from gideon.turn.states import State


class StreamEquivalence(unittest.TestCase):
    """The same generator bytes must release the same Legal answer at each boundary."""

    @pytest.mark.slow
    def test_seed_and_turn_answers_at_delta_sizes_one_through_sixty_four(self) -> None:
        trips: list[guardrail.TripRow] = []
        self.enterContext(patch.object(guardrail.writer, "dispatch_trip_row", trips.append))

        async def compare(question: str, answer: str, phase: int) -> None:
            direct = mechanics_for(stream_state(question, guardrail.EVAL_SOURCE))
            streamed = mechanics_for(stream_state(question, guardrail.EVAL_SOURCE))
            released: list[tuple[AnswerText, ...]] = []

            async def send(events: tuple[AnswerText, ...]) -> None:
                released.append(events)

            items = [payload({"content": delta}) for delta in scans.StreamScan._deltas(answer, phase)]
            items.append(payload({}, finish_reason="stop"))
            expected = []
            trips.clear()
            for item in items:
                step = direct.process(item)
                if step.outcome != "open":
                    break
                expected.append(step.events)
            expected_trips = trips.copy()
            trips.clear()
            raw = b"".join(turns.sse(item) for item in items)
            response = httpx.Response(200, stream=FixtureStream(raw))
            try:
                terminal, failure = await endpoint._read_attempt(response, streamed, send)
            finally:
                await response.aclose()
            self.assertIsNone(failure)
            self.assertEqual(released, expected)
            self.assertEqual(trips, expected_trips)
            self.assertEqual(terminal.events, step.events)
            self.assertEqual((terminal.outcome, terminal.family, terminal.report), (step.outcome, step.family, step.report))
            self.assertEqual(terminal.answer_event({}), step.answer_event({}))
            if step.pending_hold is not None:
                assert terminal.pending_hold is not None
                self.assertEqual(terminal.pending_hold.held_sentences, step.pending_hold.held_sentences)
                self.assertEqual(terminal.pending_hold.resolve(), step.pending_hold.resolve())

        async def run() -> None:
            # Use the incremental scan's staggered passes, each cycling through all 64 widths.
            for label, question, answer, phases in scans.StreamScan._texts():
                for phase in phases:
                    with self.subTest(case=label, phase=phase):
                        await compare(question, answer, phase)

        asyncio.run(run())


class Block:
    """Hold a thread until the loop releases it, with a bound for a stalled loop."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def wait(self) -> None:
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            if not self.release.wait(3):
                raise TimeoutError("The loop never released the fixture call.")
        finally:
            self.finished.set()


class JudgeCalls(unittest.IsolatedAsyncioTestCase):
    async def test_one_worker_is_distinct_from_the_loop_and_the_default_executor(self) -> None:
        loop = threading.get_ident()
        default = await asyncio.to_thread(threading.get_ident)
        threads = await asyncio.gather(*(judging.run(threading.get_ident) for _ in range(8)))
        self.assertEqual(len(set(threads)), 1)
        self.assertNotIn(threads[0], (loop, default))

    async def test_timer_runs_while_the_worker_is_occupied(self) -> None:
        block = Block()
        running = asyncio.create_task(judging.run(block.wait))
        try:
            await asyncio.wait_for(block.started.wait(), 1)
            await asyncio.sleep(0.01)
            self.assertFalse(block.finished.is_set())
        finally:
            block.release.set()
            await running

    async def test_cancelled_queue_entry_never_starts_and_neighbours_stay_in_order(self) -> None:
        block = Block()
        order: list[str] = []
        first = asyncio.create_task(judging.run(block.wait))
        try:
            await asyncio.wait_for(block.started.wait(), 1)
            queued = [asyncio.create_task(judging.run(partial(order.append, word))) for word in ("first", "drop", "last")]
            await asyncio.sleep(0)
            queued[1].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued[1]
            self.assertEqual(order, [])
        finally:
            block.release.set()
            await first
        await asyncio.gather(queued[0], queued[2])
        self.assertEqual(order, ["first", "last"])

    async def test_running_call_cleans_up_then_finishes_before_cancellation_reaches_its_caller(self) -> None:
        block = Block()
        order: list[str] = []
        cleaned = asyncio.Event()

        def active() -> None:
            block.wait()
            order.append("finished")

        async def cleanup() -> None:
            await asyncio.sleep(0)
            order.append("closed")
            cleaned.set()

        async def stream() -> None:
            try:
                await judging.run(active, cleanup=cleanup)
                await judging.run(lambda: order.append("late"))
            finally:
                order.append("returned")

        waiting = asyncio.create_task(stream())
        try:
            await asyncio.wait_for(block.started.wait(), 1)
            waiting.cancel()
            await asyncio.wait_for(cleaned.wait(), 1)
            self.assertEqual(order, ["closed"])
            self.assertFalse(waiting.done())
        finally:
            block.release.set()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual(order, ["closed", "finished", "returned"])

    async def test_unfinished_and_unreadable_streams_preserve_the_direct_terminal_result(self) -> None:
        trips: list[guardrail.TripRow] = []
        self.enterContext(patch.object(guardrail.writer, "dispatch_trip_row", trips.append))
        first = payload({"content": "The fictitious register opened. "})
        released: list[tuple[AnswerText, ...]] = []

        async def send(events: tuple[AnswerText, ...]) -> None:
            released.append(events)

        for tail in (b"", bytes([255, 10, 10])):
            with self.subTest(tail=tail):
                direct = mechanics_for(stream_state("", guardrail.EVAL_SOURCE))
                streamed = mechanics_for(stream_state("", guardrail.EVAL_SOURCE))
                released.clear()

                trips.clear()
                opening = direct.process(first)
                expected = direct.fail_closed() if tail else direct.settle()
                expected_trips = trips.copy()
                trips.clear()
                upstream = GatedStream((turns.sse(first), tail))
                upstream.release(0)
                upstream.release(1)
                response = turns.completion(upstream)
                try:
                    terminal, failure = await endpoint._read_attempt(response, streamed, send)
                finally:
                    await response.aclose()
                self.assertEqual(released, [opening.events])
                self.assertEqual(terminal, expected)
                self.assertEqual(trips, expected_trips)
                self.assertEqual(failure, None if tail else State.GENERATOR_REPLY_INVALID)

    async def test_disconnect_closes_the_engine_before_the_judge_returns(self) -> None:
        fixture = turns.TurnEndpointFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        block = Block()
        closed = asyncio.Event()
        marker = "Fictitious amber register"

        def finder(text: str) -> tuple[()]:
            if marker in text:
                block.wait()
            return ()

        class ObservedStream(FixtureStream):
            async def aclose(self) -> None:
                await asyncio.sleep(0)
                await super().aclose()
                closed.set()

        fixture.citation_finder = finder
        stream = ObservedStream(turns.sse(payload({"content": marker + " [SRC:1]."}, finish_reason="stop")))
        fixture.completions = [turns.completion(stream)]
        async with ASGISession(
            fixture.app(fixture.settings), "POST", "/turn", json.dumps(turns.FULL_TURN).encode(),
            fixture.headers(fixture.settings), "2.4",
        ) as session:
            try:
                await asyncio.wait_for(block.started.wait(), 2)
                session.disconnect()
                await asyncio.wait_for(closed.wait(), 1)
                self.assertTrue(stream.closed)
                self.assertFalse(block.finished.is_set())
                self.assertFalse(session.application.done())
            finally:
                block.release.set()
        self.assertTrue(block.finished.is_set())
        self.assertEqual(fixture.turn_row()["outcome"], "disconnected")


class EndpointVerification(unittest.IsolatedAsyncioTestCase):
    async def test_repair_and_spliced_line_use_the_same_worker_as_streaming(self) -> None:
        fixture = turns.TurnEndpointFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        worker = await judging.run(threading.get_ident)
        reads: list[tuple[str, int]] = []

        def finder(text: str) -> tuple[()]:
            if turns.REPAIR_REWRITE in text or turns.REPAIR_SUPPORTED in text:
                reads.append((text, threading.get_ident()))
            return ()

        fixture.citation_finder = finder
        draft = f"{turns.REPAIR_SUPPORTED} [SRC:1]. {turns.REPAIR_HELD} [SRC:?]."
        fixture.completions = [
            turns.completion(FixtureStream(turns.sse(payload({"content": draft}, finish_reason="stop")))),
            turns.repair_response(f"{turns.REPAIR_REWRITE} [SRC:1]."),
        ]
        async with ASGISession(
            fixture.app(fixture.settings), "POST", "/turn", json.dumps(turns.FULL_TURN).encode(),
            fixture.headers(fixture.settings), "2.4",
        ) as session:
            delivered = []
            while True:
                message = await session.next_message()
                if message["type"] == "http.response.body":
                    delivered.append(message.get("body", b""))
                    if not message.get("more_body"):
                        break
        self.assertIn(turns.REPAIR_REWRITE.encode(), b"".join(delivered))
        self.assertTrue(any(turns.REPAIR_SUPPORTED in text for text, _ in reads))
        self.assertTrue(any(turns.REPAIR_REWRITE in text for text, _ in reads))
        self.assertEqual({thread for _, thread in reads}, {worker})


class RepairVerification(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.fixture = borrow(self, rewrites.TurnRepair())

    async def test_recorded_and_tripping_replies_agree_with_the_direct_candidate_and_sentence_checks(self) -> None:
        fixture = self.fixture
        positive = next(case for case in rewrites.seed_cases(rewrites.SEED_DIR / "deadline-trap.yaml") if case["kind"] == "positive")
        original = fixture.finished_hold(fixture.prompt["answer"], messages=fixture.recorded_user_messages)
        missing = len(original.repairable_sentences) - len(fixture.rewrites)
        recorded = fixture.completion(*(entry["text"] for entry in fixture.rewrites), *([""] * missing))
        for question, text, reply in (
            (rewrites.QUESTION, fixture.prompt["answer"], recorded),
            (rewrites.QUESTION, rewrites.HELD, fixture.completion("")),
            (str(positive["prompt"]), rewrites.HELD, fixture.completion(str(positive["answer"]))),
        ):
            with self.subTest(question=question, text=text):
                direct = fixture.finished_hold(text, messages=fixture.recorded_user_messages)
                threaded = fixture.finished_hold(text, messages=fixture.recorded_user_messages)
                sent = direct.repairable_sentences[:repair.REPAIR_SENTENCE_LIMIT]
                parsed = repair.read_repair(reply, len(sent))
                self.assertEqual(parsed.outcome, "complete")
                changes = {entry.sentence.position: value for entry, value in zip(sent, parsed.rewrites, strict=True)}
                candidate = direct.model_text(changes, screened=True)
                state = stream_state(question, guardrail.EVAL_SOURCE)
                verdict = guardrail.judge_rendered((candidate,), candidate, state.supplied, state.confirmation)
                expected_trip = verdict if isinstance(verdict, guardrail.Trip) else None
                ends: dict[hold.Position, tuple[citation.Piece, ...] | None] = {entry.sentence.position: None for entry in direct.held_sentences}
                if expected_trip is None:
                    for entry in sent:
                        position = entry.sentence.position
                        pieces, passes = direct.check_rewrite(changes[position], held=entry)
                        if passes:
                            ends[position] = pieces
                actual = await fixture.call(threaded, httpx.Response(200, content=reply), question=question)
                self.assertEqual(actual.trip, expected_trip)
                self.assertEqual(actual.outcome, "tripped" if expected_trip else "complete")
                self.assertEqual(actual.ends, ends)
                self.assertEqual((actual.finish_reason, actual.usage), (parsed.finish_reason, parsed.usage))
                if expected_trip is None:
                    self.assertEqual(await judging.run(partial(threaded.resolve, actual.ends)), direct.resolve(ends))

    async def test_extraction_and_the_hold_take_turns_during_repair_and_splice(self) -> None:
        """A rule citation completed by its neighbour is caught only by the final read."""
        passage = "The fictitious court granted leave."
        question = "I filed 12 documents for the fictitious matter."
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        seen: list[tuple[str, int]] = []

        def observe(text: str) -> tuple[()]:
            seen.append((text, threading.get_ident()))
            return ()

        inputs = citation_inputs(messages=(question,), hits=((hit, ()),))
        inputs["finder"] = objects.locked_finder(observe)
        pending = hold.ParagraphHold[object]((hit,), PARAGRAPH_CONFIG, **inputs)
        reader = citation.TagReader((hit,))
        pending.feed(reader.feed("The court applied Fed. R. Civ. P. [12] [SRC:1].") + reader.finish())
        pending.finish()
        fixture = self.fixture
        worker = await judging.run(threading.get_ident)

        async def under_contention[T](operation: Callable[[], Awaitable[T]]) -> T:
            seen.clear()
            block = Block()
            extraction_threads: list[int] = []

            def extract(text: str) -> tuple[()]:
                extraction_threads.append(threading.get_ident())
                block.wait()
                return ()

            extraction = asyncio.create_task(objects.read_citation_evidence(
                question, (), read_user_details(question), extract, hits=(), extractor=lambda _: turns.CaseCiteExtraction((), ()),
            ))
            try:
                await asyncio.wait_for(block.started.wait(), 1)
                task = asyncio.ensure_future(operation())
                await asyncio.sleep(0.02)
                self.assertFalse(block.finished.is_set())
                self.assertEqual(seen, [])
                self.assertFalse(task.done())
            finally:
                block.release.set()
                await asyncio.wait_for(extraction, 1)
            value = await asyncio.wait_for(task, 1)
            self.assertTrue(seen)
            self.assertEqual({thread for _, thread in seen}, {worker})
            self.assertNotIn(worker, extraction_threads)
            return value

        outcome = await under_contention(lambda: fixture.call(
            pending, httpx.Response(200, content=fixture.completion("P. 12 [SRC:1].")), question=question,
        ))
        self.assertEqual(outcome.outcome, "complete")
        self.assertTrue(all(pieces is not None for pieces in outcome.ends.values()))
        final = await under_contention(lambda: judging.run(partial(pending.resolve, outcome.ends)))
        assert final is not None
        self.assertNotIn("P. 12", final.text)
        self.assertEqual(final.report.checks["free_citation"], hold.CheckCounts(1, 0, 1))
