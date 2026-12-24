"""Choose the source and window for Legal's ratings and read the keeping setting."""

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


def rule(kept_turns: str, chats: str) -> tuple[RatingsSource, int, int]:
    """Return the source, the sections' window, and the span it covers whole."""

    if kept_turns == _OFF:
        covered_days = retention.RETENTION_DAYS[chats]
        return "listed", min(sections.FEEDBACK_WINDOW_DAYS, covered_days), covered_days
    return "kept", sections.FEEDBACK_WINDOW_DAYS, retention.RETENTION_DAYS[kept_turns]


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
        selected, days, covered_days = rule(_kept_turns(config), config.retention.chats)
        # The listed count stays every row the frontend returned; the kept count is cut at the
        # window's whole second, as the kept statement's cutoff is.
        cutoff: int | None = None
        if selected == "kept":
            now = self.now()
            cutoff = int(sections.window_cutoff(now, days))
            reading = keptfeedback.read(self.query, now, covered_days)
        else:
            reading = owuifeedback.read_loaded(
                self.host, config, self.client_factory, model_id=LEGAL_PIPE_ID,
            )
        if isinstance(reading, Problem):
            return reading
        records = tuple(record for record in reading.records if record.model_id == LEGAL_PIPE_ID)
        in_window = len(records) if cutoff is None else sum(record.created_at >= cutoff for record in records)
        return SectionRatings(records, reading.skipped, in_window + reading.skipped, selected, days, covered_days)


def source(
    host: Host,
    site_path: PathLike,
    query: Callable[[str], tuple[str, ...] | Problem],
    now: Callable[[], float],
    client_factory: Callable[..., owui.Client] | None = None,
) -> _BoundSource:
    """Bind the ratings source without reading its inputs until called."""

    return _BoundSource(host, site_path, query, now, client_factory)


def keeping(host: Host, site_path: PathLike) -> Callable[[], str | Problem]:
    """Bind a lazy read of the site's kept-turns retention setting."""

    def read() -> str | Problem:
        config = owuifeedback.load_config(host, site_path)
        if isinstance(config, Problem):
            return config
        return _kept_turns(config)

    return read
