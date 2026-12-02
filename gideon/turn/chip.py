"""Build source chips from the research turn's selected evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from gideon.turn.citation import render_citation, source_party

if TYPE_CHECKING:
    from gideon.turn.citation import CitationHit
    from gideon.turn.finalset import FinalHit
    from gideon.turn.passages import Passage


@dataclass(frozen=True, slots=True)
class Chip:
    """The name, citation, passage text, and metadata for one source."""

    name: str = field(repr=False)
    citation: str = field(repr=False)
    document: str = field(repr=False)
    payload: Mapping[str, object]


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
    research_config: Mapping[str, object],
) -> tuple[Chip, ...]:
    """Render one chip per hit in final-set order, with distinct names."""

    if research_config["chip_document"] != "chunk":
        raise ValueError("unsupported chip_document")
    if len(hits) != len(passages) or len(hits) != len(citation_hits):
        raise ValueError("chip input lengths do not match")

    chips: list[Chip] = []
    seen_names: set[str] = set()
    for hit, passage, citation_hit in zip(hits, passages, citation_hits, strict=True):
        if hit.number != citation_hit.number:
            raise ValueError("chip input numbers do not match")
        if hit.chunk_id != passage.chunk_id or hit.chunk_id != citation_hit.chunk_id:
            raise ValueError("chip input chunk ids do not match")

        citation = render_citation(citation_hit)
        name = render_name(citation_hit)
        if name in seen_names:
            raise ValueError("duplicate chip name")
        seen_names.add(name)
        payload = MappingProxyType(hit.to_wire() | {"section_type": passage.section_type})
        chips.append(Chip(name, citation, passage.text, payload))
    return tuple(chips)
