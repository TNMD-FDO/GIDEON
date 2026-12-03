"""Build the fixed treatment panel from one cited case's recorded facts."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from gideon.turn.citation import (
    QUALIFIER_WORDS,
    SECTION_LABELS,
    SIGNAL_WORDS,
    RiskState,
    short_name,
)
from gideon.turn.notice import render_case_law_date

_HEADING: Final = "Treatment signals"
_UNCITED_UNCHECKED: Final = (
    "GIDEON found no citing opinions for this case in its corpus as of {date}, so no citing language was read."
)
_UNCHECKED: Final = (
    "No negative citing language found among 1 citing opinion in GIDEON's corpus as of {date}.",
    "No negative citing language found among {count} citing opinions in GIDEON's corpus as of {date}.",
)
_UNCHECKED_HOLDING: Final = (
    "No negative citing language found in a majority or per curiam opinion "
    "among 1 citing opinion in GIDEON's corpus as of {date}.",
    "No negative citing language found in a majority or per curiam opinion "
    "among {count} citing opinions in GIDEON's corpus as of {date}.",
)
_UNCHECKED_LINEAGE: Final = (
    "Among 1 citing opinion in GIDEON's corpus as of {date}, GIDEON found reversed or vacated language "
    "it could not tie to this case's own appeal, so it sets no state.",
    "Among {count} citing opinions in GIDEON's corpus as of {date}, GIDEON found reversed or vacated language "
    "it could not tie to this case's own appeal, so it sets no state.",
)
_UNCITED_FLAGGED: Final = "GIDEON found no citing opinions for this case in its corpus as of {date}."
_FLAGGED: Final = (
    "1 opinion in GIDEON's corpus as of {date} cites this case.",
    "{count} opinions in GIDEON's corpus as of {date} cite this case.",
)
_LIST_ENTRY: Final = (
    "{signal}{attribution}, on the Congress.gov table of Supreme Court decisions overruled by later decisions."
)
_PATTERN_LINES: Final = {
    "negative": "{signal} — see the {section}{attributions}.",
    "caution": "Negative cite ({signal}) from a court that does not bind this case's court "
               "— check the {section}{attributions}.",
}
_HOLDING_SECTIONS: Final = {
    "majority": "majority opinions",
    "per_curiam": "per curiam opinions",
}
_NON_HOLDING_SECTIONS: Final = {
    "syllabus": "In the syllabus (the publisher's syllabus, not the court)",
    "headmatter": "In the headmatter (the publisher's syllabus, not the court)",
    "plurality": "In a plurality opinion (not the court's holding)",
    "concurrence": "In a concurrence (not the court's holding)",
    "dissent": "In a dissent (not the court's holding)",
    "concurrence_dissent": "In an opinion concurring in part and dissenting in part (not the court's holding)",
    "footnote": "In a footnote with no recorded parent section (may or may not be the court's opinion)",
    "appendix": "In an appendix (not the court's holding)",
    "order": "In an order (not the court's holding)",
    "unknown": "In an unidentified section (may or may not be the court's opinion)",
}
_NO_STATE_LEAD: Final = "Negative language that sets no state:"
_LINEAGE: Final = "Reversed or vacated language GIDEON could not tie to this case's own appeal"
_NOT_CHECKED: Final = (
    "Not checked: point-specific overruling, statutory abrogation, implicit overruling, "
    "anything decided after the snapshot."
)

_STATE_ORDER: Final = tuple(_PATTERN_LINES)
_SIGNAL_ORDER: Final = tuple(SIGNAL_WORDS)
_QUALIFIER_ORDER: Final = tuple(QUALIFIER_WORDS)
_SECTION_ORDER: Final = tuple(SECTION_LABELS)


@dataclass(frozen=True, slots=True)
class Panel:
    """The heading and ordered paragraphs shown with a source."""

    heading: str = field(repr=False)
    paragraphs: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class CitingOpinion:
    """A citing document with its court's citation form already resolved."""

    doc_id: str
    name: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    year: int | None


@dataclass(frozen=True, slots=True)
class PanelSignal:
    """A pattern or list signal for the panel."""

    source: Literal["pattern", "list"]
    state: RiskState
    signal: str
    qualifier: str
    section: str | None = None
    citation_id: str | None = None
    opinion: CitingOpinion | None = None
    overruling_name: str | None = field(default=None, repr=False)
    overruling_year: int | None = None


@dataclass(frozen=True, slots=True)
class NoStateFinding:
    """A citing opinion's pattern finding that sets no risk state."""

    reason: str
    signal: str
    qualifier: str
    section: str
    citation_id: str
    opinion: CitingOpinion


@dataclass(frozen=True, slots=True)
class PanelInputs:
    """Treatment facts for one cited case with courts ready for display."""

    state: RiskState | Literal["unchecked"]
    citing_count: int
    signals: tuple[PanelSignal, ...]
    findings: tuple[NoStateFinding, ...]


def _reach(inputs: PanelInputs, date: str) -> str:
    count = inputs.citing_count
    if type(count) is not int or count < 0:
        raise ValueError("invalid citing opinion count")
    if inputs.state in _PATTERN_LINES:
        if count == 0:
            return _UNCITED_FLAGGED.format(date=date)
        lines = _FLAGGED
    elif inputs.state == "unchecked":
        if count == 0:
            return _UNCITED_UNCHECKED.format(date=date)
        if any(finding.reason == "lineage_unverified" for finding in inputs.findings):
            lines = _UNCHECKED_LINEAGE
        elif inputs.findings:
            lines = _UNCHECKED_HOLDING
        else:
            lines = _UNCHECKED
    else:
        raise ValueError("unsupported treatment state")
    singular, plural = lines
    return (singular if count == 1 else plural).format(count=count, date=date)


