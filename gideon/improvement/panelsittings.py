"""Read the panel disagreement figures for the judge-fallback trigger.

The newest recorded sitting stands for each release. Rehearsals and
second-reader sittings are excluded. Each standing sitting with a random part
contributes its random disagreement percentage to one decimal. Releases
without such a standing sitting supply no value. Three-part numeric versions
sort newest first, followed by other versions in descending text order.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Final

from gideon.evaluation import panel_record
from gideon.host.report import Problem
from gideon.improvement import triggers
from gideon.improvement.sections import Context, parse_lines

if TYPE_CHECKING:
    from gideon.improvement.measures import Figures

DEFINITION_ID: Final = "panel-disagreement@1"
PANEL_DISAGREEMENT_PCT: Final = triggers.MEASURES["panel"][0]
VERSION_PATTERN: Final = r"^([0-9]+)[.]([0-9]+)[.]([0-9]+)$"
PARSE_PROBLEM: Final = "metrics reader returned {count} unreadable panel sitting rows"


def _parse_row(line: str) -> panel_record.Sitting | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    parsed = panel_record.parse_sitting(row) if isinstance(row, dict) else None
    return parsed[1] if parsed is not None else None


def parse_rows(lines: tuple[str, ...]) -> tuple[panel_record.Sitting, ...] | Problem:
    """Parse the sitting documents and count unreadable lines without quoting them."""

    return parse_lines(lines, _parse_row, PARSE_PROBLEM)


def _version_order(version: str) -> tuple[tuple[int, ...], str]:
    match = re.fullmatch(VERSION_PATTERN, version)
    numbers = tuple(map(int, match.groups())) if match else ()
    return numbers, version


def figures(sittings: Iterable[panel_record.Sitting]) -> Figures:
    """Return the standing random disagreement percentages in release order."""

    standing = panel_record.standing_sittings(sittings)
    values: list[float] = []
    for version in sorted(standing, key=_version_order, reverse=True):
        sitting, _ = standing[version]
        share = panel_record.part_figures(sitting.grades)[panel_record.RANDOM].share
        if share is not None:
            values.append(round(100 * share, 1))
    return {PANEL_DISAGREEMENT_PCT: tuple(values)} if values else {}


def read(context: Context) -> Figures | Problem:
    """Read the panel record once and supply the standing figures."""

    lines = context.query(panel_record.SITTINGS_SQL)
    if isinstance(lines, Problem):
        return lines
    if not lines:
        return {}
    sittings = parse_rows(lines)
    return sittings if isinstance(sittings, Problem) else figures(sittings)
