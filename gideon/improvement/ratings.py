"""Choose the source and available window for Legal's ratings."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from gideon.host import owui, retention, site
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.improvement import keptfeedback, owuifeedback, sections
from gideon.improvement.feedback import RatingsSource, SectionRatings

_OFF: Final = "off"


def rule(kept_turns: str, chats: str) -> tuple[RatingsSource, int]:
    """Use the kept window or the portion still available from the frontend."""

    if kept_turns == _OFF:
        return "listed", min(sections.FEEDBACK_WINDOW_DAYS, retention.RETENTION_DAYS[chats])
    return "kept", sections.FEEDBACK_WINDOW_DAYS


def _kept_turns(config: site.SiteConfig) -> str:
    return config.retention.kept_turns


@dataclass(frozen=True, slots=True)
class _BoundSource:
    host: Host
    site_path: PathLike
    query: Callable[[str], tuple[str, ...] | Problem]
    now: Callable[[], float]
    client_factory: Callable[..., owui.Client] | None

    def read(self) -> SectionRatings | Problem:
        config = owuifeedback.load_config(self.host, self.site_path)
        if isinstance(config, Problem):
            return config
        selected, days = rule(_kept_turns(config), config.retention.chats)
        if selected == "kept":
            reading = keptfeedback.read(self.query, self.now())
        else:
            reading = owuifeedback.read_loaded(
                self.host, config, self.client_factory, model_id=LEGAL_PIPE_ID,
            )
        if isinstance(reading, Problem):
            return reading
        records = tuple(record for record in reading.records if record.model_id == LEGAL_PIPE_ID)
        return SectionRatings(records, reading.skipped, len(records) + reading.skipped, selected, days)


def source(
    host: Host,
    site_path: PathLike,
    query: Callable[[str], tuple[str, ...] | Problem],
    now: Callable[[], float],
    client_factory: Callable[..., owui.Client] | None = None,
) -> _BoundSource:
    """Bind the ratings source without reading its inputs until called."""

    return _BoundSource(host, site_path, query, now, client_factory)
