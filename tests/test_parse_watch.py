"""Process-tree, cumulative-work, and container-counter contracts."""

import os
import signal
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from gideon.parse.limits import Limits
from gideon.parse.protocol import Usage
from gideon.parse.watch import (
    CgroupCounters,
    ContainerReading,
    ProcessEntry,
    ProcessIdentity,
    ProcessReading,
    ProcTable,
    Watch,
    Work,
)

# Fictitious process identities and bounds for small counter readings.
SERVER = ProcessIdentity(7101, 100)
PARSER = ProcessIdentity(7102, 101)
HELPER = ProcessIdentity(7103, 102)
GRANDCHILD = ProcessIdentity(7104, 103)
HEALTH = ProcessIdentity(7105, 104)
LIMITS = Limits(
    memory_bytes=1000,
    wall_seconds=0.7,
    cpu_seconds=0.250,
    scratch_bytes=2000,
    written_bytes=1000,
    processes=3,
    pages=10,
    nesting_depth=2,
)


def process(
    identity: ProcessIdentity,
    parent: ProcessIdentity | None,
    *,
    cpu: int = 0,
    waited: int = 0,
    written: int = 0,
    rss: int = 10,
    threads: int = 1,
) -> tuple[ProcessEntry, ProcessReading]:
    return (
        ProcessEntry(identity, parent.pid if parent is not None else 0),
        ProcessReading(rss, cpu, waited, written, threads),
    )


class FakeTable:
    def __init__(self, absorbed: Work | None = None) -> None:
        self.entries: list[ProcessEntry] = []
        self.readings: dict[ProcessIdentity, ProcessReading] = {}
        self.absorbed_work = absorbed if absorbed is not None else Work()
        self.trace: list[str | ProcessIdentity] = []
        self.killed: list[ProcessIdentity] = []
        self.reaped: list[ProcessIdentity] = []

    def set(
        self,
        *processes: tuple[ProcessEntry, ProcessReading],
        absorbed: Work | None = None,
        missing: tuple[ProcessIdentity, ...] = (),
    ) -> None:
        self.entries = [entry for entry, _ in processes]
        self.readings = {
            entry.identity: reading
            for entry, reading in processes
            if entry.identity not in missing
        }
        if absorbed is not None:
            self.absorbed_work = absorbed
        self.trace.clear()

    def list(self) -> list[ProcessEntry]:
        self.trace.append("list")
        return self.entries.copy()

    def read(self, identity: ProcessIdentity) -> ProcessReading | None:
        self.trace.append(identity)
        return self.readings.get(identity)

    def absorbed(self, server_pid: int) -> Work:
        if server_pid != SERVER.pid:
            raise AssertionError("unexpected fake server identity")
        self.trace.append("absorbed")
        return self.absorbed_work

    def kill(self, identity: ProcessIdentity) -> None:
        if identity in {entry.identity for entry in self.entries}:
            self.killed.append(identity)

    def reap(self, identity: ProcessIdentity) -> None:
        if identity in self.killed:
            self.reaped.append(identity)
            self.entries = [
                entry for entry in self.entries if entry.identity != identity
            ]
            self.readings.pop(identity, None)


class FakeChild:
    def __init__(self, table: FakeTable, returncode: int | None = None) -> None:
        self.table = table
        self.pid = PARSER.pid
        self.returncode = returncode

    def wait(self) -> int:
        self.table.reap(PARSER)
        if self.returncode is None:
            self.returncode = -signal.SIGKILL
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


class FakeCounters:
    def __init__(self, reading: ContainerReading) -> None:
        self.reading = reading

    def read(self) -> ContainerReading:
        return self.reading


