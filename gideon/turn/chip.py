"""Build source chips from the research turn's selected evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from gideon.turn.citation import build_citation_parts, render_citation, source_party

if TYPE_CHECKING:
    from gideon.turn.citation import CitationHit, RiskState
    from gideon.turn.finalset import FinalHit
    from gideon.turn.panel import Panel
    from gideon.turn.passages import Passage


@dataclass(frozen=True, slots=True)
class Chip:
    """One source's name, citation, passage text, treatment, and metadata."""

    name: str = field(repr=False)
    citation: str = field(repr=False)
    document: str = field(repr=False)
    payload: Mapping[str, object]
    risk_state: RiskState | None
    risk_parenthetical: str | None = field(repr=False)
    badge_keys: tuple[str, ...] = field(repr=False)
    bare_citation: str = field(repr=False)
    treatment_panel: Panel | None = field(repr=False)


def render_name(hit: CitationHit) -> str:
    """Render the party's surname form, court, year, and marker for a source chip."""

    party = source_party(hit.case_name) if hit.case_name else ""
    if not party:
        return render_citation(hit)

    year = str(hit.decided_date.year) if hit.decided_date is not None else ""
    court_year = " ".join(part for part in (hit.court_form, year) if part)
    parenthetical = f" ({court_year})" if court_year else ""
    return f"{party}{parenthetical} [{hit.number}]"


def build_chips(
    hits: Sequence[FinalHit], passages: Sequence[Passage], citation_hits: Sequence[CitationHit],
    treatment_panels: Sequence[Panel | None], research_config: Mapping[str, object],
) -> tuple[Chip, ...]:
    """Render one chip per hit in final-set order, with distinct names."""

    if research_config["chip_document"] != "chunk":
        raise ValueError("unsupported chip_document")
    if not len(hits) == len(passages) == len(citation_hits) == len(treatment_panels):
        raise ValueError("chip input lengths do not match")

    chips: list[Chip] = []
    seen_names: set[str] = set()
    for hit, passage, citation_hit, treatment_panel in zip(hits, passages, citation_hits, treatment_panels, strict=True):
        if hit.number != citation_hit.number:
            raise ValueError("chip input numbers do not match")
        if hit.chunk_id != passage.chunk_id or hit.chunk_id != citation_hit.chunk_id:
            raise ValueError("chip input chunk ids do not match")

        parts = build_citation_parts(citation_hit)
        citation = parts.whole
        name = render_name(citation_hit)
        if name in seen_names:
            raise ValueError("duplicate chip name")
        seen_names.add(name)
        payload = MappingProxyType(hit.to_wire() | {"section_type": passage.section_type})
        risk = citation_hit.risk
        chips.append(Chip(
            name, citation, passage.text, payload,
            risk_state=risk.state if risk is not None else None,
            risk_parenthetical=parts.risk,
            badge_keys=parts.badge_keys,
            bare_citation=parts.bare,
            treatment_panel=treatment_panel,
        ))
    return tuple(chips)
