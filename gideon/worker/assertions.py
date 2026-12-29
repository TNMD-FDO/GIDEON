"""Find an upload's asserted citations and write their spans and public coordinates."""

import re
from array import array
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from io import StringIO
from typing import Final

from gideon.casecite.found import CITE_FORMS, CiteForm, FoundCitation

from . import citations, documents

INSERT_SQL: Final = (
    "INSERT INTO document_citations (doc_id, pipeline, ordinal, char_start, char_end, "
    "cite_type, cite_form, reporter_cite, key, pattern_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
MARK_CITED_SQL: Final = "UPDATE documents SET citations_parsed_at = %s WHERE doc_id = %s"

_WHITESPACE: Final = re.compile(r"\s+")
type Finder = Callable[[str], tuple[FoundCitation, ...]]


@dataclass(frozen=True, slots=True)
class AssertedCitation:
    """One citation in the canonical text of a matter document."""

    doc_id: str
    pipeline: str
    ordinal: int
    char_start: int
    char_end: int
    cite_type: str
    cite_form: CiteForm
    reporter_cite: str | None = field(repr=False)
    key: str | None = field(repr=False)
    pattern_id: str


@dataclass(frozen=True, slots=True)
class FoldedText:
    """Each changed run records its folded space and the cumulative loss after it."""

    text: str = field(repr=False)
    offsets: array[int] = field(repr=False)
    removed: array[int] = field(repr=False)

    def _typed_offset(self, boundary: int) -> int:
        count = bisect_left(self.offsets, boundary)
        return boundary + (self.removed[count - 1] if count else 0)

    def typed_span(self, start: int, end: int) -> tuple[int, int]:
        if not 0 <= start < end <= len(self.text):
            raise documents.DocumentFailure("citations")
        return self._typed_offset(start), self._typed_offset(end)


def fold_whitespace(text: str) -> FoldedText:
    """Fold whitespace while keeping one map entry per changed run."""

    offsets = array("I")
    removed = array("I")
    copy = StringIO()
    cursor = loss = 0
    for run in _WHITESPACE.finditer(text):
        start, end = run.span()
        if end == start + 1 and text[start] == " ":
            continue
        copy.write(text[cursor:start])
        copy.write(" ")
        offsets.append(start - loss)
        loss += end - start - 1
        removed.append(loss)
        cursor = end
    copy.write(text[cursor:])
    return FoldedText(copy.getvalue(), offsets, removed)


def folded_finder(find: Finder) -> Finder:
    """Run the finder on folded text and return canonical spans."""

    def mapped(text: str) -> tuple[FoundCitation, ...]:
        folded = fold_whitespace(text)
        findings = []
        for citation in find(folded.text):
            start, end = folded.typed_span(citation.start, citation.end)
            if _WHITESPACE.sub(" ", text[start:end]) != folded.text[citation.start:citation.end]:
                raise documents.DocumentFailure("citations")
            findings.append(replace(citation, start=start, end=end))
        return tuple(findings)

    return mapped


def build(
    doc_id: str, pipeline: str, text: str, section_rows: tuple[documents.NewSection, ...],
    find: Finder,
) -> tuple[AssertedCitation, ...]:
    """Use the edge builder's resolver positions to recover full reporter coordinates."""

    coordinates: list[str] = []

    def record(key: tuple[str, str, str]) -> int:
        coordinates.append(" ".join(key))
        return len(coordinates) - 1

    rows = documents.citation_rows(doc_id, pipeline, text, section_rows, folded_finder(find), record)

    assertions = []
    for row in rows:
        if row.cite_type not in citations.CITE_TYPES or row.cite_form not in CITE_FORMS:
            raise documents.DocumentFailure("citations")
        assertions.append(AssertedCitation(
            doc_id, pipeline, row.ordinal, row.char_start, row.char_end, row.cite_type, row.cite_form,
            coordinates[row.to_cluster] if row.to_cluster is not None else None, row.key, row.pattern_id,
        ))
    return tuple(assertions)


def statements(
    doc_id: str, rows: tuple[AssertedCitation, ...], at: datetime,
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    """Mark the completed pass even when it found no citations."""

    inserts = tuple(
        (INSERT_SQL, (
            row.doc_id, row.pipeline, row.ordinal, row.char_start, row.char_end,
            row.cite_type, row.cite_form, row.reporter_cite, row.key, row.pattern_id,
        ))
        for row in rows
    )
    return (*inserts, (MARK_CITED_SQL, (at, doc_id)))
