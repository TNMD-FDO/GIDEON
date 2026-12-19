"""Compose the box status panels and closing line from the report's readings."""

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from gideon.host import report, style
from gideon.status import attention, fired, glance

_UNKNOWN_SYMBOL = "?"


def _state(exit_code: int) -> tuple[report.Tone, str]:
    if exit_code == 2:
        return report.Tone.ATTENTION, _UNKNOWN_SYMBOL
    tone = report.Tone.FAILING if exit_code == 1 else report.Tone.PASSING
    return tone, style.tone_symbol(tone)


def _mark(failed: bool, needs_attention: bool) -> report.Tone | None:
    if failed:
        return report.Tone.FAILING
    return report.Tone.ATTENTION if needs_attention else None


def _fact_row(fact: glance.Fact) -> style.FactRow:
    return style.FactRow(_mark(fact.failed, bool(fact.fix)), fact.name, fact.detail, fact.fix)


def _problem_row(problem: report.Problem, *, marked: bool) -> style.FactRow:
    return style.FactRow(_mark(marked, False), "", attention.problem_text(problem), problem.fix)


def _proposal_row(reading: fired.Line | report.Problem, *, product: bool) -> style.FactRow:
    if isinstance(reading, report.Problem):
        return _problem_row(reading, marked=True)
    if reading.failed:
        return _fact_row(glance.failure(reading.name, reading.detail, reading.fix))
    name, detail = reading.name, reading.detail
    if product and reading.section is not None:
        name, detail = reading.section, f"{name} — {detail}"
    return style.FactRow(_mark(False, reading.section is not None), name, detail)


def _fact_panel(
    title: str, tone: report.Tone, rows: Iterable[style.FactRow], width: int, *,
    colour: bool, bound: style.CommandBound, right: str = "",
) -> str:
    body = style.draw_fact_rows(rows, style.panel_body_width(width), colour=colour, bound=bound)
    return style.draw_panel(title, right, body, width, tone, colour=colour)


def needs_attention(
    readings: tuple[attention.Page | report.Problem | None, ...], width: int, colour: bool,
    bound: style.CommandBound, *, firing: int, now: datetime, root: Path,
) -> str:
    """Draw the page alerts or the reason they could not be checked."""

    title = "Needs attention"
    if isinstance(problem := readings[0], report.Problem):
        tone, symbol = _state(2)
        return _fact_panel(
            f"{symbol} {title}", tone, (_problem_row(problem, marked=False),), width, colour=colour, bound=bound,
        )

    tone, symbol = _state(1 if firing else 0)
    body_width = style.panel_body_width(width)
    body: list[str] = []
    for page in readings:
        if isinstance(page, attention.Page):
            entry = style.PageEntry(
                report.Tone.NEUTRAL if page.suppressed else report.Tone.FAILING,
                page.title, attention.firing_text(page, now), page.summary, attention.runbook_path(page, root),
            )
            body.extend(style.draw_page_entry(entry, body_width, colour=colour, bound=bound))
        else:
            body.extend(style.draw_fact_rows((style.FactRow(None, "", "none"),), body_width, colour=colour, bound=bound))
    return style.draw_panel(f"{symbol} {title} ({firing})", "", body, width, tone, colour=colour)


def waiting_on_you(
    readings: tuple[fired.Line | report.Problem, ...], width: int, colour: bool, bound: style.CommandBound,
) -> str:
    """Draw the fired office rows and section read failures."""

    count = sum(isinstance(line, fired.Line) and line.section is not None for line in readings)
    unread = any(isinstance(line, report.Problem) or line.failed for line in readings)
    tone = report.Tone.ATTENTION if count or unread else report.Tone.PASSING
    symbol = _UNKNOWN_SYMBOL if unread and not count else style.tone_symbol(tone)
    return _fact_panel(
        f"{symbol} Waiting on you ({count})", tone, (_proposal_row(line, product=False) for line in readings),
        width, colour=colour, bound=bound,
    )


def at_a_glance(
    facts: tuple[glance.Fact, ...], width: int, colour: bool, bound: style.CommandBound, *, hostname: str,
) -> str:
    """Draw the box's facts with its hostname and version in the edge."""

    return _fact_panel(
        "At a glance", report.Tone.NEUTRAL, map(_fact_row, facts), width, colour=colour, bound=bound,
        right=f"{report.one_line(hostname)} · {facts[0].detail}",
    )


def developer(
    readings: tuple[glance.Fact | fired.Line | report.Problem, ...],
    width: int, colour: bool, bound: style.CommandBound,
) -> str:
    """Draw the build box facts and the product rows."""

    rows = (
        _fact_row(reading) if isinstance(reading, glance.Fact) else _proposal_row(reading, product=True)
        for reading in readings
    )
    return _fact_panel("Developer", report.Tone.NEUTRAL, rows, width, colour=colour, bound=bound)


def closing_line(line: str, exit_code: int) -> None:
    """Write the status result with its symbol and exit code."""

    tone, symbol = _state(exit_code)
    style.draw_block((line,), lambda width, colour, _: style.draw_closing_line(
        line, exit_code, symbol, tone, width, colour=colour,
    ))
