"""Build immutable citation edges from grammar objects and adapter findings."""

import hashlib
import re
import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from typing import Final, Protocol

from gideon.casecite.found import CITE_FORMS, EDGE_PATTERN_ID, CiteForm, FoundCitation
from gideon.extraction.contract import OBJECT_TYPES, ExactObject

CITE_TYPES: Final[tuple[str, ...]] = tuple(
    kind for kind in OBJECT_TYPES if kind not in {"docket", "caption", "case_cite"}
) + ("case_cite", "law_cite", "journal_cite", "unknown")

PICK_RULE_ID: Final = "citation/map@1"
PICK_COURTS: Final[tuple[str, ...]] = ("ca6", "scotus")
# E92 starting value: the shortest caption word that can tie two clusters to one case.
CAPTION_WORD_MIN: Final = 4
# E92 starting value: caption words that name a party's kind or office rather than a case.
CAPTION_STOP_WORDS: Final = frozenset((
    "united", "states", "america", "state", "people", "commonwealth", "petitioner", "petitioners",
    "respondent", "respondents", "appellant", "appellants", "appellee", "appellees", "company",
    "corporation", "city", "county", "department", "secretary", "attorney", "general", "warden",
    "matter", "other", "others", "national", "federal", "court", "district", "board", "commission",
))
_CAPTION_WORD: Final = re.compile(r"[a-z]+")
_DOCKET_NOISE: Final = re.compile(r"[^0-9a-z]")

type Resolver = Callable[[tuple[str, str, str]], int | None]


class SectionSpan(Protocol):
    """The section fields needed to place a citation."""

    @property
    def section_id(self) -> str: ...

    @property
    def section_type(self) -> str: ...

    @property
    def char_start(self) -> int: ...

    @property
    def char_end(self) -> int: ...


@dataclass(frozen=True, slots=True)
class NewCitation:
    """One citation row to insert with a document's completed pass."""

    citation_id: str
    doc_id: str
    ordinal: int
    char_start: int
    char_end: int
    section_id: str
    section_type: str
    cite_type: str
    cite_form: CiteForm
    raw_cite: str
    reporter_cite: str | None
    pincite: str | None
    key: str | None
    to_cluster: int | None
    pattern_id: str


@dataclass(frozen=True, slots=True)
class NewPick:
    """The single credited candidate for a shared case citation."""

    citation_id: str
    doc_id: str
    to_cluster: int


@dataclass(frozen=True, slots=True)
class CaseFacts:
    """A staged cluster's fields that can show two clusters hold one case."""

    court: str
    docket_id: int
    scdb_id: str | None
    docket_number: str | None
    caption_words: frozenset[str]


def caption_words(name: str) -> frozenset[str]:
    """The caption's distinctive words, lowercased, past the length floor and stop list."""

    return frozenset(
        word for word in _CAPTION_WORD.findall(name.lower())
        if len(word) >= CAPTION_WORD_MIN and word not in CAPTION_STOP_WORDS
    )


def docket_number(number: str) -> str | None:
    """A docket number with its punctuation and spacing dropped, none when nothing is left."""

    return _DOCKET_NOISE.sub("", number.lower()) or None


def one_case(candidates: Set[int], facts: Mapping[int, CaseFacts]) -> bool:
    """A shared key's clusters are one case's only when one court holds them all and a fact joins them.

    The joining facts, in order: one docket row, one Supreme Court Database id, one docket
    number, or a caption word every candidate shares. A page of separate decisions shares none.
    """

    if len(candidates) < 2 or any(cluster not in facts for cluster in candidates):
        return False
    rows = [facts[cluster] for cluster in candidates]
    if len({row.court for row in rows}) > 1:
        return False
    if len({row.docket_id for row in rows}) == 1:
        return True
    for values in ({row.scdb_id for row in rows}, {row.docket_number for row in rows}):
        if None not in values and len(values) == 1:
            return True
    return bool(frozenset.intersection(*(row.caption_words for row in rows)))


def one_case_keys(
    shared: Mapping[str, set[int]], facts: Mapping[int, CaseFacts],
) -> dict[str, set[int]]:
    """The shared keys a pick may rest on."""

    return {cite: holders for cite, holders in shared.items() if one_case(holders, facts)}


