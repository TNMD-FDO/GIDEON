"""Hand a stored file to an available parse service and record its outcome."""

import threading
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO, Final, Protocol

from gideon.parse import client, limits, protocol
from gideon.parse.client import ParseFailure
from gideon.parse.readers import READERS

# exempt: wait briefly for a parse slot without keeping callers in a tight loop.
BUSY_INTERVAL: Final = 0.1
# E73 starting value: the container's task ceiling counts threads as well as
# processes. Restated here because the worker does not import the host's render.
PARSE_PIDS_LIMIT: Final = 512
# exempt: histogram resolution at fixed shares of each measured bound.
BUCKET_SHARES: Final = (0.05, 0.1, 0.25, 0.5, 0.75, 1.0)
OUTCOMES: Final = ("success", *limits.REASON_CODES)


@dataclass(frozen=True, slots=True)
class Figure:
    edges: tuple[float, ...]
    value: Callable[[protocol.Usage], int | float]


def _edges(bound: int) -> tuple[float, ...]:
    return tuple(share * bound for share in BUCKET_SHARES)


FIGURES: Final[Mapping[str, Figure]] = MappingProxyType({
    "wall_seconds": Figure(_edges(limits.WALL_SECONDS), lambda usage: usage.wall_ms / 1000),
    "cpu_seconds": Figure(_edges(limits.CPU_SECONDS), lambda usage: usage.cpu_ms / 1000),
    "peak_resident_bytes": Figure(_edges(limits.MEMORY_BYTES), lambda usage: usage.peak_resident_bytes),
    "written_bytes": Figure(_edges(limits.WRITTEN_BYTES), lambda usage: usage.written_bytes),
    "peak_scratch_bytes": Figure(_edges(limits.SCRATCH_BYTES), lambda usage: usage.peak_scratch_bytes),
    "peak_processes": Figure(_edges(limits.PROCESSES), lambda usage: usage.peak_processes),
    "peak_threads": Figure(_edges(PARSE_PIDS_LIMIT), lambda usage: usage.peak_threads),
})


@dataclass(frozen=True, slots=True)
class HistogramSnapshot:
    buckets: tuple[int, ...]
    total: int | float


@dataclass(frozen=True, slots=True)
class ParseSnapshot:
    counts: Mapping[tuple[str, str], int]
    histograms: Mapping[tuple[str, str], HistogramSnapshot]


@dataclass(slots=True)
class _Histogram:
    buckets: list[int]
    total: int | float = 0


class ParseMeasures:
    """Keep the counts and figures of ended parses across worker threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}
        self._histograms: dict[tuple[str, str], _Histogram] = {}

    def observe(self, reader: str, outcome: str, usage: protocol.Usage | None) -> None:
        with self._lock:
            key = (reader, outcome)
            self._counts[key] = self._counts.get(key, 0) + 1
            if usage is not None:
                for name, figure in FIGURES.items():
                    histogram = self._histograms.setdefault(
                        (reader, name), _Histogram([0] * (len(figure.edges) + 1)),
                    )
                    value = figure.value(usage)
                    histogram.buckets[bisect_left(figure.edges, value)] += 1
                    histogram.total += value

    def snapshot(self) -> ParseSnapshot:
        with self._lock:
            readers = sorted(set(READERS) | {reader for reader, _ in self._counts})
            counts = {
                (reader, outcome): self._counts.get((reader, outcome), 0)
                for reader in readers for outcome in OUTCOMES
            }
            histograms = {}
            for reader in readers:
                for name, figure in FIGURES.items():
                    histogram = self._histograms.get((reader, name))
                    histograms[reader, name] = (
                        HistogramSnapshot((0,) * (len(figure.edges) + 1), 0)
                        if histogram is None else HistogramSnapshot(tuple(histogram.buckets), histogram.total)
                    )
            return ParseSnapshot(MappingProxyType(counts), MappingProxyType(histograms))


_MEASURES = ParseMeasures()


def read_measures() -> ParseSnapshot:
    """Read a frozen snapshot of the process's parse measurements."""

    return _MEASURES.snapshot()


class ClientParse(Protocol):
    def __call__(
        self, socket: Path, client_directory: Path, reader: str, source: BinaryIO,
        destination: Path, /, *, deadline: float, clock: Callable[[], float],
    ) -> protocol.Usage: ...


class ParseFileCall(Protocol):
    def __call__(
        self, sockets: tuple[Path, ...], client_directory: Path, reader: str,
        source: BinaryIO, destination: Path, /, *, deadline: float, clock: Callable[[], float],
    ) -> protocol.Usage: ...


def parse_file(
    sockets: tuple[Path, ...], client_directory: Path, reader: str,
    source: BinaryIO, destination: Path,
    *, deadline: float, clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep, parse_call: ClientParse = client.parse,
    measures: ParseMeasures = _MEASURES,
) -> protocol.Usage:
    """Try listeners in order, waiting through busy rounds until the deadline."""

    try:
        while True:
            busy = False
            for socket in sockets:
                source.seek(0)
                try:
                    usage = parse_call(
                        socket, client_directory, reader, source, destination,
                        deadline=deadline, clock=clock,
                    )
                except ParseFailure as failure:
                    if failure.admitted or failure.reason not in {"busy", "local"}:
                        raise
                    if failure.reason == "busy":
                        busy = True
                else:
                    measures.observe(reader, "success", usage)
                    return usage
            if not busy:
                raise ParseFailure("local")
            remaining = deadline - clock()
            if remaining <= 0:
                raise ParseFailure("busy")
            sleep(min(BUSY_INTERVAL, remaining))
            if clock() >= deadline:
                raise ParseFailure("busy")
    except ParseFailure as failure:
        measures.observe(reader, failure.reason, failure.usage)
        raise
