"""Sample the API event loop's wake-up delay."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Final

from gideon.turn.measures import TurnMeasures, observe_loop_lag

# exempt: sampling cadence for observing loop stalls with low overhead.
LOOP_LAG_INTERVAL_SECONDS: Final = 0.1


async def probe_loop_lag(
    measures: TurnMeasures, *, clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Observe the delay past each scheduled wake-up in seconds."""

    woke = clock()
    while True:
        due = woke + LOOP_LAG_INTERVAL_SECONDS
        await sleep(max(0.0, due - clock()))
        woke = clock()
        observe_loop_lag(measures, max(0.0, woke - due))
