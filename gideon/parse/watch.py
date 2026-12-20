"""Read the parse's process tree, resource counters, and terminate its processes."""

from __future__ import annotations

import os
import signal
import stat
from collections import defaultdict, deque
from collections.abc import Generator, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .limits import SCRATCH_ENTRIES, Limits
from .protocol import Usage


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_time: int


@dataclass(frozen=True)
class ProcessEntry:
    identity: ProcessIdentity
    parent: int


@dataclass(frozen=True)
class Work:
    cpu_us: int = 0
    written_bytes: int = 0

    def __add__(self, other: Work) -> Work:
        return Work(
            self.cpu_us + other.cpu_us, self.written_bytes + other.written_bytes
        )

    def rise(self, previous: Work) -> Work:
        cpu = self.cpu_us - previous.cpu_us
        written = self.written_bytes - previous.written_bytes
        if cpu < 0 or written < 0:
            raise ValueError("parse work counter regressed")
        return Work(cpu, written)

    def shortfall(self, received: Work) -> Work:
        return Work(
            max(0, self.cpu_us - received.cpu_us),
            max(0, self.written_bytes - received.written_bytes),
        )


@dataclass(frozen=True)
class ProcessReading:
    resident_bytes: int
    cpu_us: int
    children_cpu_us: int
    # None when the kernel refuses the write counter (a zombie, or a
    # non-dumpable process); the figure last seen stands in.
    written_bytes: int | None
    threads: int

    def work(self, last_written: int = 0) -> Work:
        written = self.written_bytes
        return Work(
            self.cpu_us + self.children_cpu_us,
            last_written if written is None else written,
        )


class ProcessTable(Protocol):
    """List process identities, then read or signal those identities individually."""

    def list(self) -> Sequence[ProcessEntry]: ...

    def read(self, identity: ProcessIdentity) -> ProcessReading | None: ...

    def absorbed(self, server_pid: int) -> Work: ...

    def kill(self, identity: ProcessIdentity) -> None: ...

    def reap(self, identity: ProcessIdentity) -> None: ...


@dataclass(frozen=True)
class _Stat:
    entry: ProcessEntry
    resident_bytes: int
    cpu_us: int
    children_cpu_us: int
    threads: int


# A non-dumpable process cannot open its own /proc io file again, but a
# descriptor opened before the mark still reads, since the kernel always lets
# a process read itself. Keyed by pid so a forked copy never reads its parent's.
_HELD_IO: dict[int, int] = {}


def hold_own_counters() -> None:
    """Open this process's write counter before it becomes non-dumpable."""

    pid = os.getpid()
    if pid not in _HELD_IO:
        _HELD_IO[pid] = os.open(f"/proc/{pid}/io", os.O_RDONLY)


def _counter_text(text: str, name: str) -> int:
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == name:
            if len(fields) == 2 and fields[1].isdigit():
                return int(fields[1])
            break
    raise ValueError("invalid kernel counter")


def _counter(path: Path, name: str) -> int:
    return _counter_text(path.read_text(encoding="ascii"), name)


class ProcTable:
    """Read Linux procfs without exposing process command names."""

    def __init__(self, root: Path = Path("/proc")) -> None:
        self.root = root
        self._ticks = os.sysconf("SC_CLK_TCK")
        self._page_bytes = os.sysconf("SC_PAGE_SIZE")

    def _stat(self, pid: int) -> _Stat | None:
        try:
            text = (self.root / str(pid) / "stat").read_text(
                encoding="utf-8", errors="replace"
            )
        except (FileNotFoundError, ProcessLookupError):
            return None
        _, closing, tail = text.rpartition(")")
        fields = tail.split()
        if not closing or len(fields) < 22:
            raise ValueError("invalid process stat")
        # The first field after the command is field 3. CPU values are ticks,
        # start time is field 22, and RSS is field 24 (in pages).
        return _Stat(
            ProcessEntry(ProcessIdentity(pid, int(fields[19])), int(fields[1])),
            max(0, int(fields[21])) * self._page_bytes,
            (int(fields[11]) + int(fields[12])) * 1_000_000 // self._ticks,
            (int(fields[13]) + int(fields[14])) * 1_000_000 // self._ticks,
            int(fields[17]),
        )

    def list(self) -> Sequence[ProcessEntry]:
        pids = sorted(
            int(path.name) for path in self.root.iterdir() if path.name.isdecimal()
        )
        entries = []
        for pid in pids:
            try:
                current = self._stat(pid)
            except PermissionError:
                # A host's procfs can hide processes of other users.
                continue
            if current is not None:
                entries.append(current.entry)
        return entries

    def _written(self, pid: int) -> int:
        # wchar measures successful writes, including those to tmpfs and
        # files that are later deleted. Waited-for children's I/O is included.
        held = _HELD_IO.get(pid) if self.root == Path("/proc") else None
        if held is not None:
            return _counter_text(os.pread(held, 4096, 0).decode("ascii"), "wchar:")
        return _counter(self.root / str(pid) / "io", "wchar:")

    def read(self, identity: ProcessIdentity) -> ProcessReading | None:
        current = self._stat(identity.pid)
        if current is None or current.entry.identity != identity:
            return None
        written: int | None
        try:
            written = self._written(identity.pid)
        except (FileNotFoundError, ProcessLookupError):
            return None
        except PermissionError:
            # The kernel refuses the write counter of a zombie and of a
            # non-dumpable process, which a forked child stays until it execs.
            # The figure is then the last one seen, and the tick settles
            # nothing against it.
            written = None
        # The separate io read must belong to the same process as the stat.
        after = self._stat(identity.pid)
        if after is None or after.entry.identity != identity:
            return None
        return ProcessReading(
            current.resident_bytes,
            current.cpu_us,
            current.children_cpu_us,
            written,
            current.threads,
        )

    def absorbed(self, server_pid: int) -> Work:
        current = self._stat(server_pid)
        if current is None:
            raise OSError("parse server counters unavailable")
        return Work(current.children_cpu_us, self._written(server_pid))

    def kill(self, identity: ProcessIdentity) -> None:
        try:
            descriptor = os.pidfd_open(identity.pid)
        except ProcessLookupError:
            return
        try:
            current = self._stat(identity.pid)
            if current is not None and current.entry.identity == identity:
                # The pidfd still refers to this task if its numeric pid is
                # reused between the identity check and the actual signal.
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)

    def reap(self, identity: ProcessIdentity) -> None:
        current = self._stat(identity.pid)
        if current is not None and current.entry.identity == identity:
            with suppress(ChildProcessError):
                os.waitpid(identity.pid, 0)


