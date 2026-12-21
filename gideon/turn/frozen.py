"""Read eval-supplied evidence and build the values a research turn consumes."""

from dataclasses import dataclass, field
from datetime import date
from typing import Final

from gideon.guardrail.writer import bounded_id
from gideon.turn.citation import SECTION_LABELS, CanonicalSpan, PageFacts, PageRow
from gideon.turn.finalset import FinalHit
from gideon.turn.passagevalue import Passage
from gideon.turn.tier import PRECEDENTIAL_VALUES, AuthorityTier

# exempt: request shape bounds.
_LOCKFILE_LIMIT: Final = 32
_TEXT_LIMIT: Final = 16_384
_REPORTER_CITE_LIMIT: Final = 32
_PAGE_ROW_LIMIT: Final = 256
# The record stores offsets and token counts as signed PostgreSQL integers.
_RECORD_INT_MAX: Final = 2**31 - 1
# The record's minimum numeric page label is selected from one to six digits.
_PAGE_LABEL_MAX: Final = 999_999

_EVIDENCE_KEYS: Final = frozenset({"lockfiles", "passages"})
_PASSAGE_KEYS: Final = frozenset({
    "chunk_id", "doc_id", "section_id", "section_type", "footnote_label", "text", "char_start", "tokens",
    "case_name", "court_id", "year", "decided_date", "docket", "precedential", "reporter_cites", "pages",
})
_PAGE_KEYS: Final = frozenset({"rows", "scheme_count", "lowest_numeric_label"})
_PAGE_ROW_KEYS: Final = frozenset({"label", "char_start", "char_end"})


class FrozenEvidenceError(ValueError):
    """The supplied evidence has an invalid shape."""


@dataclass(frozen=True, slots=True)
class _OpinionFacts:
    case_name: str | None = field(repr=False)
    court_id: str
    year: int | None
    decided_date: date | None = field(repr=False)
    docket: str | None = field(repr=False)
    precedential: str
    reporter_cites: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class FrozenPassage:
    """A carried chunk with its canonical text, opinion facts, and page facts."""

    chunk_id: str
    doc_id: str
    section_id: str
    section_type: str
    footnote_label: str | None = field(repr=False)
    text: str = field(repr=False)
    char_start: int = field(repr=False)
    tokens: int
    opinion: _OpinionFacts
    pages: PageFacts

    def final_hit(self, number: int, authority_tier: AuthorityTier) -> FinalHit:
        """Number this chunk in its carried order using the resolved authority tier."""
        return FinalHit(
            number=number, chunk_id=self.chunk_id, pool_rank=number, rank=number,
            stage2_score=None, authority_tier=authority_tier, seat="frozen",
            object=None, doc_id=self.doc_id, tokens=self.tokens,
        )

    def store_passage(self, number: int) -> Passage:
        """Build the passage shape shared by retrieved and frozen turns."""
        return Passage(self.chunk_id, number, self.section_type, self.text, self.doc_id, self.section_id, self.tokens)

    def canonical_span(self) -> CanonicalSpan:
        """Build the quotation check's span over the same text the prompt sees."""
        return CanonicalSpan(self.chunk_id, self.doc_id, self.char_start, self.char_start + len(self.text), self.text)


@dataclass(frozen=True, slots=True)
class FrozenEvidence:
    """The corpus labels and ordered passages carried by an eval request."""

    lockfiles: tuple[str, ...]
    passages: tuple[FrozenPassage, ...]


