"""Contracts for eval case scheduling, replay, and the shared stop deadline."""

import io
import signal
import threading
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from types import FrameType
from unittest.mock import Mock, patch

from test_render import inputs

from gideon.evaluation import width, window
from gideon.evaluation.turns.run import STOP_SWEEP_SECONDS
from gideon.host.render.systemd import NightlyServiceArtifact


class OrderedMap(unittest.TestCase):
    def test_width_one_runs_inline_with_the_original_sinks(self) -> None:
        caller = threading.current_thread()
        events: list[str] = []
        progress, keep = events.append, events.append
        items = ("fictitious pear", "fictitious plum")

        def checkpoint() -> None:
            self.assertIs(threading.current_thread(), caller)
            events.append("checkpoint")

        def work(item: str, recorder: width.Recorder[str], check: Callable[[], None]) -> str:
            self.assertIs(threading.current_thread(), caller)
            self.assertIs(recorder.progress, progress)
            self.assertIs(recorder.keep, keep)
            recorder.progress(f"progress {item}")
            check()
            assert recorder.keep is not None
            recorder.keep(f"keep {item}")
            return item.upper()

        with patch.object(width, "ThreadPoolExecutor") as executor:
            results = width.ordered_map(
                items, work, width=1, checkpoint=checkpoint, progress=progress, keep=keep,
            )
        executor.assert_not_called()
        self.assertEqual(results, [item.upper() for item in items])
        self.assertEqual(events, [
            event for item in items
            for event in ("checkpoint", f"progress {item}", "checkpoint", f"keep {item}")
        ])

    def test_work_refills_slots_and_replays_the_finished_prefix_on_the_caller(self) -> None:
        items = ("fictitious pear", "fictitious plum", "fictitious peach")
        first, second, third = items
        limit = 2
        caller = threading.current_thread()
        first_started, third_started, second_replayed = (threading.Event() for _ in items)
        lock = threading.Lock()
        active = 0
        peak = 0
        fetched: list[str] = []
        admitted: list[str] = []
        replayed: list[str] = []
        replayed_at_third_start: list[str] = []

        def source() -> Iterator[str]:
            for item in items:
                self.assertIs(threading.current_thread(), caller)
                fetched.append(item)
                yield item

        def checkpoint() -> None:
            self.assertIs(threading.current_thread(), caller)
            with lock:
                admitted.append(fetched[-1])

        def progress(line: str) -> None:
            self.assertIs(threading.current_thread(), caller)
            replayed.append(line)
            if line == f"end {second}":
                second_replayed.set()

        def keep(turn: str) -> None:
            self.assertIs(threading.current_thread(), caller)
            replayed.append(turn)

        def work(item: str, recorder: width.Recorder[str], _check: Callable[[], None]) -> str:
            nonlocal active, peak
            with lock:
                self.assertIn(item, admitted)
                active += 1
                peak = max(active, peak)
            try:
                recorder.progress(f"start {item}")
                if item == first:
                    first_started.set()
                    third_started.wait()
                elif item == second:
                    first_started.wait()
                else:
                    replayed_at_third_start.extend(replayed)
                    third_started.set()
                    second_replayed.wait()
                assert recorder.keep is not None
                recorder.keep(f"keep {item}")
                recorder.progress(f"end {item}")
                return item.upper()
            finally:
                with lock:
                    active -= 1

        results = width.ordered_map(
            source(), work, width=limit, checkpoint=checkpoint, progress=progress, keep=keep,
        )
        self.assertEqual(peak, limit)
        self.assertEqual(admitted, list(items))
        self.assertEqual(replayed_at_third_start, [])
        self.assertEqual(results, [item.upper() for item in items])
        self.assertEqual(replayed, [
            event for item in items for event in (f"start {item}", f"keep {item}", f"end {item}")
        ])

    def test_caller_checkpoint_can_refuse_submission_and_drains_prior_work(self) -> None:
        caller = threading.current_thread()
        ended = threading.Event()
        refused = threading.Event()
        end = datetime(2037, 1, 2, tzinfo=UTC)
        clock = Mock(return_value=end - timedelta(seconds=1))
        error = window.WindowOverrun(end)
        items = ("fictitious pear", "fictitious plum", "fictitious peach")
        checks: list[None] = []
        progress: list[str] = []

        def checkpoint() -> None:
            self.assertIs(threading.current_thread(), caller)
            if checks:
                ended.wait()
            checks.append(None)
            if clock() >= end:
                refused.set()
                raise error

        def work(item: str, recorder: width.Recorder[str], _check: Callable[[], None]) -> str:
            self.assertIsNone(recorder.keep)
            clock.return_value = end
            ended.set()
            refused.wait()
            recorder.progress(item)
            return item

        with self.assertRaises(window.WindowOverrun) as caught:
            width.ordered_map(items, work, width=2, checkpoint=checkpoint, progress=progress.append)
        self.assertIs(caught.exception, error)
        self.assertEqual(progress, list(items[:1]))
        self.assertEqual(len(checks), 2)

    def test_worker_exception_during_admission_raises_the_first_in_item_order(self) -> None:
        items = ("fictitious pear", "fictitious plum", "fictitious peach")
        earlier, later, next_item = items
        errors = {item: ValueError(item) for item in items}
        checking_next, later_failed = threading.Event(), threading.Event()
        submissions: list[str] = []
        checks: list[None] = []
        progress: list[str] = []

        def checkpoint() -> None:
            checks.append(None)
            if len(checks) == len(items):
                checking_next.set()
                later_failed.wait()

        def work(item: str, recorder: width.Recorder[str], _check: Callable[[], None]) -> str:
            recorder.progress(item)
            if item == earlier:
                later_failed.wait()
            elif item == later:
                checking_next.wait()
            raise errors[item]

        with ThreadPoolExecutor(max_workers=len(items)) as executor:
            submit = executor.submit

            def observe_submit(
                fn: Callable[[str, width.Recorder[str]], str], item: str, recorder: width.Recorder[str],
            ) -> Future[str]:
                submissions.append(item)
                future = submit(fn, item, recorder)
                if item == later:
                    future.add_done_callback(lambda _: later_failed.set())
                return future

            with (
                patch.object(executor, "submit", side_effect=observe_submit),
                patch.object(width, "ThreadPoolExecutor", return_value=executor),
                self.assertRaises(ValueError) as caught,
            ):
                width.ordered_map(
                    items, work, width=len(items), checkpoint=checkpoint, progress=progress.append,
                )
        self.assertIs(caught.exception, errors[earlier])
        self.assertEqual(submissions, [item for item in items if item != next_item])
        self.assertEqual(progress, [earlier])


