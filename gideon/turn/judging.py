"""Run Legal answer verification in order off the event loop."""

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Final

import anyio

# exempt: a starting bound that preserves serial judging while freeing the loop's timers.
JUDGE_WORKERS: Final = 1
_EXECUTOR = ThreadPoolExecutor(max_workers=JUDGE_WORKERS, thread_name_prefix="legal-judge")


async def run[T](call: Callable[[], T], *, cleanup: Callable[[], Awaitable[None]] | None = None) -> T:
    """Cancel queued work or close the stream before draining a running call."""
    job = _EXECUTOR.submit(call)
    result = asyncio.wrap_future(job)
    try:
        return await asyncio.shield(result)
    except asyncio.CancelledError as cancelled:
        if not job.cancel():
            # A disconnect cancels the whole request scope. The caller can inspect
            # the stream's state again only after the worker has finished with it.
            with anyio.CancelScope(shield=True):
                try:
                    if cleanup is not None:
                        await cleanup()
                except Exception as error:
                    raise cancelled from error
                finally:
                    await asyncio.gather(result, return_exceptions=True)
        raise