def picks(
    rows: Sequence[NewCitation],
    shared: Mapping[str, Set[int]],
    credited: Set[int] | None,
) -> tuple[NewPick, ...]:
    """Pick only when the citing opinion credits exactly one shared candidate."""

    if not credited:
        return ()
    result: list[NewPick] = []
    for row in rows:
        if row.cite_type != "case_cite" or row.to_cluster is not None or not row.reporter_cite:
            continue
        candidates = shared.get(row.reporter_cite)
        if candidates and len(candidates) > 1:
            matches = candidates & credited
            if len(matches) == 1:
                result.append(NewPick(row.citation_id, row.doc_id, next(iter(matches))))
    return tuple(result)


def with_picks(
    rows: Sequence[NewCitation], picked: Sequence[NewPick],
) -> tuple[NewCitation, ...]:
    """Fill picked targets for treatment while preserving the recorded edges."""

    targets = {pick.citation_id: pick.to_cluster for pick in picked}
    return tuple(
        replace(row, to_cluster=targets[row.citation_id]) if row.citation_id in targets else row
        for row in rows
    )


def _designator_gap(gap: str) -> bool:
    stripped = "".join(
        char for char in gap.casefold()
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    )
    return stripped in {"", "at"}


def edges(
    doc_id: str,
    pipeline: str,
    text: str,
    sections: Sequence[SectionSpan],
    found: Sequence[FoundCitation],
    objects: Sequence[ExactObject],
    resolve: Resolver,
) -> tuple[NewCitation, ...]:
    """Merge disjoint spans, place them in sections, and resolve case cites."""

    if not sections:
        raise ValueError("citation edges require document sections")

    selected: list[ExactObject | FoundCitation] = [
        obj for obj in objects
        if obj.type in CITE_TYPES and obj.type != "case_cite"
    ]
    for citation in sorted(found, key=lambda item: (item.start, -(item.end - item.start))):
        if any(citation.start < kept.end and kept.start < citation.end for kept in selected):
            continue
        selected.append(citation)
    selected.sort(key=lambda item: item.start)

    starts = tuple(section.char_start for section in sections)
    barrier: ExactObject | None = None
    rows: list[NewCitation] = []
    for ordinal, candidate in enumerate(selected):
        section_index = bisect_right(starts, candidate.start) - 1
        if section_index < 0 or candidate.start >= sections[section_index].char_end:
            raise ValueError("citation starts outside document sections")
        section = sections[section_index]

        if isinstance(candidate, ExactObject):
            cite_type: str = candidate.type
            cite_form: CiteForm = "full"
            key = candidate.key
            reporter_cite = pincite = None
            to_cluster = None
            pattern_id = candidate.pattern_id
            barrier = candidate
        else:
            if candidate.form not in CITE_FORMS:
                raise ValueError("unknown citation form")
            cite_type = f"{candidate.kind}_cite" if candidate.kind != "unknown" else "unknown"
            cite_form = candidate.form
            key = None
            reporter_cite = candidate.reporter_cite
            pincite = candidate.pincite
            pattern_id = EDGE_PATTERN_ID
            to_cluster = None
            if candidate.form == "id" and barrier is not None:
                cite_type = barrier.type
                reporter_cite = None
                next_candidate = selected[ordinal + 1] if ordinal + 1 < len(selected) else None
                designator = (
                    isinstance(next_candidate, ExactObject)
                    and _designator_gap(text[candidate.end:next_candidate.start])
                )
                if not pincite and not designator:
                    key = barrier.key
            else:
                barrier = None
                if (
                    cite_type == "case_cite"
                    and candidate.resource is not None
                    and candidate.volume is not None
                    and candidate.reporter is not None
                    and candidate.page is not None
                ):
                    to_cluster = resolve((
                        candidate.volume, candidate.reporter, candidate.page,
                    ))

        if pattern_id is None:
            raise ValueError("citation pattern is missing")
        citation_id = hashlib.sha256(
            f"{doc_id}\n{pipeline}\n{candidate.start}\n{candidate.end}".encode()
        ).hexdigest()
        rows.append(NewCitation(
            citation_id, doc_id, ordinal, candidate.start, candidate.end,
            section.section_id, section.section_type, cite_type, cite_form,
            text[candidate.start:candidate.end], reporter_cite, pincite,
            key, to_cluster, pattern_id,
        ))
    return tuple(rows)
