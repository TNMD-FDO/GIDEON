"""The worker's choice of parse listener and measurements over an injected client."""

import io
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import BinaryIO

from gideon.host.render import parse
from gideon.parse import limits
from gideon.parse.client import ParseFailure
from gideon.parse.protocol import Usage
from gideon.parse.readers import READERS
from gideon.worker import parsing
from gideon.worker.parsing import BUSY_INTERVAL, ParseMeasures, parse_file


class ParseHandoff(unittest.TestCase):
    def setUp(self) -> None:
        self.sockets = (Path("/fictitious/first.sock"), Path("/fictitious/second.sock"))
        self.client_directory = Path("/fictitious/client")
        self.destination = Path("/fictitious/output")
        self.payload = b"fictitious original"
        self.source = io.BytesIO(self.payload)
        self.addCleanup(self.source.close)
        self.usage = Usage(wall_ms=17)
        self.called: list[Path] = []
        self.outcomes: list[Usage | ParseFailure] = []
        self.now = 0.0
        self.deadline = 2.5 * BUSY_INTERVAL
        self.sleeps: list[float] = []
        self.measures = ParseMeasures()
        self.reader = "fictitious-reader"

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def call(
        self, socket: Path, directory: Path, reader: str,
        source: BinaryIO, destination: Path, *, deadline: float, clock: Callable[[], float],
    ) -> Usage:
        self.called.append(socket)
        self.assertEqual(directory, self.client_directory)
        self.assertEqual(reader, self.reader)
        self.assertEqual(destination, self.destination)
        self.assertEqual(deadline, self.deadline)
        self.assertEqual(clock, self.clock)
        self.assertEqual(source.read(), self.payload)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, ParseFailure):
            raise outcome
        return outcome

    def handoff(self, sockets: tuple[Path, ...]) -> Usage:
        return parse_file(
            sockets, self.client_directory, self.reader, self.source,
            self.destination, deadline=self.deadline, clock=self.clock,
            sleep=self.sleep, parse_call=self.call, measures=self.measures,
        )

    def test_first_available_listener_takes_the_file_in_configured_order(self) -> None:
        self.outcomes = [self.usage]
        self.assertEqual(self.handoff(self.sockets), self.usage)
        self.assertEqual(self.called, [self.sockets[0]])

    def test_first_down_or_busy_passes_to_second_with_source_rewound(self) -> None:
        for reason in ("local", "busy"):
            with self.subTest(reason=reason):
                self.called.clear()
                self.source.seek(len(self.payload))
                self.outcomes = [ParseFailure(reason), self.usage]
                self.assertEqual(self.handoff(self.sockets), self.usage)
                self.assertEqual(self.called, list(self.sockets))
        snapshot = self.measures.snapshot()
        self.assertEqual(snapshot.counts[self.reader, "success"], 2)
        self.assertEqual(sum(snapshot.counts.values()), 2)

    def test_round_with_two_local_failures_does_not_wait(self) -> None:
        self.outcomes = [ParseFailure("local"), ParseFailure("local")]
        with self.assertRaises(ParseFailure) as raised:
            self.handoff(self.sockets)
        self.assertEqual(raised.exception.reason, "local")
        self.assertEqual(self.called, list(self.sockets))
        self.assertEqual(self.sleeps, [])

    def test_busy_rounds_sleep_only_until_the_deadline(self) -> None:
        for reasons in (("busy", "busy"), ("local", "busy"), ("busy", "local")):
            with self.subTest(reasons=reasons):
                self.called.clear()
                self.sleeps.clear()
                self.now = 0.0
                self.outcomes = [ParseFailure(reason) for reason in reasons * 3]
                with self.assertRaises(ParseFailure) as raised:
                    self.handoff(self.sockets)
                self.assertEqual(raised.exception.reason, "busy")
                self.assertFalse(raised.exception.admitted)
                self.assertIsNone(raised.exception.usage)
                self.assertEqual(self.called, list(self.sockets) * 3)
                self.assertEqual(self.sleeps[:2], [BUSY_INTERVAL, BUSY_INTERVAL])
                self.assertEqual(len(self.sleeps), 3)
                self.assertAlmostEqual(self.sleeps[-1], BUSY_INTERVAL / 2)
                self.assertEqual(self.now, self.deadline)
        snapshot = self.measures.snapshot()
        self.assertEqual(snapshot.counts[self.reader, "busy"], 3)
        self.assertEqual(sum(snapshot.counts.values()), 3)
        self.assertTrue(all(not sum(hist.buckets) for hist in snapshot.histograms.values()))

    def test_listener_freed_in_a_later_round_takes_the_file(self) -> None:
        self.outcomes = [ParseFailure("busy"), ParseFailure("local"), self.usage]
        self.assertEqual(self.handoff(self.sockets), self.usage)
        self.assertEqual(self.called, [*self.sockets, self.sockets[0]])
        self.assertEqual(self.sleeps, [BUSY_INTERVAL])
        snapshot = self.measures.snapshot()
        self.assertEqual(snapshot.counts[self.reader, "success"], 1)
        self.assertEqual(sum(snapshot.counts.values()), 1)
        for name in parsing.FIGURES:
            self.assertEqual(sum(snapshot.histograms[self.reader, name].buckets), 1)

    def test_no_sockets_is_local(self) -> None:
        with self.assertRaises(ParseFailure) as raised:
            self.handoff(())
        self.assertEqual(raised.exception.reason, "local")
        self.assertFalse(raised.exception.admitted)
        self.assertEqual(self.called, [])

    def test_admitted_failure_or_other_header_refusal_ends_the_call(self) -> None:
        for failure in (
            ParseFailure("local", admitted=True),
            ParseFailure("busy", admitted=True),
            ParseFailure("written", self.usage, admitted=True),
            *(ParseFailure(reason, self.usage, admitted=True) for reason in ("split", "damaged", "members")),
            ParseFailure("invalid"),
            ParseFailure("written"),
            ParseFailure("cancelled"),
            ParseFailure("cancelled", admitted=True),
        ):
            with self.subTest(reason=failure.reason, admitted=failure.admitted):
                self.called.clear()
                self.outcomes = [failure, self.usage]
                with self.assertRaises(ParseFailure) as raised:
                    self.handoff(self.sockets)
                self.assertIs(raised.exception, failure)
                self.assertEqual(self.called, [self.sockets[0]])
                self.assertEqual(self.sleeps, [])

    def test_only_final_outcomes_are_counted_and_only_returned_figures_measured(self) -> None:
        self.outcomes = [self.usage]
        self.assertEqual(self.handoff(self.sockets), self.usage)
        measured = ParseFailure("local", Usage(wall_ms=123), admitted=True)
        for failure in (measured, ParseFailure("invalid")):
            self.outcomes = [failure]
            with self.assertRaises(ParseFailure) as raised:
                self.handoff(self.sockets)
            self.assertIs(raised.exception, failure)
        snapshot = self.measures.snapshot()
        for outcome in ("success", "local", "invalid"):
            self.assertEqual(snapshot.counts[self.reader, outcome], 1)
        self.assertEqual(sum(snapshot.counts.values()), 3)
        for name in parsing.FIGURES:
            self.assertEqual(sum(snapshot.histograms[self.reader, name].buckets), 2)
        self.assertAlmostEqual(snapshot.histograms[self.reader, "wall_seconds"].total, 0.14)


