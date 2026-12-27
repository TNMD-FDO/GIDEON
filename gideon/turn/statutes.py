"""Collect statute sections and their newest cited opinion year for Legal's notice."""

import re
from collections import Counter
from collections.abc import Iterator, Sequence

from gideon.extraction.contract import ExactObject
from gideon.extraction.grammar import extract
from gideon.turn import notice
from gideon.turn.citation import CitationHit

_STATUTE_KEY = re.compile(r"/us/usc/t([^/]+)/s([^/]+)")


def _sections(objects: Sequence[ExactObject]) -> Iterator[tuple[str, notice.StatuteSection]]:
    for obj in objects:
        if obj.type != "statute":
            continue
        match = _STATUTE_KEY.fullmatch(obj.key or "")
        if match is None:
            raise ValueError("invalid statute key")
        yield match[0].casefold(), notice.StatuteSection(match[1], match[2])


def statute_facts(
    question_objects: Sequence[ExactObject], shown_sentences: Sequence[str], cited_hits: Sequence[CitationHit],
) -> notice.StatuteFacts | None:
    """Read sections in question, sentence, then cited passage order."""

    collected: dict[str, notice.StatuteSection] = {}
    for key, section in _sections(question_objects):
        collected.setdefault(key, section)
    for sentence in shown_sentences:
        for key, section in _sections(extract(sentence)):
            collected.setdefault(key, section)

    passage_sections: dict[str, notice.StatuteSection] = {}
    counts: Counter[str] = Counter()
    years: list[int | None] = []
    seen: set[int] = set()
    for hit in sorted(cited_hits, key=lambda hit: hit.number):
        if hit.number in seen or hit.span is None:
            continue
        seen.add(hit.number)
        sections = tuple(_sections(extract(hit.span.text)))
        if sections and hit.authority_tier != "matter":
            # Only opinions supply a year, even for sections past the display cap.
            years.append(hit.decided_date.year if hit.decided_date is not None else None)
        for key, section in sections:
            passage_sections.setdefault(key, section)
            counts[key] += 1

    # Counter preserves encounter order for ties, here by passage number and text offset.
    for key, _ in counts.most_common():
        collected.setdefault(key, passage_sections[key])
    if not collected:
        return None

    year = None if None in years else max((year for year in years if year is not None), default=None)
    return notice.StatuteFacts(
        tuple(collected.values())[:notice.STATUTE_SECTION_CAP],
        others=len(collected) > notice.STATUTE_SECTION_CAP,
        year=year,
    )