class Stopping(unittest.TestCase):
    def setUp(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.addCleanup(width.reset_stop)

    def test_stop_checkpoints_close_during_sweep_and_drain_waits_for_return(self) -> None:
        items = ("fictitious turn", "fictitious grade", "fictitious unsubmitted case")
        turn, grade, _ = items
        in_flight = (turn, grade)
        started = {item: threading.Event() for item in in_flight}
        finish_turn, finish_grade, refused, returned = (threading.Event() for _ in range(4))
        clock = Mock(return_value=123.0)
        sends: list[str] = []
        reraised: list[tuple[int, bool]] = []
        waited: list[float] = []

        def work(item: str, _recorder: width.Recorder[str], check: Callable[[], None]) -> str:
            sends.append(item)
            started[item].set()
            if item == turn:
                finish_turn.wait()
                try:
                    check()
                except width.StopRequested:
                    refused.set()
                    raise
                sends.append("fictitious follow-up")
            else:
                finish_grade.wait()
                returned.set()
            return item

        def sweep(signum: int, _frame: FrameType | None) -> None:
            finish_turn.set()
            refused.wait()
            clock.return_value += STOP_SWEEP_SECONDS
            width.drain()
            reraised.append((signum, returned.is_set()))

        condition_wait = width._stop.condition.wait

        def release_during_wait(remaining: float) -> bool:
            waited.append(remaining)
            finish_grade.set()
            return condition_wait()

        signal.signal(signal.SIGTERM, sweep)
        signal.signal(signal.SIGINT, sweep)
        output = io.StringIO()
        with ThreadPoolExecutor(max_workers=1) as caller:
            with width.stopping(monotonic=clock):
                outcome = caller.submit(
                    width.ordered_map, items, work, width=len(in_flight),
                    checkpoint=lambda: None, progress=self.fail,
                )
                try:
                    for latch in started.values():
                        latch.wait()
                    with (
                        redirect_stdout(output),
                        patch.object(width._stop.condition, "wait", side_effect=release_during_wait),
                    ):
                        signal.raise_signal(signal.SIGTERM)
                finally:
                    finish_turn.set()
                    finish_grade.set()
            with self.assertRaises(width.StopRequested):
                outcome.result()

        self.assertCountEqual(sends, in_flight)
        self.assertEqual(set(waited), {width.STOP_DEADLINE_SECONDS - STOP_SWEEP_SECONDS})
        self.assertEqual(reraised, [(signal.SIGTERM, True)])
        self.assertEqual(output.getvalue(), "")
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.assertIs(signal.getsignal(sig), sweep)

    def test_drain_counts_unreturned_requests_at_the_shared_deadline(self) -> None:
        self._assert_drain_count(sweep_seconds=STOP_SWEEP_SECONDS)

    def test_drain_counts_unreturned_requests_when_the_sweep_used_the_deadline(self) -> None:
        self._assert_drain_count(sweep_seconds=width.STOP_DEADLINE_SECONDS)

    def _assert_drain_count(self, *, sweep_seconds: float) -> None:
        items = ("fictitious turn", "fictitious grade")
        start = 123.0
        clock = Mock(return_value=start)
        started = {item: threading.Event() for item in items}
        release = threading.Event()
        output = io.StringIO()
        before_reraise: list[tuple[int, str]] = []

        def work(item: str, _recorder: width.Recorder[str], _check: Callable[[], None]) -> str:
            started[item].set()
            release.wait()
            return item

        def sweep(signum: int, _frame: FrameType | None) -> None:
            clock.return_value += sweep_seconds
            width.drain()
            before_reraise.append((signum, output.getvalue()))

        def reach_deadline(_remaining: float) -> bool:
            clock.return_value = start + width.STOP_DEADLINE_SECONDS
            return False

        signal.signal(signal.SIGTERM, sweep)
        signal.signal(signal.SIGINT, sweep)
        with ThreadPoolExecutor(max_workers=1) as caller:
            with width.stopping(monotonic=clock):
                outcome = caller.submit(
                    width.ordered_map, items, work, width=len(items),
                    checkpoint=lambda: None, progress=self.fail,
                )
                try:
                    for latch in started.values():
                        latch.wait()
                    with (
                        redirect_stdout(output),
                        patch.object(width._stop.condition, "wait", side_effect=reach_deadline) as wait,
                    ):
                        signal.raise_signal(signal.SIGINT)
                finally:
                    release.set()
            self.assertEqual(outcome.result(), list(items))

        remaining = width.STOP_DEADLINE_SECONDS - sweep_seconds
        if remaining:
            wait.assert_called_once_with(remaining)
        else:
            wait.assert_not_called()
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(before_reraise, [(signal.SIGINT, output.getvalue())])
        self.assertIn(f"{len(items)} cases still working", output.getvalue())
        for item in items:
            self.assertNotIn(item, output.getvalue())

    def test_width_one_stop_reraises_at_once_as_the_serial_loop_did(self) -> None:
        clock = Mock(return_value=123.0)
        started, release = threading.Event(), threading.Event()
        output = io.StringIO()
        reraised: list[int] = []

        def work(item: str, _recorder: width.Recorder[str], _check: Callable[[], None]) -> str:
            started.set()
            release.wait()
            return item

        def sweep(signum: int, _frame: FrameType | None) -> None:
            width.drain()
            reraised.append(signum)

        signal.signal(signal.SIGTERM, sweep)
        signal.signal(signal.SIGINT, sweep)
        with ThreadPoolExecutor(max_workers=1) as caller:
            with width.stopping(monotonic=clock):
                outcome = caller.submit(
                    width.ordered_map, ("fictitious turn",), work, width=1,
                    checkpoint=lambda: None, progress=self.fail,
                )
                try:
                    started.wait()
                    with (
                        redirect_stdout(output),
                        patch.object(width._stop.condition, "wait") as wait,
                    ):
                        signal.raise_signal(signal.SIGTERM)
                finally:
                    release.set()
            self.assertEqual(outcome.result(), ["fictitious turn"])
        wait.assert_not_called()
        self.assertEqual(reraised, [signal.SIGTERM])
        self.assertEqual(output.getvalue(), "")

    def test_deadline_and_stop_line_reserve_fit_inside_the_rendered_nightly_stop_timeout(self) -> None:
        # systemd-system.conf(5) supplies the default when the unit omits it.
        default_stop_seconds = "90s"
        relay_and_report_seconds = 10
        for build_box in (False, True):
            with self.subTest(build_box=build_box):
                unit = ConfigParser(strict=False, interpolation=None)
                unit.read_string(NightlyServiceArtifact().emit(inputs(build_box=build_box)))
                timeout = unit["Service"].get("TimeoutStopSec", default_stop_seconds)
                self.assertLess(STOP_SWEEP_SECONDS, width.STOP_DEADLINE_SECONDS)
                self.assertLess(
                    width.STOP_DEADLINE_SECONDS + relay_and_report_seconds,
                    float(timeout.removesuffix("s")),
                )
