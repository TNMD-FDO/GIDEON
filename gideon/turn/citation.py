"""Resolve streamed source tags and render citations from recorded hit facts."""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import repeat
from types import MappingProxyType
from typing import Final, Literal

from gideon.turn.events import insert_at_offsets
from gideon.turn.notice import UNPINCITEABLE_LINE
from gideon.turn.scope import STATE_NAMES
from gideon.turn.tier import AuthorityTier

CITATION_FORMAT: Final = 3

SECTION_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "syllabus": "(syllabus — not the opinion of the Court)",
    "headmatter": "(headmatter — not the opinion of the Court)",
    "majority": "",
    "plurality": "(plurality opinion)",
    "per_curiam": "(per curiam)",
    "concurrence": "(concurring opinion)",
    "dissent": "(dissenting opinion)",
    "concurrence_dissent": "(opinion concurring in part and dissenting in part)",
    "footnote": "",
    "appendix": "(appendix)",
    "order": "(order)",
    "unknown": "(section not identified)",
})
_NAMED_SECTIONS: Final[Mapping[str, str]] = MappingProxyType({
    "concurrence": "concurring",
    "dissent": "dissenting",
    "concurrence_dissent": "concurring in part and dissenting in part",
})
STATUS_BADGES: Final[Mapping[str, str]] = MappingProxyType({
    "published": "",
    "unpublished": "[unpublished]",
    "unknown": "[publication status unknown]",
})
_TIER_BADGES: Final[Mapping[str, str]] = MappingProxyType({"persuasive": "[persuasive]"})
BADGE_KEYS: Final = frozenset(_TIER_BADGES) | frozenset(status for status, badge in STATUS_BADGES.items() if badge)
_RESERVED_TIERS: Final = frozenset({"authority", "matter"})
SIGNAL_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "overruled": "overruled",
    "abrogated": "abrogated",
    "superseded": "superseded",
    "reversed": "reversed",
    "vacated": "vacated",
    "disapproved": "disapproved",
})
QUALIFIER_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "in_part": "in part",
    "on_other_grounds": "on other grounds",
    "none": "",
})

# Compare reporter names without periods or spaces and render the stored cite whole.
_REPORTER_PREFERENCE: Final = (
    "us", "sct", "led2d", "led", "f4th", "f3d", "f2d", "f", "fsupp3d", "fsupp2d", "fsupp", "fapp'x",
)
_VENDOR_REPORTERS: Final = frozenset({"wl", "lexis", "bl"})
_MONTHS: Final = (
    "Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec.",
)
_GOVERNMENT_PARTIES: Final = frozenset({"united states", "state", "commonwealth", "people"})

# exempt: a rendered label's bound, in characters.
FOOTNOTE_LABEL_LIMIT: Final = 16
# exempt: a held candidate's bound, including its opening and closing characters.
TAG_LENGTH_LIMIT: Final = 32
# exempt: bounds the row's per-tag entries.
TAG_ENTRY_LIMIT: Final = 128

_TAG_OPENING: Final = "[SRC:"
_TAG_NUMBER: Final = re.compile(r"[1-9][0-9]*")

RiskState = Literal["negative", "caution"]
PinciteState = Literal["pinned", "ranged", "unpinciteable"]
PinciteCause = Literal["no_reporter", "no_anchor", "unbound", "uncovered"]
PinciteBasis = Literal["quotation", "passage"]


@dataclass(frozen=True, slots=True)
class RiskSignal:
    """The recorded signal and source facts for a full citation's parenthetical."""

    state: RiskState
    source: Literal["pattern", "list"]
    signal: str
    qualifier: str
    name: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    year: int | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class CanonicalSpan:
    """A chunk's text and code-point offsets in its canonical document."""

    chunk_id: str
    doc_id: str
    char_start: int = field(repr=False)
    char_end: int = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PageRow:
    """A printed page label and its half-open canonical offsets."""

    label: str = field(repr=False)
    char_start: int = field(repr=False)
    char_end: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class PageFacts:
    """The chunk's page rows in offset order and its document's pagination facts."""

    rows: tuple[PageRow, ...] = field(repr=False)
    scheme_count: int
    lowest_numeric_label: int | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class MentionPincite:
    """The page reading for one resolved tag in a sentence."""

    state: PinciteState
    cause: PinciteCause | None
    basis: PinciteBasis
    pages: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class CitationHit:
    """One final-set hit's ids, citation facts, and attribution."""

    number: int
    chunk_id: str
    doc_id: str
    case_name: str | None = field(repr=False)
    reporter_cites: tuple[str, ...] = field(repr=False)
    docket: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    decided_date: date | None = field(repr=False)
    section_type: str
    footnote_label: str | None = field(repr=False)
    authority_tier: AuthorityTier
    precedential: str
    section_author: str | None = field(default=None, repr=False)
    en_banc: bool | None = field(default=None, repr=False)
    risk: RiskSignal | None = None
    span: CanonicalSpan | None = field(default=None, repr=False)
    page_facts: PageFacts | None = field(default=None, repr=False)


