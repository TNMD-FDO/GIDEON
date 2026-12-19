"""Read Grafana's page alerts and format the needs-attention block."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from gideon.host import grafana, site, stack, tls
from gideon.host.report import Problem, one_line
from gideon.host.sysio import Host, PathLike, RealHost
from gideon.status.glance import age_text

PAGE_CLASS: Final[str] = "page"
SITE_PATH: Final = Path("/etc/gideon/site.yaml")
# exempt: socket timeout for the page read shown in the command menu.
_MENU_REQUEST_TIMEOUT: Final = 3.0
_LONG_FRACTION: Final[re.Pattern[str]] = re.compile(r"(\.\d{6})\d+(?=Z|[+-]\d{2}:\d{2}$)")


def _grafana_fix() -> str:
    return stack.logs_fix("/etc/gideon/rendered", "grafana")


@dataclass(frozen=True, slots=True)
class Page:
    """One firing page and the operator-facing context attached to it."""

    title: str
    summary: str
    runbook: str
    started_at: datetime | None
    suppressed: bool


def _started_at(value: str) -> datetime | None:
    normalized = _LONG_FRACTION.sub(r"\1", value)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def pages(alerts: Iterable[grafana.Alert]) -> tuple[Page, ...]:
    """Select alerts by page class and order them stably."""

    result = tuple(
        Page(
            title=alert.labels.get("alertname", ""),
            summary=alert.annotations.get("summary", ""),
            runbook=alert.annotations.get("runbook", ""),
            started_at=_started_at(alert.starts_at),
            suppressed=alert.state == "suppressed",
        )
        for alert in alerts
        if alert.labels.get("class") == PAGE_CLASS
    )
    return tuple(
        sorted(
            result,
            key=lambda page: (
                page.started_at is None,
                page.started_at or datetime.max.replace(tzinfo=UTC),
                page.title,
            ),
        )
    )


def runbook_path(page: Page, root: Path) -> str:
    """Resolve a relative runbook path under the running tree."""

    runbook = page.runbook
    if runbook and not runbook.startswith("/") and "://" not in runbook:
        return str(root / runbook)
    return runbook


def _firing_parts(page: Page, now: datetime) -> tuple[str, str]:
    age = "unknown" if page.started_at is None else age_text(now, page.started_at)
    marker = "silenced, " if page.suppressed else ""
    return marker, age


def firing_text(page: Page, now: datetime) -> str:
    """Describe a page's firing age and whether it is silenced."""

    marker, age = _firing_parts(page, now)
    return f"{marker}firing {age}"


def page_line(page: Page, now: datetime, root: Path) -> str:
    """Render a page with its summary, runbook, and firing age."""

    parts = [part for part in (page.title, page.summary) if part]
    detail = ": ".join(parts)
    if runbook := runbook_path(page, root):
        detail += f" — {runbook}"
    marker, age = _firing_parts(page, now)
    return one_line(f"{detail} ({marker}firing {age})")


def problem_text(problem: Problem) -> str:
    """Describe a status check that could not be completed."""

    return f"could not check — {problem.problem}"


def read_pages(connect: Callable[[], grafana.Client]) -> tuple[Page, ...] | Problem:
    """Read and select pages, converting Grafana and transport failures."""

    try:
        alerts = connect().get_alerts()
    except grafana.GrafanaError as exc:
        return Problem(exc.problem, grafana.failure_fix(exc, _grafana_fix()))
    except OSError:
        return Problem("Grafana request failed.", _grafana_fix())
    return pages(alerts)


def attention_result(
    host: Host, hostname: str, *, client_factory: Callable[..., grafana.Client] | None = None,
    timeout: float | None = None,
) -> tuple[Page, ...] | Problem:
    """Read pages through Grafana's administrator access."""
    if client_factory is None and timeout is not None:
        client_factory = grafana.ingress_client_factory(hostname, ca_path=tls.CA_PATH, timeout=timeout)
    admin = grafana.administrator(host, hostname, client_factory=client_factory)
    if isinstance(admin, Problem):
        return admin
    return read_pages(admin.client)


def firing_count(pages: Iterable[Page]) -> int:
    """Count the firing pages that are not silenced."""
    return sum(not page.suppressed for page in pages)


def read_menu_count(
    *, host: Host | None = None, site_path: PathLike = SITE_PATH,
    client_factory: Callable[..., grafana.Client] | None = None,
) -> int | None:
    """Read the menu's firing-page count, or signal that the box could not be checked."""
    try:
        io = RealHost() if host is None else host
        loaded_site = site.load_site(Path(site_path), host=io)
        if loaded_site.errors or loaded_site.config is None:
            return None
        result = attention_result(
            io, loaded_site.config.hostname, client_factory=client_factory, timeout=_MENU_REQUEST_TIMEOUT,
        )
        return None if isinstance(result, Problem) else firing_count(result)
    except Exception:  # noqa: BLE001  # the menu reports a failed read without exposing its details
        return None