class ParseMeasurements(unittest.TestCase):
    def setUp(self) -> None:
        self.measures = ParseMeasures()
        self.reader = next(iter(READERS))

    def test_edges_are_the_fixed_shares_of_each_bound(self) -> None:
        self.assertEqual(parsing.PARSE_PIDS_LIMIT, parse.PARSE_PIDS_LIMIT)
        shares = (0.05, 0.1, 0.25, 0.5, 0.75, 1.0)
        self.assertEqual(parsing.BUCKET_SHARES, shares)
        bounds = {
            "wall_seconds": limits.WALL_SECONDS,
            "cpu_seconds": limits.CPU_SECONDS,
            "peak_resident_bytes": limits.MEMORY_BYTES,
            "written_bytes": limits.WRITTEN_BYTES,
            "peak_scratch_bytes": limits.SCRATCH_BYTES,
            "peak_processes": limits.PROCESSES,
            "peak_threads": parse.PARSE_PIDS_LIMIT,
        }
        self.assertEqual(parsing.FIGURES.keys(), bounds.keys())
        for name, bound in bounds.items():
            with self.subTest(figure=name):
                self.assertEqual(parsing.FIGURES[name].edges, tuple(share * bound for share in shares))

    def test_zero_snapshot_covers_every_reader_outcome_and_figure(self) -> None:
        snapshot = self.measures.snapshot()
        self.assertEqual(snapshot.counts, {
            (reader, outcome): 0 for reader in READERS for outcome in ("success", *limits.REASON_CODES)
        })
        self.assertEqual(snapshot.histograms, {
            (reader, name): parsing.HistogramSnapshot((0,) * (len(figure.edges) + 1), 0)
            for reader in READERS for name, figure in parsing.FIGURES.items()
        })

    def test_figures_are_recorded_in_their_own_units(self) -> None:
        self.measures.observe(self.reader, "success", Usage(1750, 2750, 23, 37, 53, 1, 7))
        snapshot = self.measures.snapshot()
        expected = {
            "wall_seconds": 1.75, "cpu_seconds": 2.75, "peak_resident_bytes": 23,
            "written_bytes": 37, "peak_scratch_bytes": 53, "peak_processes": 1, "peak_threads": 7,
        }
        for name, value in expected.items():
            with self.subTest(figure=name):
                histogram = snapshot.histograms[self.reader, name]
                self.assertEqual(histogram.total, value)
                self.assertEqual(sum(histogram.buckets), 1)

    def test_observations_below_on_and_above_an_edge(self) -> None:
        edges = parsing.FIGURES["wall_seconds"].edges
        edge_ms = round(edges[0] * 1000)
        for value in (edge_ms - 1, edge_ms, edge_ms + 1):
            self.measures.observe(self.reader, "success", Usage(wall_ms=value))
        histogram = self.measures.snapshot().histograms[self.reader, "wall_seconds"]
        self.assertEqual(histogram.buckets, (2, 1, *(0,) * (len(edges) - 1)))
        self.assertAlmostEqual(histogram.total, 3 * edges[0])

    def test_values_over_the_bounds_are_in_the_unbounded_bucket_alone(self) -> None:
        self.measures.observe(self.reader, "written", Usage(
            wall_ms=limits.WALL_SECONDS * 1000 + 1,
            cpu_ms=limits.CPU_SECONDS * 1000 + 1,
            peak_resident_bytes=limits.MEMORY_BYTES + 1,
            written_bytes=limits.WRITTEN_BYTES + 1,
            peak_scratch_bytes=limits.SCRATCH_BYTES + 1,
            peak_processes=limits.PROCESSES + 1,
            peak_threads=parse.PARSE_PIDS_LIMIT + 1,
        ))
        snapshot = self.measures.snapshot()
        for name, figure in parsing.FIGURES.items():
            with self.subTest(figure=name):
                self.assertEqual(snapshot.histograms[self.reader, name].buckets,
                                 (*(0,) * len(figure.edges), 1))

    def test_snapshot_stays_frozen_across_later_observations(self) -> None:
        usage = Usage(wall_ms=250)
        self.measures.observe(self.reader, "success", usage)
        first = self.measures.snapshot()
        self.measures.observe(self.reader, "success", usage)
        second = self.measures.snapshot()
        self.assertEqual(first.counts[self.reader, "success"], 1)
        self.assertEqual(second.counts[self.reader, "success"], 2)
        self.assertEqual(sum(first.histograms[self.reader, "wall_seconds"].buckets), 1)
        self.assertEqual(first.histograms[self.reader, "wall_seconds"].total, 0.25)
        self.assertEqual(sum(second.histograms[self.reader, "wall_seconds"].buckets), 2)
        self.assertEqual(second.histograms[self.reader, "wall_seconds"].total, 0.5)

    def test_concurrent_calls_lose_no_counts_or_figures(self) -> None:
        workers, calls = 8, 25
        start = Barrier(workers)

        def client(
            socket: Path, directory: Path, reader: str, source: BinaryIO,
            destination: Path, *, deadline: float, clock: Callable[[], float],
        ) -> Usage:
            return Usage(wall_ms=250, written_bytes=17)

        def run() -> None:
            start.wait(timeout=2)
            for _ in range(calls):
                parse_file(
                    (Path("/fictitious/parse.sock"),), Path("/fictitious/client"), self.reader,
                    io.BytesIO(b"fictitious"), Path("/fictitious/output"), deadline=1,
                    clock=lambda: 0, parse_call=client, measures=self.measures,
                )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run) for _ in range(workers)]
            for future in futures:
                future.result(timeout=3)
        snapshot = self.measures.snapshot()
        self.assertEqual(snapshot.counts[self.reader, "success"], workers * calls)
        for name in parsing.FIGURES:
            self.assertEqual(sum(snapshot.histograms[self.reader, name].buckets), workers * calls)
        self.assertEqual(snapshot.histograms[self.reader, "wall_seconds"].total, workers * calls * 0.25)
        self.assertEqual(snapshot.histograms[self.reader, "written_bytes"].total, workers * calls * 17)