def is_vendor_reporter(reporter_tokens: Sequence[str]) -> bool:
    """Recognize a vendor reporter from the tokens between volume and page."""

    return bool(reporter_tokens) and reporter_tokens[-1].rstrip(".").casefold() in _VENDOR_REPORTERS


def shown_cite(hit: CitationHit) -> str | None:
    """Select a stored reporter cite by preference, with ties in record order."""

    by_reporter: dict[str, str] = {}
    fallback = None
    for cite in hit.reporter_cites:
        tokens = cite.split()
        if not tokens:
            continue
        reporter_tokens = tokens[1:-1]
        if is_vendor_reporter(reporter_tokens):
            continue
        reporter = "".join(reporter_tokens).replace(".", "").replace("’", "'").casefold()
        by_reporter.setdefault(reporter, cite)
        if fallback is None:
            fallback = cite
    return next((by_reporter[reporter] for reporter in _REPORTER_PREFERENCE if reporter in by_reporter), fallback)


def short_name(name: str) -> str:
    """Pick the named party used in a short citation."""

    first, versus, second = name.partition(" v. ")
    party = " ".join(first.casefold().removeprefix("the ").split())
    government = party in STATE_NAMES or party.partition(" of ")[0] in _GOVERNMENT_PARTIES
    return second if versus and government else first


def render_risk(risk: RiskSignal) -> str:
    """Render a treatment parenthetical, omitting absent source facts."""

    if risk.state == "caution" and risk.source == "list":
        raise ValueError("a list risk signal cannot be caution")
    signal = SIGNAL_WORDS.get(risk.signal)
    qualifier = QUALIFIER_WORDS.get(risk.qualifier)
    if signal is None or qualifier is None:
        raise ValueError("unsupported risk signal or qualifier")

    name = short_name(risk.name) if risk.name else ""
    year = str(risk.year) if risk.year is not None else ""
    court = risk.court_form if risk.source == "pattern" else None
    court_year = " ".join(part for part in (court, year) if part)
    source = ", ".join(part for part in (name, court_year) if part)
    if risk.state == "caution":
        return f"(negative cite: {source} — check)" if source else "(negative cite — check)"
    label = " ".join(part for part in (signal, qualifier) if part)
    if source:
        connector = "by" if risk.source == "list" else "— see"
        label = f"{label} {connector} {source}"
    return f"({label})"


def _bounded_footnote_label(label: str | None) -> str | None:
    return label if label and len(label) <= FOOTNOTE_LABEL_LIMIT else None


def shown_section_attribution(hit: CitationHit) -> tuple[str | None, str | None]:
    """Return the footnote label and section author shown in the citation."""

    if hit.section_type == "footnote":
        return _bounded_footnote_label(hit.footnote_label), None
    return None, hit.section_author if hit.section_type in _NAMED_SECTIONS else None


def _section_label(hit: CitationHit) -> str:
    label = SECTION_LABELS.get(hit.section_type)
    if label is None:
        raise ValueError("unsupported citation section type")
    footnote, author = shown_section_attribution(hit)
    if hit.section_type == "footnote":
        return f"[fn {footnote}]" if footnote else "[fn]"
    if author:
        return f"({author}, J., {_NAMED_SECTIONS[hit.section_type]})"
    return label


def _badges(hit: CitationHit) -> dict[str, str]:
    status_badge = STATUS_BADGES.get(hit.precedential)
    if status_badge is None:
        raise ValueError("unsupported citation publication status")
    badges: dict[str, str] = {}
    if tier_badge := _TIER_BADGES.get(hit.authority_tier):
        badges[hit.authority_tier] = tier_badge
    if status_badge:
        badges[hit.precedential] = status_badge
    return badges


