"""Count reviewed candidates awaiting intake and measure the oldest wait in days."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from gideon.host import site
from gideon.host.report import Problem
from gideon.host.sysio import PathLike
from gideon.improvement import candidatesfile


@dataclass(frozen=True, slots=True, repr=False)
class _BoundSource:
    host: candidatesfile.CandidatesHost
    candidates_path: PathLike
    site_path: PathLike
    now: Callable[[], float]

    def read(self) -> dict[str, tuple[int]] | Problem:
        markers = candidatesfile.read_markers(self.host, self.candidates_path)
        if isinstance(markers, Problem):
            return markers

        waiting: list[date] = []
        for marker in markers:
            if marker.kind == "malformed":
                return Problem(
                    f"candidate block {marker.index} has a malformed marker",
                    "Use # reviewed <role-id> <date> or # taken <eval-vN> <role-id> <date> "
                    "with an ISO date and an optional accept= list, then retry.",
                )
            if marker.on is not None:
                waiting.append(marker.on)

        oldest_waiting_days = 0
        if waiting:
            loaded = site.load_site(Path(self.site_path), host=self.host)
            if loaded.errors or loaded.config is None:
                return Problem(site.render_errors(loaded.errors), "Correct the site file, then retry.")
            today = candidatesfile.office_date(loaded.config.office.timezone, self.now())
            oldest_waiting_days = max(0, (today - min(waiting)).days)
        return {
            "accepted_waiting": (len(waiting),),
            "oldest_waiting_days": (oldest_waiting_days,),
        }


def source(
    host: candidatesfile.CandidatesHost,
    candidates_path: PathLike,
    site_path: PathLike,
    now: Callable[[], float],
) -> _BoundSource:
    """Bind the candidates reading without accessing its inputs until read."""

    return _BoundSource(host, candidates_path, site_path, now)
