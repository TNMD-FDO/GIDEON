"""Exercise the API lag probe with stepped time and a held event loop."""

import asyncio
import time
import unittest
from collections import deque
from unittest.mock import call, patch

from gideon.api import looplag
from gideon.turn import measures
from gideon.turn.rerank import Gate


class LoopLagTests(unittest.IsolatedAsyncioTestCase):
    async def test_wake_delay_is_clamped_and_a_late_wake_gets_one_observation(self) -> None:
        collector = measures.TurnMeasures()
        interval = looplag.LOOP_LAG_INTERVAL_SECONDS
        hold = 2.75  # Fictitious delay spanning several probe intervals.
        offsets = deque((0.0, hold, -interval / 2))
        now = 0.0
        delays: list[float] = []
        sleeping = asyncio.Event()

        async def sleep(delay: float) -> None:
            nonlocal now
            delays.append(delay)
            if offsets:
                now += delay + offsets.popleft()
            else:
                sleeping.set()
                await asyncio.Future[None]()

        with patch.object(looplag, "observe_loop_lag", wraps=measures.observe_loop_lag) as observe:
            task = asyncio.create_task(looplag.probe_loop_lag(collector, clock=lambda: now, sleep=sleep))
            try:
                await asyncio.wait_for(sleeping.wait(), timeout=1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        on_time, late, early = observe.call_args_list
        self.assertEqual(on_time, call(collector, 0.0))
        self.assertAlmostEqual(late.args[1], hold)
        self.assertEqual(early, call(collector, 0.0))
        self.assertEqual(len(delays), 4)
        for delay in delays:
            self.assertAlmostEqual(delay, interval)

    async def test_real_loop_hold_is_observed(self) -> None:
        collector = measures.TurnMeasures()
        hold = 0.05  # Fictitious delay beyond the scheduled wake-up.
        loop = asyncio.get_running_loop()
        sleeping_again = asyncio.Event()
        first_sleep = True

        async def sleep(delay: float) -> None:
            nonlocal first_sleep
            if first_sleep:
                first_sleep = False
                loop.call_soon(time.sleep, delay + hold)
                await asyncio.sleep(delay)
            else:
                sleeping_again.set()
                await asyncio.Future[None]()

        task = asyncio.create_task(looplag.probe_loop_lag(collector, sleep=sleep))
        try:
            await asyncio.wait_for(sleeping_again.wait(), timeout=2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        lines = measures.format_metrics(collector, Gate(1)).splitlines()
        self.assertIn(f"{measures.LOOP_LAG_METRIC}_count 1", lines)
        lag_sum, = (line.split()[1] for line in lines if line.startswith(f"{measures.LOOP_LAG_METRIC}_sum "))
        self.assertGreaterEqual(float(lag_sum), hold)