def _writes_unpinciteable_line(cite: str | None, short: bool, pincite: MentionPincite | None) -> bool:
    return not short and cite is not None and pincite is not None and pincite.state == "unpinciteable"


def render_citation(hit: CitationHit, *, short: bool = False, pincite: MentionPincite | None = None) -> str:
    """Render one hit, with the caller choosing short form for a document already cited.

    Supply a decision date only when exact. The Supreme Court's citation form is empty.
    """

    if hit.authority_tier in _RESERVED_TIERS:
        raise ValueError("reserved citation authority tier")
    badges = _badges(hit)

    name = hit.case_name
    if name and short:
        name = short_name(name)
    cite = shown_cite(hit)
    reference = cite
    if cite and pincite is not None and pincite.pages:
        pages = pincite.pages
        reference = f"{cite.rsplit(maxsplit=1)[0]} at {pages}" if short else f"{cite}, {pages}"
    if cite is None and hit.docket:
        reference = hit.docket if hit.docket.startswith(("No.", "Nos.")) else f"No. {hit.docket}"

    head = ", ".join(part for part in (name, reference) if part)
    parts = [head]
    if head and not short:
        decided = ""
        if day := hit.decided_date:
            decided = str(day.year) if cite else f"{_MONTHS[day.month - 1]} {day.day}, {day.year}"
        court_date = " ".join(part for part in (hit.court_form, decided) if part)
        if court_date:
            parts.append(f"({court_date})")
        if hit.en_banc:
            parts.append("(en banc)")
    if _writes_unpinciteable_line(cite, short, pincite):
        parts.append(UNPINCITEABLE_LINE)
    if hit.risk is not None:
        risk = render_risk(hit.risk)
        if not short:
            parts.append(risk)

    parts.extend((_section_label(hit), *badges.values(), f"[{hit.number}]"))
    return " ".join(part for part in parts if part)


TagFailureReason = Literal["outside_final_set", "malformed"]


@dataclass(frozen=True, slots=True)
class TagEntry:
    """One counted candidate's position, tag number, resolution, and rendered risk."""

    ordinal: int
    number: int | None
    chunk_id: str | None = None
    reason: TagFailureReason | None = None
    risk: RiskState | None = None


@dataclass(frozen=True, slots=True)
class PinciteHitCounts:
    """One displayed hit's identity and counts by state or cause."""

    number: int
    chunk_id: str
    counts: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class GateReport:
    """A content-free snapshot of tag resolution and citation counts."""

    citation_format: int
    tags: int
    resolved: int
    outside_final_set: int
    malformed: int
    full: int
    short: int
    sections: Mapping[str, int]
    badges: Mapping[str, int]
    footnotes_unnumbered: int
    docket_form: int
    entries: tuple[TagEntry, ...]
    entries_truncated: bool
    risk: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    pincites: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    pincite_basis: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    unpinciteable_lines: int = 0
    pincite_hits: tuple[PinciteHitCounts, ...] = ()


@dataclass(frozen=True, slots=True)
class TextPiece:
    """One run of the model's text outside counted tags."""

    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ResolvedTag:
    """One source tag with its resolved hit and adjacency."""

    text: str = field(repr=False)
    hit: CitationHit
    entry: TagEntry
    joins_previous: bool


@dataclass(frozen=True, slots=True)
class FailedTag:
    """One source tag with its counted failure."""

    text: str = field(repr=False)
    entry: TagEntry


type Piece = TextPiece | ResolvedTag | FailedTag