def descendants(entries: Sequence[ProcessEntry], server_pid: int) -> list[ProcessEntry]:
    """Return descendants in ancestor-first order, including adopted orphans."""

    children: dict[int, list[ProcessEntry]] = defaultdict(list)
    for entry in entries:
        if entry.parent != 0 and entry.identity.pid != server_pid:
            children[entry.parent].append(entry)
    pending = deque(children[server_pid])
    result = []
    while pending:
        entry = pending.popleft()
        result.append(entry)
        pending.extend(children[entry.identity.pid])
    return result


def _scratch_entries(root: Path) -> Generator[int, None, None]:
    """Yield apparent entry sizes without following links during the walk."""

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_descriptor = os.open(root, flags)
    except FileNotFoundError:
        return
    try:
        stack = [(root_descriptor, os.scandir(root_descriptor))]
    except BaseException:
        os.close(root_descriptor)
        raise

    def enter(descriptor: int) -> None:
        try:
            stack.append((descriptor, os.scandir(descriptor)))
        except BaseException:
            os.close(descriptor)
            raise

    try:
        while stack:
            descriptor, entries = stack[-1]
            try:
                entry = next(entries)
            except StopIteration:
                stack.pop()
                entries.close()
                os.close(descriptor)
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                yield 0
                continue
            yield info.st_size
            if stat.S_ISDIR(info.st_mode):
                # A reader may remove or replace the entry while it is scanned.
                try:
                    enter(os.open(entry.name, flags, dir_fd=descriptor))
                except (FileNotFoundError, NotADirectoryError):
                    continue
    finally:
        for descriptor, entries in reversed(stack):
            entries.close()
            os.close(descriptor)


def scratch_usage(locations: Sequence[Path]) -> tuple[int, int]:
    """Sum bytes and entries, stopping once the entry ceiling has been passed."""

    # A location inside another listed location is already covered by its walk.
    roots: list[Path] = []
    size = count = 0
    for root in sorted(set(locations), key=lambda path: len(path.parts)):
        if any(root.is_relative_to(ancestor) for ancestor in roots):
            continue
        roots.append(root)
        with closing(_scratch_entries(root)) as entries:
            for entry_size in entries:
                size += entry_size
                count += 1
                if count > SCRATCH_ENTRIES:
                    return size, count
    return size, count


@dataclass(frozen=True)
class ContainerReading:
    cpu_us: int
    pids_max: int
    oom_kill: int


class ContainerCounters(Protocol):
    def read(self) -> ContainerReading: ...