def _object(value: object, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise FrozenEvidenceError
    return value


def _array(value: object, *, limit: int | None = None) -> list[object]:
    if not isinstance(value, list) or (limit is not None and len(value) > limit):
        raise FrozenEvidenceError
    return value


def _id(value: object) -> str:
    identifier = bounded_id(value)
    if identifier is None:
        raise FrozenEvidenceError
    return identifier


def _text(value: object, *, limit: int | None = None) -> str:
    if not isinstance(value, str) or (limit is not None and len(value) > limit) or not value.strip():
        raise FrozenEvidenceError
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise FrozenEvidenceError from None
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _integer(value: object, *, low: int = 0, high: int = _RECORD_INT_MAX) -> int:
    if type(value) is not int or not low <= value <= high:
        raise FrozenEvidenceError
    return value


def _read_date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise FrozenEvidenceError
    try:
        decided = date.fromisoformat(value)
    except ValueError:
        raise FrozenEvidenceError from None
    if decided.isoformat() != value:
        raise FrozenEvidenceError
    return decided


def _read_opinion(fields: dict[str, object]) -> _OpinionFacts:
    year_value = fields["year"]
    year = None if year_value is None else _integer(year_value, low=date.min.year, high=date.max.year)
    decided = _read_date(fields["decided_date"])
    if decided is not None and year is not None and decided.year != year:
        raise FrozenEvidenceError
    precedential = fields["precedential"]
    if not isinstance(precedential, str) or precedential not in PRECEDENTIAL_VALUES:
        raise FrozenEvidenceError
    return _OpinionFacts(
        case_name=_optional_text(fields["case_name"]), court_id=_id(fields["court_id"]), year=year,
        decided_date=decided, docket=_optional_text(fields["docket"]), precedential=precedential,
        reporter_cites=tuple(_text(cite) for cite in _array(fields["reporter_cites"], limit=_REPORTER_CITE_LIMIT)),
    )


def _read_pages(value: object, start: int, end: int) -> PageFacts:
    fields = _object(value, _PAGE_KEYS)
    scheme_count = _integer(fields["scheme_count"])
    lowest_value = fields["lowest_numeric_label"]
    lowest = None if lowest_value is None else _integer(lowest_value, high=_PAGE_LABEL_MAX)
    rows = []
    for item in _array(fields["rows"], limit=_PAGE_ROW_LIMIT):
        row = _object(item, _PAGE_ROW_KEYS)
        row_start = _integer(row["char_start"])
        row_end = _integer(row["char_end"], low=row_start + 1)
        if row_start >= end or row_end <= start:
            raise FrozenEvidenceError
        rows.append(PageRow(_text(row["label"]), row_start, row_end))
    if scheme_count == 0 and (rows or lowest is not None):
        raise FrozenEvidenceError
    return PageFacts(tuple(sorted(rows, key=lambda row: row.char_start)), scheme_count, lowest)


def _read_passage(value: object) -> FrozenPassage:
    fields = _object(value, _PASSAGE_KEYS)
    section_type = fields["section_type"]
    if not isinstance(section_type, str) or section_type not in SECTION_LABELS:
        raise FrozenEvidenceError
    footnote_label = _optional_text(fields["footnote_label"])
    if footnote_label is not None and section_type != "footnote":
        raise FrozenEvidenceError
    text = _text(fields["text"], limit=_TEXT_LIMIT)
    start = _integer(fields["char_start"], high=_RECORD_INT_MAX - len(text))
    return FrozenPassage(
        chunk_id=_id(fields["chunk_id"]), doc_id=_id(fields["doc_id"]), section_id=_id(fields["section_id"]),
        section_type=section_type, footnote_label=footnote_label, text=text, char_start=start,
        tokens=_integer(fields["tokens"], low=1), opinion=_read_opinion(fields),
        pages=_read_pages(fields["pages"], start, start + len(text)),
    )


def read(value: object) -> FrozenEvidence:
    """Read a decoded evidence field, raising one content-free shape error."""
    fields = _object(value, _EVIDENCE_KEYS)
    lockfiles = tuple(_id(label) for label in _array(fields["lockfiles"], limit=_LOCKFILE_LIMIT))
    items = _array(fields["passages"])
    if not lockfiles or len(set(lockfiles)) != len(lockfiles) or not items:
        raise FrozenEvidenceError

    passages: list[FrozenPassage] = []
    chunks: set[str] = set()
    documents: dict[str, tuple[_OpinionFacts, int, int | None]] = {}
    for item in items:
        passage = _read_passage(item)
        document = (passage.opinion, passage.pages.scheme_count, passage.pages.lowest_numeric_label)
        if passage.chunk_id in chunks or documents.setdefault(passage.doc_id, document) != document:
            raise FrozenEvidenceError
        chunks.add(passage.chunk_id)
        passages.append(passage)
    return FrozenEvidence(lockfiles, tuple(passages))