class TagReader:
    """Recognize and resolve source tags without changing the model's text."""

    def __init__(self, hits: Iterable[CitationHit]) -> None:
        self._hits = {hit.number: hit for hit in hits}
        # Refuse an unrenderable record before accepting any answer text.
        for hit in self._hits.values():
            render_citation(hit)
        self._held = ""
        self._after_tag = False
        self._ordinal = 0

    def feed(self, text: str) -> tuple[Piece, ...]:
        """Read complete pieces and retain a possible tag at the end of the delta."""

        pieces: list[Piece] = []
        plain: list[str] = []
        for char in text:
            if len(self._held) >= len(_TAG_OPENING):
                self._held += char
                if char == "]" or len(self._held) == TAG_LENGTH_LIMIT:
                    if plain:
                        pieces.append(TextPiece("".join(plain)))
                        plain.clear()
                    pieces.append(self._complete_candidate())
                continue

            if self._held:
                if _TAG_OPENING.startswith(self._held + char):
                    self._held += char
                    continue
                plain.append(self._held)
                self._after_tag = False
                self._held = ""
            if char == _TAG_OPENING[0]:
                self._held = char
            else:
                plain.append(char)
                if not char.isspace():
                    self._after_tag = False
        if plain:
            pieces.append(TextPiece("".join(plain)))
        return tuple(pieces)

    def finish(self) -> tuple[Piece, ...]:
        """Return any unfinished candidate as uncounted text."""

        held = self._held
        self._held = ""
        self._after_tag = False
        return (TextPiece(held),) if held else ()

    def _complete_candidate(self) -> ResolvedTag | FailedTag:
        candidate = self._held
        self._held = ""
        digits = candidate[len(_TAG_OPENING):-1]
        number = int(digits) if candidate.endswith("]") and _TAG_NUMBER.fullmatch(digits) else None
        hit = self._hits.get(number) if number is not None else None
        self._ordinal += 1
        joins_previous = self._after_tag
        self._after_tag = hit is not None
        if hit is not None:
            return ResolvedTag(candidate, hit, TagEntry(self._ordinal, number, hit.chunk_id), joins_previous)
        reason: TagFailureReason = "malformed" if number is None else "outside_final_set"
        return FailedTag(candidate, TagEntry(self._ordinal, number, reason=reason))


@dataclass(frozen=True, slots=True)
class CitationUse:
    """One rendered hit, its selected form, and the mention's pincite."""

    hit: CitationHit
    short: bool
    pincite: MentionPincite | None

    @property
    def risk_state(self) -> RiskState | None:
        """Return the risk state displayed by this mention."""

        return None if self.short or self.hit.risk is None else self.hit.risk.state


class TagTally:
    """Count the model's original tags, one bounded entry each, with the risk its mention displayed."""

    def __init__(self) -> None:
        self.tags = 0
        self.resolved = 0
        self.outside_final_set = 0
        self.malformed = 0
        self.entries: list[TagEntry] = []

    def add(self, pieces: Iterable[Piece], *, shown: Iterable[CitationUse] = ()) -> None:
        """Count a sentence's pieces, pairing its resolved tags in order with the uses it displayed."""

        uses = iter(shown)
        for piece in pieces:
            if isinstance(piece, TextPiece):
                continue
            self.tags += 1
            entry = piece.entry
            if isinstance(piece, ResolvedTag):
                self.resolved += 1
                if (use := next(uses, None)) is not None and (risk := use.risk_state) is not None:
                    entry = replace(entry, risk=risk)
            elif entry.reason == "outside_final_set":
                self.outside_final_set += 1
            else:
                self.malformed += 1
            if len(self.entries) < TAG_ENTRY_LIMIT:
                self.entries.append(entry)


@dataclass(frozen=True, slots=True)
class PlacedCitation:
    """A rendered citation and its insertion point in the sentence's clean text."""

    offset: int
    before: str = field(repr=False)
    text: str = field(repr=False)
    passage: int


@dataclass(frozen=True, slots=True)
class RenderedSentence:
    """A sentence's clean text, citations, and mapping from the typed offsets."""

    text: str = field(repr=False)
    citations: tuple[CitationUse, ...] = ()
    placed: tuple[PlacedCitation, ...] = ()
    offsets: tuple[int, ...] = field(default=(), repr=False)

    def inline(self) -> str:
        """Return the sentence with its citations inserted in display order."""

        return insert_at_offsets(self.text, ((item.offset, item.before + item.text) for item in self.placed))


