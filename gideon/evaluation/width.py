"""Run eval cases at bounded width and drain their work on a signal.

Width 1 runs inline and writes directly to the sinks, and its case is not the
drain's to wait for: the signal handler runs on that same thread, so a stop at
width 1 re-raises at once as the serial loop always has. Wider runs replay each
finished case's progress and kept turns on the caller in item order, while
free worker slots take new cases even when an earlier case is still running.
The caller checkpoints and prepares each item before submission. An
exception closes admission. Replay ends with the first failing item in order, and its exception rises after
the cases in flight end.

At signal entry, close process-wide admission and stamp one deadline before
the turn harness sweeps its chats. The checkpoint handed to each case then
raises before its next step. Drain through the rest of the same deadline and
report the count still in flight before the command re-raises the signal.
"""

import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from types import FrameType
from typing import Final

from gideon.host.report import StageResult, print_stage

# exempt: acceptance bound for the chat sweep and drain together, leaving
# time for the stop line and signal relay before the nightly unit kills its processes.
STOP_DEADLINE_SECONDS: Final[float] = 75.0


class StopRequested(Exception):
    """An eval checkpoint refused further work once shutdown started."""


class _StopState:
    def __init__(self) -> None:
        # A signal can interrupt the caller while it holds this lock inline.
        self.condition = threading.Condition(threading.RLock())
        self.active = 0
        self.deadline: tuple[Callable[[], float], float] | None = None

    def check(self) -> None:
        if self.deadline is not None:
            raise StopRequested("the evaluation run is stopping")

    @contextmanager
    def working(self) -> Iterator[None]:
        with self.condition:
            self.check()
            self.active += 1
        try:
            self.check()
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()


_stop = _StopState()


def reset_stop() -> None:
    """Clear the stop marker for tests after all work has returned."""

    _stop.deadline = None


@contextmanager
def stopping(*, monotonic: Callable[[], float] = time.monotonic) -> Iterator[None]:
    """Mark shutdown at signal entry, inside the turn harness's stop context."""

    handlers = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        handler = signal.getsignal(sig)
        if not callable(handler):
            raise RuntimeError("install the turn harness's stop handlers first")
        handlers[sig] = handler

    def stop(signum: int, frame: FrameType | None) -> None:
        if _stop.deadline is None:
            _stop.deadline = (monotonic, monotonic() + STOP_DEADLINE_SECONDS)
        handlers[signal.Signals(signum)](signum, frame)

    try:
        for sig in handlers:
            signal.signal(sig, stop)
        yield
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def drain() -> None:
    """Wait for cases in flight using the deadline stamped by ``stopping``."""

    deadline = _stop.deadline
    if deadline is None:
        return
    monotonic, end = deadline
    with _stop.condition:
        while _stop.active:
            remaining = end - monotonic()
            if remaining <= 0:
                break
            _stop.condition.wait(remaining)
        active = _stop.active
    if active:
        print_stage(StageResult(
            "drain",
            False,
            f"{active} cases still working at the stop deadline, each with at most one request in flight "
            "that ends at its own bound",
            "",
        ))
        sys.stdout.flush()


@dataclass(frozen=True, slots=True)
class Recorder[Kept]:
    """The progress and optional kept-turn sinks for one case."""

    progress: Callable[[str], None]
    keep: Callable[[Kept], None] | None


def _defer[Value](sink: Callable[[Value], None], calls: list[Callable[[], None]]) -> Callable[[Value], None]:
    def record(value: Value) -> None:
        calls.append(partial(sink, value))

    return record


def ordered_map[Item, Result, Kept](
    items: Iterable[Item],
    work: Callable[[Item, Recorder[Kept], Callable[[], None]], Result],
    *,
    width: int,
    checkpoint: Callable[[], None],
    progress: Callable[[str], None],
    keep: Callable[[Kept], None] | None = None,
    prepare: Callable[[Item], Item] | None = None,
) -> list[Result]:
    """Map in item order, optionally preparing each item on the caller after its checkpoint."""

    if width < 1:
        raise ValueError("evaluation width must be at least 1")

    def check() -> None:
        _stop.check()
        checkpoint()
        _stop.check()

    if width == 1:
        recorder = Recorder(progress, keep)
        results = []
        for item in items:
            check()
            if prepare is not None:
                item = prepare(item)
                _stop.check()
            results.append(work(item, recorder, check))
        return results

    return _parallel_map(items, work, width, check, progress, keep, prepare)


def _parallel_map[Item, Result, Kept](
    items: Iterable[Item],
    work: Callable[[Item, Recorder[Kept], Callable[[], None]], Result],
    width: int,
    checkpoint: Callable[[], None],
    progress: Callable[[str], None],
    keep: Callable[[Kept], None] | None,
    prepare: Callable[[Item], Item] | None,
) -> list[Result]:
    failed = False
    pending: set[Future[Result]] = set()
    ordered: deque[tuple[Future[Result], list[Callable[[], None]]]] = deque()
    results: list[Result] = []
    source = iter(items)
    admission_error: BaseException | None = None

    def run(item: Item, recorder: Recorder[Kept]) -> Result:
        nonlocal failed
        with _stop.working():
            try:
                return work(item, recorder, checkpoint)
            except BaseException:
                with _stop.condition:
                    failed = True
                raise

    def replay() -> None:
        future, calls = ordered.popleft()
        try:
            result = future.result()
        finally:
            for call in calls:
                call()
        results.append(result)

    with ThreadPoolExecutor(max_workers=width) as executor:
        while not failed:
            while ordered and ordered[0][0].done():
                replay()
            if len(pending) == width:
                _, pending = wait(pending, return_when=FIRST_COMPLETED)
                continue
            try:
                try:
                    item = next(source)
                except StopIteration:
                    break
                checkpoint()
                calls: list[Callable[[], None]] = []
                recorder = Recorder(_defer(progress, calls), _defer(keep, calls) if keep is not None else None)
                # A worker can fail during the checkpoint or before its future is ready.
                with _stop.condition:
                    if failed:
                        break
                    _stop.check()
                    if prepare is not None:
                        item = prepare(item)
                        _stop.check()
                    future = executor.submit(run, item, recorder)
            except BaseException as exc:  # noqa: BLE001 - resolve earlier items before raising.
                admission_error = exc
                break
            pending.add(future)
            ordered.append((future, calls))
        while ordered:
            replay()
        if admission_error is not None:
            raise admission_error
    return results
