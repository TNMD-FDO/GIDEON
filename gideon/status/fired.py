"""Collect fired improvement rows for the status report's two scopes."""

from collections.abc import Sequence
from dataclasses import dataclass

from gideon.host.report import Problem
from gideon.improvement import sections


@dataclass(frozen=True, slots=True)
class Line:
    """One plain line and its display parts, with a section for each fired row."""

    plain: str
    name: str
    detail: str
    fix: str = ""
    failed: bool = False
    section: str | None = None


def lines(
    context: sections.Context,
    registered: Sequence[sections.Section],
    *,
    scope: sections.Scope,
    failure: str,
    row: str,
    empty: str,
) -> tuple[Line, ...]:
    """Walk sections in order and word failures and fired rows for one block."""

    printed: list[Line] = []
    for section in registered:
        if section.scope != scope:
            continue
        result = section.render(context)
        if isinstance(result, Problem):
            plain = failure.format(section=section.name, problem=result.problem, fix=result.fix)
            printed.append(Line(plain, section.name, result.problem, result.fix, failed=True))
            continue
        printed.extend(
            Line(
                row.format(section=section.name, name=item.name, detail=item.detail),
                item.name, item.detail, section=section.name,
            )
            for item in result.rows
            if item.state == "fired"
        )
    if printed:
        return tuple(printed)
    name, _, detail = empty.rpartition(": ")
    return (Line(empty, name, detail),)
