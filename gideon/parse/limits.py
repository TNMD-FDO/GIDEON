"""Resource bounds and the closed vocabulary of parse failures."""

import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

# E73 starting value: headroom over a published 6.2 GB peak; one page measured 1.98 GB.
MEMORY_BYTES: Final = 8_000_000_000
# E73 starting value: leave five minutes for chunking, embedding and indexing.
WALL_SECONDS: Final = 1_500
# E73 starting value: the wall bound at four CPU threads.
CPU_SECONDS: Final = 6_000
# E73 starting value: leave five minutes of the wall bound for the plain decode,
# model load and stage shutdown.
LAYOUT_SECONDS: Final = 1_200
# E73 starting value: the thread count assumed by the CPU bound.
LAYOUT_THREADS: Final = 4
# E73 starting value: leave room for decoding and model load within the CPU bound.
OCR_SECONDS: Final = 600
# E73 starting value: the processor count the OCR engine was measured at.
OCR_THREADS: Final = 8
# E73 starting value: twice the census's 1 GiB decoded PDF bound, for input and output.
SCRATCH_BYTES: Final = 2 * 1024**3
# E73 starting value: four times the scratch bound, allowing reuse of the space.
WRITTEN_BYTES: Final = 8 * 1024**3
# E73 starting value: headroom for 100,000 eight-column rows; corrected by
# measured matter sheet sizes and the worker's peak memory during assembly.
SHEET_OUTPUT_BYTES: Final = 128 * 1024**2
# E73 starting value: the sheet allowance for both the page wire and its assembled text.
PDF_OUTPUT_BYTES: Final = 128 * 1024**2
# E73 starting value: the sheet allowance for the document wire and composed text,
# corrected by measured matter documents and the worker's peak memory during assembly.
WORD_OUTPUT_BYTES: Final = 128 * 1024**2
# E73 starting value: the Word allowance, corrected by measured matter decks.
PRESENTATION_OUTPUT_BYTES: Final = 128 * 1024**2
# E73 starting value: the Word allowance for the block wire and composed text,
# corrected by measured matter pages and the worker's peak memory during assembly.
HTML_OUTPUT_BYTES: Final = 128 * 1024**2
# E73 starting value: room for sequential OCR helpers and their parent.
# Threads are counted separately.
PROCESSES: Final = 8
# E73 starting value: 1.5 pages per second over the wall bound, rounded down.
PAGES: Final = 2_000
# E73 starting value: an attachment in a message in a mailbox in an archive.
NESTING_DEPTH: Final = 4
# E75 starting value: each member meets the extraction hook's upload size limit.
MEMBER_SIZE_BYTES: Final = 200 * 1024 * 1024
# E73 starting value: bound the number of file links and upload jobs one archive can create.
MEMBER_COUNT: Final = 10_000
# E73 starting value: leave space for repetitive text while bounding expansion per member.
MEMBER_RATIO: Final = 100
# E73 starting value: small files can compress well while using little scratch space.
MEMBER_RATIO_FLOOR_BYTES: Final = 1024**2

# exempt: ten readings per second give the watchdog a bounded polling interval.
WATCH_SECONDS: Final = 0.1
# exempt: an idle local socket must release the parse slot after this interval.
STALL_SECONDS: Final = 15.0
# exempt: a separate entry ceiling bounds the work of walking even empty files.
SCRATCH_ENTRIES: Final = 10_000
# exempt: open connections beyond this wait in the kernel's backlog, so idle
# callers cannot spend the server's descriptors.
PEER_CEILING: Final = 32
# exempt: a stop gives the connected caller this long to take its cancellation.
STOP_DRAIN_SECONDS: Final = 2.0

# Zero is reserved for a successful wire answer. Existing codes are stable.
REASON_CODES: Final = MappingProxyType(
    {
        "memory": 1,
        "cpu": 2,
        "wall": 3,
        "written": 4,
        "scratch": 5,
        "processes": 6,
        "busy": 7,
        "cancelled": 8,
        "pages": 9,
        "nesting": 10,
        "invalid": 11,
        "reader": 12,
        "local": 13,
        "undecodable": 14,
        "empty": 15,
        "media": 16,
        "case-file": 17,
        "database": 18,
        "disk-image": 19,
        "program": 20,
        "encrypted": 21,
        "zeros": 22,
        "unlisted": 23,
        "damaged": 24,
        "split": 25,
        "members": 26,
        "models": 27,
    }
)
READER_LIMIT_REASONS: Final = frozenset({"pages", "nesting", "written", "members"})
READER_REFUSAL_REASONS: Final = frozenset(
    {"undecodable", "empty", "media", "case-file", "database", "disk-image",
     "program", "encrypted", "zeros", "unlisted", "damaged", "split", "models"}
)
BOUND_REASONS: Final = frozenset(
    {"memory", "cpu", "wall", "written", "scratch", "processes", "pages", "nesting", "members"}
)


@dataclass(frozen=True)
class Limits:
    memory_bytes: int = MEMORY_BYTES
    wall_seconds: float = WALL_SECONDS
    cpu_seconds: float = CPU_SECONDS
    scratch_bytes: int = SCRATCH_BYTES
    written_bytes: int = WRITTEN_BYTES
    processes: int = PROCESSES
    pages: int = PAGES
    nesting_depth: int = NESTING_DEPTH
    member_count: int = MEMBER_COUNT
    member_ratio: int = MEMBER_RATIO
    member_ratio_floor_bytes: int = MEMBER_RATIO_FLOOR_BYTES

    def __post_init__(self) -> None:
        for value in (
            self.memory_bytes,
            self.scratch_bytes,
            self.written_bytes,
            self.processes,
            self.pages,
            self.nesting_depth,
            self.member_count,
            self.member_ratio,
            self.member_ratio_floor_bytes,
        ):
            if type(value) is not int or value < 0:
                raise ValueError(
                    "parse byte and count bounds must be non-negative integers"
                )
        for seconds in (self.wall_seconds, self.cpu_seconds):
            if (
                type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds < 0
            ):
                raise ValueError("parse time bounds must be finite and non-negative")


class LimitExceeded(Exception):
    """A reader reached a bound that it measures itself."""

    def __init__(self, reason: str) -> None:
        if reason not in READER_LIMIT_REASONS:
            raise ValueError("unknown reader limit reason")
        self.reason = reason
        super().__init__(reason)


class ReaderRefusal(Exception):
    """A reader could not accept the supplied file for a named reason."""

    def __init__(self, reason: str) -> None:
        if reason not in READER_REFUSAL_REASONS:
            raise ValueError("unknown reader refusal reason")
        self.reason = reason
        super().__init__(reason)