class CgroupCounters:
    """Read the parse container's cgroup v2 counters."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def current(cls) -> CgroupCounters | None:
        # A host process shares its cgroup with work unrelated to the parse.
        if not Path("/.dockerenv").exists():
            return None
        for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
            if line.startswith("0::/"):
                group = Path(line[3:])
                if ".." not in group.parts:
                    return cls(Path("/sys/fs/cgroup") / group.relative_to("/"))
        raise ValueError("parse container cgroup v2 membership unavailable")

    def read(self) -> ContainerReading:
        return ContainerReading(
            _counter(self.root / "cpu.stat", "usage_usec"),
            _counter(self.root / "pids.events", "max"),
            _counter(self.root / "memory.events", "oom_kill"),
        )


class Child(Protocol):
    pid: int
    returncode: int | None

    def wait(self) -> int: ...

    def poll(self) -> int | None: ...


class Watch:
    """Measure a parse from the readings taken before its child starts."""

    def __init__(
        self,
        limits: Limits,
        *,
        table: ProcessTable | None = None,
        counters: ContainerCounters | None = None,
        server_pid: int | None = None,
    ) -> None:
        self.limits = limits
        self.table = table if table is not None else ProcTable()
        self.counters = counters
        self.server_pid = os.getpid() if server_pid is None else server_pid
        self._baseline = self._process_work(self.table.absorbed(self.server_pid))
        self._container_baseline = counters.read() if counters is not None else None
        self._previous_absorbed = self._baseline
        self._previous: dict[ProcessIdentity, Work] = {}
        self._kept = Work()
        self._peak_resident = 0
        self._peak_processes = 0
        self._peak_threads = 0

    def _process_work(self, work: Work) -> Work:
        # In a container the CPU figure comes exclusively from its cgroup.
        return work if self.counters is None else Work(written_bytes=work.written_bytes)

    def _total(
        self,
        listed: set[ProcessIdentity],
        current: dict[ProcessIdentity, Work],
        absorbed: Work,
        stale: bool,
    ) -> Work:
        # A missing reading may have rolled into an ancestor after that
        # ancestor was read. Keep the last complete reading as the settlement
        # baseline until every such departure is visible in the list itself.
        if not stale and not (self._previous.keys() & (listed - current.keys())):
            gone = self._previous.keys() - listed
            common = self._previous.keys() & current.keys()
            received = absorbed.rise(self._previous_absorbed) + sum(
                (
                    current[identity].rise(self._previous[identity])
                    for identity in common
                ),
                Work(),
            )
            disappeared = sum((self._previous[identity] for identity in gone), Work())
            self._kept += disappeared.shortfall(received)
            self._previous = current
            self._previous_absorbed = absorbed
        return (
            sum(current.values(), Work()) + absorbed.rise(self._baseline) + self._kept
        )

    def read(self, child: Child) -> tuple[Usage, str | None]:
        entries = self.table.list()
        absorbed = self._process_work(self.table.absorbed(self.server_pid))
        parse = descendants(entries, self.server_pid)
        current = {}
        resident = threads = 0
        # A zombie's write figure is the one last seen while it lived, so it
        # misses what it absorbed since; a tick holding one settles nothing.
        frozen = False
        for entry in parse:
            reading = self.table.read(entry.identity)
            if reading is not None:
                frozen = frozen or reading.written_bytes is None
                # A zombie keeps the write figure last seen for it; its parent's
                # counter receives the whole figure when it waits.
                last = self._previous.get(entry.identity, Work()).written_bytes
                current[entry.identity] = self._process_work(reading.work(last))
                resident += reading.resident_bytes
                threads += reading.threads
        total = self._total(
            {entry.identity for entry in entries},
            current,
            absorbed,
            stale=frozen or len(current) != len(parse),
        )
        self._peak_resident = max(self._peak_resident, resident)
        self._peak_processes = max(self._peak_processes, len(parse))
        self._peak_threads = max(self._peak_threads, threads)

        cpu = total.cpu_us
        reason = None
        if self.counters is not None:
            assert self._container_baseline is not None
            counters = self.counters.read()
            cpu = counters.cpu_us - self._container_baseline.cpu_us
            if cpu < 0:
                raise ValueError("container CPU counter regressed")
            if counters.oom_kill > self._container_baseline.oom_kill:
                reason = "memory"
            elif counters.pids_max > self._container_baseline.pids_max:
                reason = "processes"
        if reason is None:
            if self._peak_resident > self.limits.memory_bytes:
                reason = "memory"
            elif cpu > self.limits.cpu_seconds * 1_000_000:
                reason = "cpu"
            elif total.written_bytes > self.limits.written_bytes:
                reason = "written"
            elif self._peak_processes > self.limits.processes:
                reason = "processes"
        return Usage(
            cpu_ms=cpu // 1000,
            peak_resident_bytes=self._peak_resident,
            written_bytes=total.written_bytes,
            peak_processes=self._peak_processes,
            peak_threads=self._peak_threads,
        ), reason

    def kill(self, child: Child) -> None:
        # Kill ancestors first to stop further forks. Repeat the list after
        # reaping so a newly adopted descendant is included too.
        leader: ProcessIdentity | None = None
        while True:
            parse = descendants(self.table.list(), self.server_pid)
            if not parse:
                if child.poll() is None:
                    raise OSError("parse child missing from process table")
                return
            for entry in parse:
                self.table.kill(entry.identity)
            if child.returncode is None:
                leader = next(
                    (
                        entry.identity
                        for entry in parse
                        if entry.identity.pid == child.pid
                    ),
                    None,
                )
                if leader is not None:
                    child.wait()
            for entry in parse:
                if entry.identity != leader:
                    self.table.reap(entry.identity)
