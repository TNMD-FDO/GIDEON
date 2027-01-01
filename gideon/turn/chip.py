"""Build source chips from the research turn's selected evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from gideon.turn.citation import (
    NAMED_SECTIONS,
    build_citation_parts,
    render_citation,
    source_party,
    writing_attribution,
    writing_form,
    writing_label,
)

if TYPE_CHECKING:
    from gideon.turn.citation import CitationHit, RiskState
    from gideon.turn.finalset import FinalHit
    from gideon.turn.matterfacts import MatterFacts
    from gideon.turn.panel import Panel
    from gideon.turn.passagevalue import MatterPassage, Passage

HOLDING_SECTIONS: Final = ("majority", "per_curiam")
_MATTER_WRITING: Final = "document"
MATTER_EXTENSIONS: Final = frozenset({
    ".txt", ".md", ".log",
    ".csv", ".tsv",
    ".xlsx",
    ".pdf",
    ".docx",
    ".pptx",
    ".html", ".htm",
    ".zip",
})


@dataclass(frozen=True, slots=True)
class Chip:
    """One source's name, citation, passage text, treatment, and metadata."""

    name: str = field(repr=False)
    citation: str = field(repr=False)
    document: str = field(repr=False)
    payload: Mapping[str, object] = field(repr=False)
    risk_state: RiskState | None
    risk_parenthetical: str | None = field(repr=False)
    badge_keys: tuple[str, ...] = field(repr=False)
    bare_citation: str = field(repr=False)
    writing_label: str | None = field(repr=False)
    treatment_panel: Panel | None = field(repr=False)


def _short_name(shown: str) -> str:
    stem, dot, extension = shown.rpartition(".")
    if stem.strip() and extension.isascii() and dot + extension.lower() in MATTER_EXTENSIONS:
        return stem
    return shown


def render_name(hit: CitationHit) -> str:
    """Render the source's short display name and passage marker."""

    if hit.authority_tier == "matter":
        parts = build_citation_parts(hit)
        return f"{_short_name(parts.lead)} {parts.marker}"
    party = source_party(hit.case_name, hit.family_names) if hit.case_name else ""
    if not party:
        return render_citation(hit)

    year = str(hit.decided_date.year) if hit.decided_date is not None else ""
    court_year = " ".join(part for part in (hit.court_form, year) if part)
    parenthetical = f" ({court_year})" if court_year else ""
    return f"{party}{parenthetical} [{hit.number}]"


def _writing(hit: CitationHit) -> str:
    """Group a matter document's sections or identify the writing within a case."""

    if hit.authority_tier == "matter":
        return _MATTER_WRITING
    section, author = writing_attribution(hit)
    if section in HOLDING_SECTIONS:
        return "majority"
    if section in NAMED_SECTIONS:
        key = f"{section}:author:{author}" if author is not None else f"{section}:document:{hit.doc_id}"
        form = writing_form(hit)
        return f"{key}:form:{form}" if form is not None else key
    return section


def build_chips(
    hits: Sequence[FinalHit], passages: Sequence[Passage | MatterPassage], citation_hits: Sequence[CitationHit],
    treatment_panels: Sequence[Panel | None], research_config: Mapping[str, object],
    *, matter_facts: Mapping[str, MatterFacts] | None = None,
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
        metadata = hit.to_wire() | {
            "section_type": passage.section_type, "case": citation_hit.case, "writing": _writing(citation_hit),
        }
        if hit.authority_tier == "matter":
            if matter_facts is None or hit.chunk_id not in matter_facts:
                raise ValueError("missing matter facts")
            facts = matter_facts[hit.chunk_id]
            metadata["file_type"] = facts.file_type
            metadata["source_facts"] = list(facts.source_facts)
            metadata["file_created"] = facts.file_created
            metadata["file_author"] = facts.file_author
        payload = MappingProxyType(metadata)
        risk = citation_hit.risk
        chips.append(Chip(
            name, citation, passage.text, payload,
            risk_state=risk.state if risk is not None else None,
            risk_parenthetical=parts.risk,
            badge_keys=parts.badge_keys,
            bare_citation=parts.bare,
            writing_label=writing_label(citation_hit),
            treatment_panel=treatment_panel,
        ))
    return tuple(chips)
