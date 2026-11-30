"""Resolve streamed source tags and render citations from recorded hit facts."""

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Final, Literal

from gideon.turn.scope import STATE_NAMES
from gideon.turn.tier import AuthorityTier

CITATION_FORMAT: Final = 2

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
    pincite: str | None = field(default=None, repr=False)
    risk: RiskSignal | None = None


def shown_cite(hit: CitationHit) -> str | None:
    """Select a stored reporter cite by preference, with ties in record order."""

    by_reporter: dict[str, str] = {}
    fallback = None
    for cite in hit.reporter_cites:
        tokens = cite.split()
        if not tokens:
            continue
        reporter_tokens = tokens[1:-1]
        if reporter_tokens and reporter_tokens[-1].rstrip(".").casefold() in _VENDOR_REPORTERS:
            continue
        reporter = "".join(reporter_tokens).replace(".", "").replace("’", "'").casefold()
        by_reporter.setdefault(reporter, cite)
        if fallback is None:
            fallback = cite
    return next((by_reporter[reporter] for reporter in _REPORTER_PREFERENCE if reporter in by_reporter), fallback)


def _short_name(name: str) -> str:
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

    name = _short_name(risk.name) if risk.name else ""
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


def _section_label(hit: CitationHit) -> str:
    label = SECTION_LABELS.get(hit.section_type)
    if label is None:
        raise ValueError("unsupported citation section type")
    if hit.section_type == "footnote":
        footnote = _bounded_footnote_label(hit.footnote_label)
        return f"[fn {footnote}]" if footnote else "[fn]"
    named_section = _NAMED_SECTIONS.get(hit.section_type)
    if hit.section_author and named_section:
        return f"({hit.section_author}, J., {named_section})"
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


def render_citation(hit: CitationHit, *, short: bool = False) -> str:
    """Render one hit, with the caller choosing short form for a document already cited.

    Supply a decision date only when exact. The Supreme Court's citation form is empty.
    """

    if hit.authority_tier in _RESERVED_TIERS:
        raise ValueError("reserved citation authority tier")
    badges = _badges(hit)

    name = hit.case_name
    if name and short:
        name = _short_name(name)
    cite = shown_cite(hit)
    reference = cite
    if cite and hit.pincite:
        reference = f"{cite.rsplit(maxsplit=1)[0]} at {hit.pincite}" if short else f"{cite}, {hit.pincite}"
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


class CitationStream:
    """Resolve source tags in the released text of one generator attempt."""

    def __init__(self, hits: Iterable[CitationHit]) -> None:
        self._hits = {hit.number: hit for hit in hits}
        # Every hit renders once here, so an unrenderable record fails before any text is held.
        for hit in self._hits.values():
            render_citation(hit)
        self._mentioned: set[str] = set()
        self._held = ""
        self._after_citation = False
        self._whitespace: list[str] = []
        self._tags = 0
        self._outside_final_set = 0
        self._malformed = 0
        self._full = 0
        self._short = 0
        self._sections: Counter[str] = Counter()
        self._badge_counts: Counter[str] = Counter()
        self._risk_counts: Counter[str] = Counter()
        self._footnotes_unnumbered = 0
        self._docket_form = 0
        self._entries: list[TagEntry] = []
        self._report = self._snapshot()

    @property
    def report(self) -> GateReport:
        """Return the counts as of the latest feed that counted a tag."""

        return self._report

    def feed(self, text: str) -> str:
        """Transform released text and hold any suffix whose form is still undecided."""

        released: list[str] = []
        for char in text:
            if len(self._held) >= len(_TAG_OPENING):
                self._held += char
                if char == "]" or len(self._held) == TAG_LENGTH_LIMIT:
                    self._complete_candidate(released)
                continue

            if self._held:
                if _TAG_OPENING.startswith(self._held + char):
                    self._held += char
                    continue
                self._release_plain(self._held, released)
                self._held = ""
            if char == _TAG_OPENING[0]:
                self._held = char
            elif self._after_citation and char.isspace():
                self._whitespace.append(char)
            else:
                self._release_plain(char, released)

        if self._tags != self._report.tags:
            self._report = self._snapshot()
        return "".join(released)

    def finish(self) -> str:
        """Release held whitespace and any unfinished tag as typed."""

        released = "".join(self._whitespace) + self._held
        self._whitespace.clear()
        self._held = ""
        self._after_citation = False
        return released

    def _release_plain(self, text: str, released: list[str]) -> None:
        if self._after_citation:
            released.extend(self._whitespace)
            self._whitespace.clear()
            self._after_citation = False
        released.append(text)

    def _complete_candidate(self, released: list[str]) -> None:
        candidate = self._held
        self._held = ""
        digits = candidate[len(_TAG_OPENING):-1]
        number = int(digits) if candidate.endswith("]") and _TAG_NUMBER.fullmatch(digits) else None
        hit = self._hits.get(number) if number is not None else None
        reason: TagFailureReason | None = None
        risk = None
        if hit is not None:
            risk = self._emit_citation(hit, released)
        else:
            if number is None:
                reason = "malformed"
                self._malformed += 1
            else:
                reason = "outside_final_set"
                self._outside_final_set += 1
            self._release_plain(candidate, released)
        self._tags += 1
        if len(self._entries) < TAG_ENTRY_LIMIT:
            self._entries.append(TagEntry(self._tags, number, hit.chunk_id if hit is not None else None, reason, risk))

    def _emit_citation(self, hit: CitationHit, released: list[str]) -> RiskState | None:
        short = hit.doc_id in self._mentioned
        rendered = render_citation(hit, short=short)
        if self._after_citation:
            released.append("; ")
        released.append(rendered)
        self._whitespace.clear()
        self._after_citation = True
        self._mentioned.add(hit.doc_id)

        risk = None
        if short:
            self._short += 1
        else:
            self._full += 1
            if hit.risk is not None:
                risk = hit.risk.state
                self._risk_counts[risk] += 1
        self._sections[hit.section_type] += 1
        self._badge_counts.update(_badges(hit).keys())
        if hit.section_type == "footnote" and _bounded_footnote_label(hit.footnote_label) is None:
            self._footnotes_unnumbered += 1
        if hit.docket and shown_cite(hit) is None:
            self._docket_form += 1
        return risk

    def _snapshot(self) -> GateReport:
        return GateReport(
            citation_format=CITATION_FORMAT,
            tags=self._tags,
            resolved=self._full + self._short,
            outside_final_set=self._outside_final_set,
            malformed=self._malformed,
            full=self._full,
            short=self._short,
            sections=MappingProxyType(dict(self._sections)),
            badges=MappingProxyType(dict(self._badge_counts)),
            footnotes_unnumbered=self._footnotes_unnumbered,
            docket_form=self._docket_form,
            entries=tuple(self._entries),
            entries_truncated=self._tags > len(self._entries),
            risk=MappingProxyType(dict(self._risk_counts)),
        )
