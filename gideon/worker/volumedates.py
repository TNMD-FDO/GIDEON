"""Check recorded decision dates against the lower medians of their federal reporter volumes."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Final, Literal

NEAR_DAYS: Final = 365  # E67 starting value: maximum distance from the median in days.
VOLUME_FLOOR: Final = 20  # E67 starting value: minimum distinct clusters for a median.

Reporter = Literal["f", "f2d", "f3d", "f4th", "f_appx"]
Volume = tuple[Reporter, str]

# exempt: closed vocabulary of snapshot spellings and their space-free log words.
REPORTERS: Final[Mapping[str, Reporter]] = {
    "F.": "f",
    "F.2d": "f2d",
    "F.3d": "f3d",
    "F.4th": "f4th",
    "F. App'x": "f_appx",
    "F. App’x": "f_appx",
    "Fed. Appx.": "f_appx",
}


@dataclass(frozen=True, slots=True)
class VolumeDateRow:
    """One opinion's recorded date and cites."""

    doc_id: str
    cluster_id: int
    decided_date: date
    reporter_cites: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VolumeDateResult:
    """Every document's verdict and the distinct contradicted clusters per reporter."""

    by_doc: Mapping[str, bool]
    by_reporter: Mapping[Reporter, int]


def parse_volume(cite: str) -> Volume | None:
    """Read the reporter and volume from a cite joined by the ingest."""

    volume, _, rest = cite.partition(" ")
    spelling, _, page = rest.rpartition(" ")
    reporter = REPORTERS.get(spelling)
    if reporter is None or not volume or not page:
        return None
    return reporter, volume


def check_dates(rows: Iterable[VolumeDateRow]) -> VolumeDateResult:
    """Check one court's rows, using the earliest recorded date for each cluster's median contribution."""

    cluster_dates: dict[int, date] = {}
    members: defaultdict[Volume, set[int]] = defaultdict(set)
    row_volumes: list[tuple[VolumeDateRow, set[Volume]]] = []
    for row in rows:
        cluster_id = row.cluster_id
        cluster_dates[cluster_id] = min(cluster_dates.get(cluster_id, row.decided_date), row.decided_date)
        volumes = {volume for cite in row.reporter_cites if (volume := parse_volume(cite)) is not None}
        row_volumes.append((row, volumes))
        for volume in volumes:
            members[volume].add(cluster_id)

    medians: dict[Volume, date] = {}
    for volume, clusters in members.items():
        if len(clusters) >= VOLUME_FLOOR:
            dates = sorted(cluster_dates[cluster_id] for cluster_id in clusters)
            medians[volume] = dates[(len(dates) - 1) // 2]

    by_doc: dict[str, bool] = {}
    flagged: defaultdict[Reporter, set[int]] = defaultdict(set)
    for row, volumes in row_volumes:
        contradicted = False
        for volume in volumes:
            median = medians.get(volume)
            if median is not None and abs((row.decided_date - median).days) > NEAR_DAYS:
                contradicted = True
                flagged[volume[0]].add(row.cluster_id)
        by_doc[row.doc_id] = contradicted

    return VolumeDateResult(by_doc, {reporter: len(clusters) for reporter, clusters in flagged.items()})