class CitationRenderer:
    """Render citations in display order and track which documents have a full form."""

    def __init__(self) -> None:
        self._mentioned: set[str] = set()
        self._full = 0
        self._short = 0
        self._sections: Counter[str] = Counter()
        self._badge_counts: Counter[str] = Counter()
        self._risk_counts: Counter[str] = Counter()
        self._footnotes_unnumbered = 0
        self._docket_form = 0
        self._pincites: Counter[str] = Counter()
        self._pincite_basis: Counter[str] = Counter()
        self._unpinciteable_lines = 0
        self._pincite_hits: dict[int, tuple[str, Counter[str]]] = {}

    def render(
        self, pieces: Iterable[Piece], *, pincites: Sequence[MentionPincite] | None = None,
    ) -> RenderedSentence:
        """Place citations and map each typed offset onto the clean sentence."""

        if pincites is not None:
            pieces = tuple(pieces)
            if len(pincites) != sum(isinstance(piece, ResolvedTag) for piece in pieces):
                raise ValueError("sentence pincites must match the resolved tags")
        clean: list[str] = []
        citations: list[CitationUse] = []
        placed: list[PlacedCitation] = []
        offsets: list[int] = []
        offset = 0
        # A trailing run goes with the next citation or returns to the clean text.
        whitespace: list[str] = []
        after_citation = False
        for piece in pieces:
            if isinstance(piece, ResolvedTag):
                pending = "".join(whitespace)
                whitespace.clear()
                before = "; " if after_citation and piece.joins_previous else pending
                offsets.extend(repeat(offset, len(pending) + len(piece.text)))
                pincite = pincites[len(citations)] if pincites is not None else None
                use = CitationUse(piece.hit, piece.hit.doc_id in self._mentioned, pincite)
                rendered = render_citation(use.hit, short=use.short, pincite=use.pincite)
                placed.append(PlacedCitation(offset, before, rendered, piece.hit.number))
                citations.append(use)
                self._record(use)
                after_citation = True
            else:
                body = piece.text.rstrip()
                if body:
                    committed = "".join(whitespace) + body
                    clean.append(committed)
                    whitespace.clear()
                    end = offset + len(committed)
                    offsets.extend(range(offset, end))
                    offset = end
                    after_citation = False
                if len(body) < len(piece.text):
                    whitespace.append(piece.text[len(body):])
        tail = "".join(whitespace)
        clean.append(tail)
        offsets.extend(range(offset, offset + len(tail) + 1))
        return RenderedSentence("".join(clean), tuple(citations), tuple(placed), tuple(offsets))

    def keep(self, rendered: RenderedSentence) -> None:
        """Record a sentence's displayed citation uses with their original pincites."""

        for use in rendered.citations:
            self._record(use)

    def _record(self, use: CitationUse) -> None:
        hit = use.hit
        if use.short:
            self._short += 1
        else:
            self._full += 1
            self._mentioned.add(hit.doc_id)
        if (risk := use.risk_state) is not None:
            self._risk_counts[risk] += 1
        self._sections[hit.section_type] += 1
        self._badge_counts.update(_badges(hit).keys())
        if hit.section_type == "footnote" and _bounded_footnote_label(hit.footnote_label) is None:
            self._footnotes_unnumbered += 1
        pincite = use.pincite
        cite = shown_cite(hit)
        if hit.docket and cite is None:
            self._docket_form += 1
        if pincite is None:
            return
        word = pincite.cause if pincite.state == "unpinciteable" else pincite.state
        assert word is not None
        self._pincites[word] += 1
        self._pincite_basis[pincite.basis] += 1
        if _writes_unpinciteable_line(cite, use.short, pincite):
            self._unpinciteable_lines += 1
        if hit.number not in self._pincite_hits:
            self._pincite_hits[hit.number] = (hit.chunk_id, Counter())
        _, counts = self._pincite_hits[hit.number]
        counts[word] += 1

    def report(self, tags: TagTally) -> GateReport:
        """Freeze the original tag counts and the citations displayed so far."""

        return GateReport(
            citation_format=CITATION_FORMAT,
            tags=tags.tags,
            resolved=tags.resolved,
            outside_final_set=tags.outside_final_set,
            malformed=tags.malformed,
            full=self._full,
            short=self._short,
            sections=MappingProxyType(dict(self._sections)),
            badges=MappingProxyType(dict(self._badge_counts)),
            footnotes_unnumbered=self._footnotes_unnumbered,
            docket_form=self._docket_form,
            entries=tuple(tags.entries),
            entries_truncated=tags.tags > len(tags.entries),
            risk=MappingProxyType(dict(self._risk_counts)),
            pincites=MappingProxyType(dict(self._pincites)),
            pincite_basis=MappingProxyType(dict(self._pincite_basis)),
            unpinciteable_lines=self._unpinciteable_lines,
            pincite_hits=tuple(
                PinciteHitCounts(number, chunk_id, MappingProxyType(dict(counts)))
                for number, (chunk_id, counts) in sorted(self._pincite_hits.items())
            ),
        )