def _signal_phrase(signal: str, qualifier: str) -> str:
    word, qualification = SIGNAL_WORDS.get(signal), QUALIFIER_WORDS.get(qualifier)
    if word is None or qualification is None:
        raise ValueError("unsupported treatment signal or qualifier")
    return f"{word} {qualification}" if qualification else word


def _capitalized(phrase: str) -> str:
    return phrase[:1].upper() + phrase[1:]


def _opinion_label(opinion: CitingOpinion) -> str:
    name = short_name(opinion.name) if opinion.name else ""
    year = str(opinion.year) if opinion.year is not None else ""
    court_year = " ".join(part for part in (opinion.court_form, year) if part)
    return f"{name} ({court_year})" if name and court_year else name or court_year


def _opinion_labels(mentions: Sequence[tuple[str, CitingOpinion]]) -> str:
    def order(mention: tuple[str, CitingOpinion]) -> tuple[bool, int, str]:
        citation_id, opinion = mention
        year = opinion.year
        return year is None, -(year or 0), citation_id

    seen: set[str] = set()
    labels = []
    for _, opinion in sorted(mentions, key=order):
        if opinion.doc_id not in seen:
            seen.add(opinion.doc_id)
            if label := _opinion_label(opinion):
                labels.append(label)
    return "; ".join(labels)


def _list_entry(signal: PanelSignal, phrase: str) -> str:
    name = short_name(signal.overruling_name) if signal.overruling_name else ""
    by_name = f" by {name}" if name else ""
    year = f" ({signal.overruling_year})" if signal.overruling_year is not None else ""
    return _LIST_ENTRY.format(signal=_capitalized(phrase), attribution=by_name + year)


def _signal_paragraphs(signals: Sequence[PanelSignal]) -> list[str]:
    paragraphs: list[str] = []
    patterns: dict[tuple[RiskState, str, str, str], list[tuple[str, CitingOpinion]]] = defaultdict(list)
    for signal in signals:
        if signal.source == "list" and signal.state == "negative":
            paragraphs.append(_list_entry(signal, _signal_phrase(signal.signal, signal.qualifier)))
        elif signal.source == "pattern" and signal.state in _PATTERN_LINES:
            section = signal.section
            if section is None or section not in _HOLDING_SECTIONS or signal.citation_id is None or signal.opinion is None:
                raise ValueError("invalid treatment pattern attribution")
            patterns[signal.state, signal.signal, signal.qualifier, section].append(
                (signal.citation_id, signal.opinion),
            )
        else:
            raise ValueError("unsupported treatment signal source or state")

    def order(group: tuple[RiskState, str, str, str]) -> tuple[int, int, int, int]:
        state, signal, qualifier, section = group
        return (_STATE_ORDER.index(state), _SIGNAL_ORDER.index(signal),
                _QUALIFIER_ORDER.index(qualifier), _SECTION_ORDER.index(section))

    # Check the words before ordering the groups by their vocabulary positions.
    phrases = {key: _signal_phrase(key[1], key[2]) for key in patterns}
    for state, signal_word, qualifier, section in sorted(patterns, key=order):
        key = state, signal_word, qualifier, section
        phrase = phrases[key]
        labels = _opinion_labels(patterns[key])
        paragraphs.append(_PATTERN_LINES[state].format(
            signal=_capitalized(phrase) if state == "negative" else phrase,
            section=_HOLDING_SECTIONS[section], attributions=f" in: {labels}" if labels else "",
        ))
    return paragraphs


def _finding_paragraphs(findings: Sequence[NoStateFinding]) -> list[str]:
    non_holding: dict[str, list[tuple[str, CitingOpinion]]] = defaultdict(list)
    lineage: list[tuple[str, CitingOpinion]] = []
    for finding in findings:
        _signal_phrase(finding.signal, finding.qualifier)
        mention = finding.citation_id, finding.opinion
        if finding.reason == "non_holding" and finding.section in _NON_HOLDING_SECTIONS:
            non_holding[finding.section].append(mention)
        elif finding.reason == "lineage_unverified" and finding.section in _HOLDING_SECTIONS:
            lineage.append(mention)
        else:
            raise ValueError("unsupported treatment finding reason or section")

    groups = [(_NON_HOLDING_SECTIONS[section], non_holding[section])
              for section in _SECTION_ORDER if section in non_holding]
    if lineage:
        groups.append((_LINEAGE, lineage))
    paragraphs = [_NO_STATE_LEAD] if groups else []
    for phrase, mentions in groups:
        labels = _opinion_labels(mentions)
        paragraphs.append(f"{phrase}: {labels}." if labels else f"{phrase}.")
    return paragraphs


def build_panel(inputs: PanelInputs, case_law_date: str) -> Panel:
    """Render the treatment panel as fixed text for the supplied snapshot date."""

    date = render_case_law_date(case_law_date)
    return Panel(_HEADING, (
        _reach(inputs, date), *_signal_paragraphs(inputs.signals), *_finding_paragraphs(inputs.findings), _NOT_CHECKED,
    ))
