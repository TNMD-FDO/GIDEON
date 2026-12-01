"""Build source chips from the research turn's selected evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING

from gideon.turn.citation import render_citation

if TYPE_CHECKING:
    from gideon.turn.citation import CitationHit
    from gideon.turn.finalset import FinalHit
    from gideon.turn.passages import Passage


@dataclass(frozen=True, slots=True)
class Chip:
    """The citation, passage text, and metadata for one source."""

    citation: str = field(repr=False)
    document: str = field(repr=False)
    payload: Mapping[str, object]


def build_chips(
    hits: Sequence[FinalHit], passages: Sequence[Passage], citation_hits: Sequence[CitationHit],
    research_config: Mapping[str, object],
) -> tuple[Chip, ...]:
    """Render one chip per hit in final-set order, with distinct citation labels."""

    if research_config["chip_document"] != "chunk":
        raise ValueError("unsupported chip_document")
    if len(hits) != len(passages) or len(hits) != len(citation_hits):
        raise ValueError("chip input lengths do not match")

    chips: list[Chip] = []
    seen_citations: set[str] = set()
    for hit, passage, citation_hit in zip(hits, passages, citation_hits, strict=True):
        if hit.number != citation_hit.number:
            raise ValueError("chip input numbers do not match")
        if hit.chunk_id != passage.chunk_id or hit.chunk_id != citation_hit.chunk_id:
            raise ValueError("chip input chunk ids do not match")

        citation = render_citation(replace(citation_hit, pincite=None))
        if citation in seen_citations:
            raise ValueError("duplicate chip citation")
        seen_citations.add(citation)
        payload = MappingProxyType(hit.to_wire() | {"section_type": passage.section_type})
        chips.append(Chip(citation, passage.text, payload))
    return tuple(chips)
