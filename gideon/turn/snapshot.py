"""Decide whether the facts stated by a case cite postdate a pinned snapshot."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Final, Literal, get_args

from gideon.casecite.found import CaseCiteFacts

type SnapshotVerdict = Literal["after", "before", "undecided"]
SNAPSHOT_VERDICTS: Final[tuple[SnapshotVerdict, ...]] = get_args(SnapshotVerdict.__value__)
_INTEGER_VOLUME = re.compile(r"[0-9]+")


@dataclass(frozen=True, slots=True)
class SnapshotDates:
    """The earliest and latest case-law dates among the pinned labels."""

    earliest: date = field(repr=False)
    latest: date = field(repr=False)


def pinned_dates(case_law_dates: Iterable[str]) -> SnapshotDates:
    """Build the date range from the court file's pinned corpus dates."""

    dates = tuple(map(date.fromisoformat, case_law_dates))
    return SnapshotDates(min(dates), max(dates))


def _reporter_volume(cite: CaseCiteFacts) -> tuple[str, int] | None:
    if not cite.reporter or cite.volume is None or not _INTEGER_VOLUME.fullmatch(cite.volume):
        return None
    volume = int(cite.volume)
    # Ignore a matching year because year-numbered citation series use it as the volume.
    if volume == cite.year:
        return None
    return cite.reporter, volume


def needs_volumes(cite: CaseCiteFacts | None, dates: SnapshotDates) -> bool:
    """Say whether the verdict requires the snapshot's reporter volumes."""

    return (
        cite is not None
        and cite.full_date is None
        and cite.year is not None
        and dates.earliest.year <= cite.year <= dates.latest.year
        and _reporter_volume(cite) is not None
    )


def snapshot_verdict(
    cite: CaseCiteFacts | None, dates: SnapshotDates, volumes: Mapping[str, int] | None = None,
) -> SnapshotVerdict | None:
    """Decide the cite's relation to the snapshot, or return None pending a volume read."""

    if cite is None:
        return "undecided"
    if cite.full_date is not None:
        if cite.full_date > dates.latest:
            return "after"
        if cite.full_date <= dates.earliest:
            return "before"
        return "undecided"
    if cite.year is None:
        return "undecided"
    if cite.year > dates.latest.year:
        return "after"
    if cite.year < dates.earliest.year:
        return "before"
    reporter_volume = _reporter_volume(cite)
    if reporter_volume is None:
        return "undecided"
    if volumes is None:
        return None
    reporter, volume = reporter_volume
    newest = volumes.get(reporter)
    if newest is None:
        return "undecided"
    return "after" if volume > newest else "before"
