"""Read Grafana's page alerts and format the needs-attention block."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from gideon.host import grafana, stack
from gideon.host.report import Problem, one_line
from gideon.status.glance import age_text

PAGE_CLASS: Final[str] = "page"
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


def page_line(page: Page, now: datetime, root: Path) -> str:
    """Render a page with its summary, runbook, and firing age."""

    parts = [part for part in (page.title, page.summary) if part]
    detail = ": ".join(parts)
    if page.runbook:
        runbook = page.runbook
        if not runbook.startswith("/") and "://" not in runbook:
            runbook = str(root / runbook)
        detail += f" — {runbook}"
    age = "unknown" if page.started_at is None else age_text(now, page.started_at)
    marker = "silenced, " if page.suppressed else ""
    return one_line(f"{detail} ({marker}firing {age})")


def read_pages(connect: Callable[[], grafana.Client]) -> tuple[Page, ...] | Problem:
    """Read and select pages, converting Grafana and transport failures."""

    try:
        alerts = connect().get_alerts()
    except grafana.GrafanaError as exc:
        return Problem(exc.problem, grafana.failure_fix(exc, _grafana_fix()))
    except OSError:
        return Problem("Grafana request failed.", _grafana_fix())
    return pages(alerts)