class WatchContracts(unittest.TestCase):
    def _watch(
        self,
        table: FakeTable,
        limits: Limits = LIMITS,
        counters: FakeCounters | None = None,
    ) -> Watch:
        return Watch(limits, table=table, counters=counters, server_pid=SERVER.pid)

    def _read(
        self,
        watch: Watch,
        table: FakeTable,
        true: Work,
        *,
        expected: Work | None = None,
        reason: str | None = None,
    ) -> Usage:
        usage, observed_reason = watch.read(FakeChild(table))
        self.assertLessEqual(usage.cpu_ms, true.cpu_us // 1000)
        self.assertLessEqual(usage.written_bytes, true.written_bytes)
        if expected is not None:
            self.assertEqual(usage.cpu_ms, expected.cpu_us // 1000)
            self.assertEqual(usage.written_bytes, expected.written_bytes)
        self.assertEqual(observed_reason, reason)
        return usage

    def test_only_descendants_count_and_are_killed_including_adopted_orphan(
        self,
    ) -> None:
        table = FakeTable()
        watch = self._watch(table)
        health_child = ProcessIdentity(7106, 105)
        table.set(
            process(HELPER, PARSER, cpu=3_000, written=7, rss=20, threads=2),
            process(HEALTH, None, cpu=900_000, written=5000, rss=9000, threads=50),
            process(GRANDCHILD, SERVER, cpu=4_000, written=8, rss=30, threads=3),
            process(health_child, HEALTH, cpu=900_000, written=5000, rss=9000),
            process(PARSER, SERVER, cpu=5_000, written=9, rss=40, threads=7),
            process(SERVER, None, rss=5000),
        )
        total = Work(12_000, 24)
        usage = self._read(watch, table, total, expected=total)
        self.assertEqual(usage.peak_resident_bytes, 90)
        self.assertEqual(usage.peak_processes, 3)
        self.assertEqual(usage.peak_threads, 12)
        self.assertEqual(table.trace, ["list", "absorbed", GRANDCHILD, PARSER, HELPER])
        watch.kill(FakeChild(table))
        self.assertCountEqual(table.killed, [PARSER, HELPER, GRANDCHILD])
        self.assertCountEqual(table.reaped, table.killed)
        self.assertCountEqual(
            [entry.identity for entry in table.entries], [SERVER, HEALTH, health_child]
        )

    def test_parent_read_before_child_is_reaped_defers_settlement(self) -> None:
        baseline = Work(77_000, 200)
        table = FakeTable(baseline)
        watch = self._watch(table)
        initial = Work(60_000, 60)
        table.set(
            process(HELPER, PARSER, cpu=50_000, written=50),
            process(PARSER, SERVER, cpu=10_000, written=10),
        )
        self._read(watch, table, initial, expected=initial)
        self.assertEqual(table.trace, ["list", "absorbed", PARSER, HELPER])

        # The parent was sampled before waiting for the helper, which is
        # still in the list but cannot be read by the time its turn comes.
        true = Work(65_000, 65)
        table.set(
            process(HELPER, PARSER, cpu=50_000, written=50),
            process(PARSER, SERVER, cpu=15_000, written=15),
            missing=(HELPER,),
        )
        self._read(watch, table, true, expected=Work(15_000, 15))
        table.set(process(PARSER, SERVER, cpu=15_000, waited=50_000, written=65))
        self._read(watch, table, true, expected=true)
        table.set(absorbed=baseline + true)
        self._read(watch, table, true, expected=true)

    def test_kill_rescans_for_a_newly_adopted_process(self) -> None:
        table = FakeTable()
        watch = self._watch(table)
        table.set(process(PARSER, SERVER))

        class AdoptingChild(FakeChild):
            def wait(self) -> int:
                status = super().wait()
                entry, reading = process(HELPER, SERVER)
                self.table.entries.append(entry)
                self.table.readings[entry.identity] = reading
                return status

        watch.kill(AdoptingChild(table))
        self.assertEqual(table.killed, [PARSER, HELPER])
        self.assertEqual(table.reaped, [PARSER, HELPER])
        self.assertEqual(table.entries, [])

    def test_sampled_memory_and_process_bounds_retain_their_peaks(self) -> None:
        for reason, limits in (
            ("memory", replace(LIMITS, memory_bytes=15)),
            ("processes", replace(LIMITS, processes=1)),
        ):
            with self.subTest(reason=reason):
                table = FakeTable()
                watch = self._watch(table, limits)
                table.set(
                    process(PARSER, SERVER, rss=10, threads=4),
                    process(HELPER, PARSER, rss=10, threads=3),
                )
                usage = self._read(watch, table, Work(), reason=reason)
                self.assertEqual(
                    (
                        usage.peak_resident_bytes,
                        usage.peak_processes,
                        usage.peak_threads,
                    ),
                    (20, 2, 7),
                )
                table.set()
                final = self._read(watch, table, Work(), reason=reason)
                self.assertEqual(final, usage)

    def test_gone_waits_through_stale_tick_and_only_true_shortfall_survives(
        self,
    ) -> None:
        table = FakeTable()
        watch = self._watch(table)
        true = Work(60_000, 60)
        table.set(
            process(PARSER, SERVER, cpu=10_000, written=10),
            process(HELPER, PARSER, cpu=30_000, written=30),
            process(GRANDCHILD, PARSER, cpu=20_000, written=20),
        )
        self._read(watch, table, true, expected=true)
        # One helper was discarded before the list; the other is waited for
        # after the parent's read. The whole settlement must wait.
        table.set(
            process(PARSER, SERVER, cpu=10_000, written=10),
            process(GRANDCHILD, PARSER, cpu=20_000, written=20),
            missing=(GRANDCHILD,),
        )
        self._read(watch, table, true, expected=Work(10_000, 10))
        table.set(process(PARSER, SERVER, cpu=10_000, waited=20_000, written=30))
        self._read(watch, table, true, expected=true)
        table.set(absorbed=Work(30_000, 30))
        self._read(watch, table, true, expected=true)

    def test_orphan_is_reaped_by_server_while_parser_lives(self) -> None:
        baseline = Work(19_000, 50)
        table = FakeTable(baseline)
        watch = self._watch(table)
        true = Work(30_000, 120)
        table.set(
            process(PARSER, SERVER, cpu=20_000, written=20),
            process(HELPER, PARSER, cpu=7_000, written=70),
            process(GRANDCHILD, HELPER, cpu=3_000, written=30),
        )
        self._read(watch, table, true, expected=true)
        table.set(
            process(PARSER, SERVER, cpu=20_000, waited=7_000, written=90),
            process(GRANDCHILD, SERVER, cpu=3_000, written=30),
        )
        self._read(watch, table, true, expected=true)
        table.set(
            process(PARSER, SERVER, cpu=20_000, waited=7_000, written=90),
            absorbed=baseline + Work(3_000, 30),
        )
        self._read(watch, table, true, expected=true)
        table.set(absorbed=baseline + true)
        self._read(watch, table, true, expected=true)

    def test_three_generations_roll_up_when_either_one_or_two_exit_in_a_tick(
        self,
    ) -> None:
        for together in (False, True):
            with self.subTest(together=together):
                table = FakeTable()
                watch = self._watch(table)
                true = Work(70_000, 97)
                table.set(
                    process(GRANDCHILD, HELPER, cpu=30_000, written=40),
                    process(HELPER, PARSER, cpu=20_000, written=30),
                    process(PARSER, SERVER, cpu=20_000, written=27),
                )
                self._read(watch, table, true, expected=true)
                if not together:
                    table.set(
                        process(PARSER, SERVER, cpu=20_000, written=27),
                        process(HELPER, PARSER, cpu=20_000, waited=30_000, written=70),
                    )
                    self._read(watch, table, true, expected=true)
                table.set(
                    process(PARSER, SERVER, cpu=20_000, waited=50_000, written=97)
                )
                self._read(watch, table, true, expected=true)
                table.set(absorbed=true)
                self._read(watch, table, true, expected=true)

    def test_waited_helpers_writing_but_reporting_no_cpu_use(self) -> None:
        table = FakeTable()
        watch = self._watch(table)
        true = Work(10_000, 80)
        table.set(
            process(PARSER, SERVER, cpu=10_000, written=10),
            process(HELPER, PARSER, written=70),
        )
        self._read(watch, table, true, expected=true)
        table.set(process(PARSER, SERVER, cpu=10_000, written=80))
        self._read(watch, table, true, expected=true)
        table.set(absorbed=true)
        self._read(watch, table, true, expected=true)

    def test_discarded_helpers_in_turn_cross_each_cumulative_bound(self) -> None:
        for reason, limits in (
            ("cpu", replace(LIMITS, cpu_seconds=0.150)),
            ("written", replace(LIMITS, written_bytes=70)),
        ):
            with self.subTest(reason=reason):
                table = FakeTable()
                watch = self._watch(table, limits)
                parent = process(PARSER, SERVER, cpu=10_000, written=10)
                for index in range(2):
                    helper = ProcessIdentity(HELPER.pid, HELPER.start_time + index)
                    total = Work(10_000 + (index + 1) * 80_000, 10 + (index + 1) * 40)
                    table.set(parent, process(helper, PARSER, cpu=80_000, written=40))
                    self._read(
                        watch,
                        table,
                        total,
                        expected=total,
                        reason=reason if index else None,
                    )
                    table.set(parent)
                    self._read(
                        watch,
                        table,
                        total,
                        expected=total,
                        reason=reason if index else None,
                    )
                table.set(absorbed=Work(10_000, 10))
                self._read(watch, table, total, expected=total, reason=reason)

    def test_receiver_own_work_can_hide_some_discarded_work(self) -> None:
        table = FakeTable()
        watch = self._watch(table)
        table.set(
            process(PARSER, SERVER, cpu=10_000, written=10),
            process(HELPER, PARSER, cpu=60_000, written=40),
        )
        self._read(watch, table, Work(70_000, 50), expected=Work(70_000, 50))
        # The parent gains CPU independently but writes nothing. Only the CPU
        # shortfall is reduced; the written shortfall remains the full amount.
        table.set(process(PARSER, SERVER, cpu=30_000, written=10))
        self._read(watch, table, Work(90_000, 50), expected=Work(70_000, 50))
        table.set(absorbed=Work(30_000, 10))
        self._read(watch, table, Work(90_000, 50), expected=Work(70_000, 50))

    def test_final_settlement_crosses_bound_even_if_child_exited_cleanly(self) -> None:
        table = FakeTable()
        watch = self._watch(table, replace(LIMITS, written_bytes=65))
        table.set(
            process(PARSER, SERVER, written=10), process(HELPER, PARSER, written=50)
        )
        self._read(watch, table, Work(0, 60), expected=Work(0, 60))
        # The helper writes again and is waited for after the parent's read.
        table.set(
            process(PARSER, SERVER, written=10),
            process(HELPER, PARSER, written=50),
            missing=(HELPER,),
        )
        self._read(watch, table, Work(0, 80), expected=Work(0, 10))
        table.set(absorbed=Work(0, 80))
        child = FakeChild(table, returncode=0)
        watch.kill(child)
        usage, reason = watch.read(child)
        self.assertEqual((usage.written_bytes, reason), (80, "written"))

    def test_recycled_pid_is_a_new_identity_and_parent_zero_unmarked(self) -> None:
        table = FakeTable()
        watch = self._watch(table)
        table.set(
            process(PARSER, SERVER, written=10), process(HELPER, PARSER, written=40)
        )
        self._read(watch, table, Work(0, 50), expected=Work(0, 50))
        recycled = ProcessIdentity(HELPER.pid, HELPER.start_time + 100)
        table.set(
            process(PARSER, SERVER, written=50), process(recycled, None, written=9999)
        )
        self._read(watch, table, Work(0, 50), expected=Work(0, 50))
        watch.kill(FakeChild(table))
        self.assertEqual(table.killed, [PARSER])
        self.assertEqual([entry.identity for entry in table.entries], [recycled])

    def test_container_events_end_even_a_clean_exit_and_cpu_uses_container_usage(
        self,
    ) -> None:
        baseline = ContainerReading(900_000, 7, 3)
        for reason, reading in (
            ("processes", replace(baseline, pids_max=8)),
            ("memory", replace(baseline, oom_kill=4)),
            ("cpu", replace(baseline, cpu_us=baseline.cpu_us + 300_000)),
        ):
            with self.subTest(reason=reason):
                table = FakeTable()
                counters = FakeCounters(baseline)
                watch = self._watch(table, counters=counters)
                child = FakeChild(table, returncode=0)
                counters.reading = reading
                watch.kill(child)
                usage, observed = watch.read(child)
                self.assertEqual(observed, reason)
                self.assertEqual(
                    usage.cpu_ms, (reading.cpu_us - baseline.cpu_us) // 1000
                )
                self.assertEqual(usage.peak_processes, 0)

    def test_container_cpu_is_authoritative_over_proc_sum(self) -> None:
        table = FakeTable()
        baseline = ContainerReading(900_000, 0, 0)
        counters = FakeCounters(baseline)
        watch = self._watch(table, counters=counters)
        table.set(process(PARSER, SERVER, cpu=300_000))
        counters.reading = replace(baseline, cpu_us=baseline.cpu_us + 12_000)
        self._read(watch, table, Work(12_000, 0), expected=Work(12_000, 0))


class FrozenZombie(unittest.TestCase):
    def test_a_zombie_receiver_settles_nothing_until_it_is_reaped(self) -> None:
        # The parser waits for its helper and exits before the next tick, so
        # its reading is frozen at the figure seen before it absorbed the
        # helper. Settling then would keep the helper's bytes and count them
        # again when the server reaps the parser.
        limits = replace(LIMITS, written_bytes=800)
        table = FakeTable()
        watch = Watch(limits, table=table, server_pid=SERVER.pid)
        table.set(
            process(PARSER, SERVER, written=300),
            process(HELPER, PARSER, written=300),
        )
        self.assertEqual(watch.read(FakeChild(table))[0].written_bytes, 600)
        zombie = ProcessReading(0, 0, 0, None, 1)
        table.set((ProcessEntry(PARSER, SERVER.pid), zombie))
        usage, reason = watch.read(FakeChild(table))
        self.assertIsNone(reason)
        self.assertLessEqual(usage.written_bytes, 600)
        table.set(absorbed=Work(written_bytes=600))
        usage, reason = watch.read(FakeChild(table))
        self.assertEqual(usage.written_bytes, 600)
        self.assertIsNone(reason)


class KernelReaders(unittest.TestCase):
    def _write_stat(
        self,
        root: Path,
        identity: ProcessIdentity,
        parent: ProcessIdentity,
        *,
        state: str = "Z",
    ) -> None:
        directory = root / str(identity.pid)
        directory.mkdir(exist_ok=True)
        fields = ["0"] * 22
        for index, value in {
            0: state,
            1: str(parent.pid),
            11: "13",
            12: "2",
            13: "7",
            14: "3",
            17: "1",
            19: str(identity.start_time),
            21: "5",
        }.items():
            fields[index] = value
        (directory / "stat").write_text(
            f"{identity.pid} (fictitious ) reader) " + " ".join(fields),
            encoding="utf-8",
        )
        (directory / "io").write_text(
            "rchar: 101\nwchar: 47\nwrite_bytes: 999\n", encoding="ascii"
        )

    def test_proc_reader_retains_zombies_and_reads_waited_cpu_and_wchar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_stat(root, PARSER, SERVER)
            table = ProcTable(root)
            self.assertEqual(table.list(), [ProcessEntry(PARSER, SERVER.pid)])
            ticks = os.sysconf("SC_CLK_TCK")
            expected = ProcessReading(
                5 * os.sysconf("SC_PAGE_SIZE"),
                15_000_000 // ticks,
                10_000_000 // ticks,
                47,
                1,
            )
            self.assertEqual(table.read(PARSER), expected)
            self.assertEqual(
                table.absorbed(PARSER.pid),
                Work(expected.children_cpu_us, 47),
            )
            self.assertIsNone(
                table.read(ProcessIdentity(PARSER.pid, PARSER.start_time + 1))
            )

    def test_pidfd_signal_requires_matching_start_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recycled = ProcessIdentity(PARSER.pid, PARSER.start_time + 100)
            self._write_stat(root, recycled, SERVER)
            table = ProcTable(root)
            with (
                patch(
                    "gideon.parse.watch.os.pidfd_open",
                    side_effect=lambda pid: os.open(os.devnull, os.O_RDONLY),
                ),
                patch("gideon.parse.watch.signal.pidfd_send_signal") as send,
            ):
                table.kill(PARSER)
                send.assert_not_called()
                table.kill(recycled)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], signal.SIGKILL)

    def test_cgroup_reader_reads_cpu_pid_and_oom_counters_from_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cpu.stat").write_text(
                "usage_usec 12345\nuser_usec 10000\n", encoding="ascii"
            )
            (root / "pids.events").write_text("max 17\n", encoding="ascii")
            (root / "memory.events").write_text(
                "low 0\noom 5\noom_kill 4\n", encoding="ascii"
            )
            counters = CgroupCounters(root)
            self.assertEqual(counters.read(), ContainerReading(12345, 17, 4))
            (root / "pids.events").write_text("max 18\n", encoding="ascii")
            self.assertEqual(counters.read(), ContainerReading(12345, 18, 4))

    def test_real_zombie_reads_without_its_refused_write_counter(self) -> None:
        table = ProcTable()
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        try:
            for _ in range(200):
                entry = next(e for e in table.list() if e.identity.pid == pid)
                with open(f"/proc/{pid}/stat", encoding="ascii") as stat:
                    if stat.read().rpartition(")")[2].split()[0] == "Z":
                        break
                os.sched_yield()
            reading = table.read(entry.identity)
            self.assertIsNotNone(reading)
            assert reading is not None
            self.assertIsNone(reading.written_bytes)
            self.assertEqual(reading.work(last_written=11).written_bytes, 11)
            own = next(e for e in table.list() if e.identity.pid == os.getpid())
            live = table.read(own.identity)
            assert live is not None
            self.assertIsInstance(live.written_bytes, int)
        finally:
            os.waitpid(pid, 0)
