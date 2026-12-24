"""Define improvement report sections and their read-only host context.

Sections have ``product`` scope, printed only on a build box, or ``office``
scope, printed everywhere. Rows contain only ids, section numbers, register
tags, figure names, and numbers. Sections never read the build-box marker, and
this module's query seam is the report's only path to Postgres. Two sections
share Legal's ratings from the kept turns or the frontend through ``once``.
The context also shares lazy reads of release tags and the kept-turns setting.
Section reports carry named integer counts for recorders beside their printed rows.
The row states, the window with its cutoff and UTC format, and the metrics-row
parse loop live here so that no section imports another section module.
"""

import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal, Protocol, get_args

from gideon.evaluation.record import (
    EVAL_DATABASE,
    METRICS_ROLE,
    POSTGRES_SERVICE,
)
from gideon.host import report, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.improvement.feedback import RatingsSource, SectionRatings
from gideon.improvement.triggers import TriggerRegistry

type Scope = Literal["product", "office"]
type RowState = Literal[
    "fired", "not fired", "not yet measurable", "skipped", "refuse", "rated", "counted"
]
ROW_STATES: Final[tuple[RowState, ...]] = get_args(RowState.__value__)


@dataclass(frozen=True, slots=True)
class Row:
    """One content-free section row."""

    name: str
    state: RowState
    detail: str


@dataclass(frozen=True, slots=True)
class SectionReport:
    """A section header detail, its ordered rows, and its counts for recorders."""

    detail: str
    rows: tuple[Row, ...]
    counts: Mapping[str, int] = field(default_factory=dict)


def _unbound_candidates() -> Problem:
    return Problem(
        "the candidates reading is not bound",
        "Bind the candidates reader in the report context, then retry.",
    )


def _unbound_kept_turns() -> Problem:
    return Problem(
        "the kept-turns reading is not bound",
        "Bind the kept-turns reader in the report context, then retry.",
    )


@dataclass(frozen=True, slots=True)
class Context:
    """Read-only inputs shared with every improvement section.

    ``feedback`` reads Legal's ratings from the kept turns or the frontend.
    ``candidates`` reads the count and age of accepted candidates still waiting.
    ``kept_turns`` reads the site's kept-turns retention setting.
    ``now`` supplies the seconds clock used by time-windowed sections.
    ``release_tags`` reads the checkout's release tag commits once when
    needed by a measure.
    """

    host: Host
    checkout_root: Path
    rendered_dir: Path
    registry: TriggerRegistry
    build_box: bool
    query: Callable[[str], tuple[str, ...] | Problem]
    feedback: Callable[[], SectionRatings | Problem]
    now: Callable[[], float]
    candidates: Callable[[], Mapping[str, tuple[int | float, ...]] | Problem] = field(
        default=_unbound_candidates, kw_only=True,
    )
    kept_turns: Callable[[], str | Problem] = field(
        default=_unbound_kept_turns, kw_only=True,
    )
    release_tags: Callable[[], Mapping[str, str] | Problem] = field(
        init=False, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        from gideon.improvement.omissionruns import read_tag_commits

        object.__setattr__(
            self, "release_tags", once(partial(read_tag_commits, self.host, self.checkout_root)),
        )


class Section(Protocol):
    """One report section with a scope and a context-based renderer."""

    @property
    def name(self) -> str: ...

    @property
    def scope(self) -> Scope: ...

    def render(self, context: Context) -> SectionReport | Problem: ...


def read_fix() -> str:
    """The command to retry a metrics read with root and the stack available."""

    return f"Run {report.command('proposals')} as root with the stack up, then retry."


def once[T](read: Callable[[], T]) -> Callable[[], T]:
    """Call ``read`` on the first call and hand its result, a problem included,
    to every later one, so two sections over one input read it once per run."""

    results: list[T] = []

    def read_once() -> T:
        if not results:
            results.append(read())
        return results[0]

    return read_once


def read_rows(
    host: Host, rendered_dir: PathLike, sql: str
) -> tuple[str, ...] | Problem:
    """Run a metrics-role read query and return its non-empty output rows."""

    argv = stack.exec_argv(
        rendered_dir,
        POSTGRES_SERVICE,
        "psql",
        "-U",
        METRICS_ROLE,
        "-d",
        EVAL_DATABASE,
        "-v",
        "ON_ERROR_STOP=1",
        "-tA",
        "-f",
        "-",
    )
    try:
        result = host.run(argv, input=sql)
    except (OSError, subprocess.SubprocessError):
        return Problem("metrics reader command could not run", read_fix())
    if result.returncode != 0:
        return Problem(
            f"metrics reader failed with exit code {result.returncode}", read_fix()
        )
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


RATED_STATE: Final[RowState] = "rated"
FEEDBACK_WINDOW_DAYS: Final[int] = 30
RATINGS_SOURCE_WORDS: Final[Mapping[RatingsSource, str]] = {
    "kept": "kept turns",
    "listed": "frontend rows",
}
TIME_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%SZ"
_SECONDS_PER_DAY: Final[int] = 24 * 60 * 60


def window_cutoff(now: float, days: int = FEEDBACK_WINDOW_DAYS) -> float:
    """Return the window's cutoff in epoch seconds."""

    return now - days * _SECONDS_PER_DAY


def utc_time(seconds: float) -> str:
    """Format epoch seconds as a UTC timestamp."""

    return datetime.fromtimestamp(seconds, UTC).strftime(TIME_FORMAT)


def parse_lines[T](
    lines: tuple[str, ...], read: Callable[[str], T | None], problem: str
) -> tuple[T, ...] | Problem:
    """Read metrics rows in order and report unreadable rows by count."""

    parsed: list[T] = []
    unreadable = 0
    for line in lines:
        row = read(line)
        if row is None:
            unreadable += 1
        else:
            parsed.append(row)
    if unreadable:
        return Problem(problem.format(count=unreadable), read_fix())
    return tuple(parsed)
