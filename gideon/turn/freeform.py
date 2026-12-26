"""Read citations in the model's text against user details and tagged passages."""

import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final, Literal, Protocol

from gideon.extraction.contract import ExactObject, ObjectType
from gideon.extraction.grammar import extract
from gideon.turn.citation import (
    BARE_MARKER,
    CitationHit,
    Piece,
    ResolvedTag,
    TextPiece,
    short_name,
    shown_section_attribution,
)
from gideon.turn.details import (
    NAME_WORD,
    DetailEvidence,
    RecordFacts,
    build_detail_evidence,
)
from gideon.turn.history import CitationFinding, citation_end
from gideon.turn.kinds import UserDetails, citation_form, fold_detail
from gideon.turn.notice import UNPINCITEABLE_LINE
from gideon.turn.plan import case_name_occurrences
from gideon.turn.quotes import QuotationEntry

# exempt: a version; the acceptances it versions are E54's.
FREEFORM_RULE: Final = 3
# E54: bare types a tagged passage may support by number.
EASED_TYPES: Final[tuple[ObjectType, ...]] = ("bare_section", "bare_rule")
# exempt: bounds one in-frame read.
READ_CHAR_LIMIT: Final = 8192

# exempt: the checks' closed reason vocabularies.
FreeCitationReason = Literal[
    "reporter_cite", "short_form", "exact_object", "other_cite", "bare_marker", "rendered_line", "unread",
]
NestedCitationReason = Literal["nested_case"]

type _Span = tuple[int, int]
type _UserForm = str | tuple[str, str]
type _PassageObject = tuple[ObjectType, str]
type _Family = Literal["section", "rule"]
type _AuthorityNumber = tuple[_Family, str]

_BARE_FAMILIES: Final[dict[ObjectType, _Family]] = {"bare_section": "section", "bare_rule": "rule"}

_OPAQUE_TAG = "\0"
_RENDERED_LINE = re.compile(re.escape(UNPINCITEABLE_LINE))
_PIN_RANGE = r"\s*[-–—]\s*[0-9]+"
_AMBIGUOUS_SUFFIX = re.compile(
    rf"\s*(?:,\s*(?:at\s+)?|at\s+)\*{{0,2}}[0-9]+(?!\w)(?:{_PIN_RANGE}(?!\w))?", re.IGNORECASE,
)
_NAME_LEADS = r"see|compare|cf|under|in|but|and|contrast|consider|citing|following|apply|note|recall|the"
# An emphasis run is no star page: a star before a page number stays in the form.
_EMPHASIS = re.compile(r"[*_]+(?![*_]*[0-9])")
# A section identifier continues through a point or hyphen before more of its characters.
_IDENTIFIER_CONTINUES = r"(?:\w|[.\-–]\w)"
# Markdown emphasis may wrap the party name, as in *Smith* at 250.
_NAME_AND_PIN = re.compile(
    rf"(?<![\w.'’*-])[*_]{{0,3}}(?!(?i:{_NAME_LEADS})\b)(?P<name>{NAME_WORD}(?:\s+{NAME_WORD}){{0,3}})[*_]{{0,3}}"
    rf"(?:\s*,\s*|\s+)(?i:at)\s+\*{{0,2}}[0-9]+(?:{_PIN_RANGE})?(?!\w)"
)
_CALENDAR_NAME = re.compile(
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?|"
    r"Mon(?:day)?|Tue(?:s(?:day)?)?|Wed(?:nesday)?|Thu(?:rs?(?:day)?)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)",
    re.IGNORECASE,
)
_NON_PIN_SUFFIX = re.compile(
    r"\s*(?:%|[:.]\d|(?:a\.?m\.?|p\.?m\.?|percent|(?:business\s+|calendar\s+)?days?|"
    r"(?:seconds?|minutes?|hours?|weeks?|months?|years?|cents?|dollars?|euros?|pounds?|miles?|"
    r"feet|foot|inches|inch|yards?|(?:kilo|centi|milli)?meters?|(?:kilo|milli)?grams?|ounces?|"
    r"hundred|thousand|million|billion|trillion|usd|gbp|eur|cad|km|cm|mm|kg|mg|lb|lbs|oz|ft))\b)",
    re.IGNORECASE,
)
# Each joined number consumes its separator and digits once. A long list without
# a unit must not backtrack through all its possible prefixes.
# The last number may be hyphenated to its unit, as in 120 to 150-month sentences.
_JOINED_NON_PIN_SUFFIX = re.compile(
    r"(?:\s*(?:,(?:\s*(?:and\b|or\b|&))?|and\b|or\b|&|to\b|through\b|[-‐‑‒–—−])\s*[0-9]++)++[-‐‑‒–−]?"
    + _NON_PIN_SUFFIX.pattern,
    _NON_PIN_SUFFIX.flags,
)
# The grammar ends a number at these hyphens, so neither side of one is a whole number, as in 2000e‑5.
_RUNS_ON = re.compile(r"[‐‑‒−]\w")
_RUNS_IN = re.compile(r"(?<=[‐‑‒−])")
_BARE_MARK = re.compile(r"^(?:§{1,2}|sections?|secs?\.|(?:habeas\s+)?rule)\s*", re.IGNORECASE)


class FinderResult(CitationFinding, Protocol):
    """A finder span in its input and the citation values used by the rule."""

    @property
    def reporter_cite(self) -> str | None: ...


type Finder = Callable[[str], Sequence[FinderResult]]


@dataclass(frozen=True, slots=True)
class CitedCase:
    """A corrected reporter citation and its caption from a passage."""

    reporter_cite: str = field(repr=False)
    caption: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PassageEvidence:
    """A passage's keys, unkeyed object texts, folded text, and authority numbers."""

    objects: frozenset[_PassageObject] = field(repr=False)
    text: str = field(repr=False)
    numbers: frozenset[_AuthorityNumber] = field(default=frozenset(), repr=False)


@dataclass(frozen=True, slots=True)
class NestedCase:
    """A case cited by a passage, with its folded caption and optional party name."""

    caption: str = field(repr=False)
    lone_name: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class CitationEvidence:
    """Citation and detail evidence read from the user's messages and the passages."""

    user_forms: frozenset[_UserForm] = field(repr=False)
    user_details: UserDetails = field(repr=False)
    passages: Mapping[int, PassageEvidence] = field(repr=False)
    nested_cases: tuple[NestedCase, ...] = field(repr=False)
    detail_evidence: DetailEvidence = field(repr=False)


@dataclass(frozen=True, slots=True)
class Finding:
    """One finding's half-open offsets within its own sentence and its verdict."""

    reason: FreeCitationReason
    start: int
    end: int
    user_held: bool = False
    passes: bool = False
    ambiguous_suffix: bool = False
    cut: bool = False


@dataclass(frozen=True, slots=True)
class SentenceReading:
    """Citation findings, shielded spans, and nested-case readings within a sentence."""

    findings: tuple[Finding, ...] = ()
    shielded_spans: tuple[_Span, ...] = ()
    nested_captions: tuple[_Span, ...] = ()
    lone_names: int = 0
    cut_citation: bool = False


@dataclass(frozen=True, slots=True)
class _Candidate:
    reason: FreeCitationReason
    start: int
    end: int
    user_form: _UserForm | None = field(default=None, repr=False)
    ambiguous_suffix: bool = False
    exact: ExactObject | None = field(default=None, repr=False)
    number: _AuthorityNumber | None = field(default=None, repr=False)


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def _short_fold(text: str) -> str:
    return _fold(_EMPHASIS.sub("", text))


def _holds_whole(form: str, text: str) -> bool:
    # A citation is held only whole, so page 42 is not read inside page 420, nor a section inside a longer one.
    pattern = rf"(?<!\w)(?<!\w[.\-–]){re.escape(form)}(?!{_IDENTIFIER_CONTINUES})"
    return re.search(pattern, text) is not None


def _ordered_findings(text: str, findings: Sequence[FinderResult]) -> list[FinderResult]:
    return sorted(
        (found for found in findings if 0 <= found.start < found.end <= len(text)
         and _OPAQUE_TAG not in text[found.start:found.end]),
        key=lambda found: (found.start, found.end),
    )


def _source_case_end(text: str, found_end: int, end: int, limit: int) -> int:
    # Recheck a reported pin as well as an ambiguous suffix. The finder can
    # report a prose figure after the citation's comma as its first pin page.
    cursor = end
    if found_end < end:
        if _AMBIGUOUS_SUFFIX.match(text, found_end, limit):
            cursor = found_end
        elif _NON_PIN_SUFFIX.match(text, end, limit):
            return found_end
    while suffix := _AMBIGUOUS_SUFFIX.match(text, cursor, limit):
        unit_start = suffix.end()
        if text.startswith("-", unit_start, limit):
            unit_start += 1
        if _NON_PIN_SUFFIX.match(text, unit_start, limit):
            return cursor
        cursor = suffix.end()
    return max(end, cursor)


def _case_candidates(text: str, spans: Sequence[FinderResult], *, source: bool = False) -> Iterable[_Candidate]:
    # A tag ends a citation's page run as the bracket it was typed with does; offsets are unchanged.
    bounded = text.replace(_OPAQUE_TAG, "[")
    covered: list[_Span] = [(found.start, found.end) for found in spans]
    for index, found in enumerate(spans):
        if found.form == "full" and found.kind == "case":
            reason: FreeCitationReason = "reporter_cite"
        elif found.form in ("short", "id", "supra", "reference"):
            reason = "short_form"
        else:
            continue
        limit = max(found.end, spans[index + 1].start) if index + 1 < len(spans) else len(text)
        end = citation_end(bounded, found, limit=limit)
        if end <= found.start:
            continue
        form: _UserForm | None = None
        if reason == "reporter_cite" and found.reporter_cite:
            form = (_fold(found.reporter_cite), _fold(text[found.end:end]))
        elif found.form in ("short", "reference"):
            form = _short_fold(text[found.start:end])
        covered.append((found.start, end))
        ambiguous = bool(_AMBIGUOUS_SUFFIX.match(bounded, end, limit))
        if source:
            end = _source_case_end(bounded, found.end, end, limit)
        yield _Candidate(reason, found.start, end, form, ambiguous)

    for match in _NAME_AND_PIN.finditer(text):
        start, end = match.span()
        if (
            _CALENDAR_NAME.fullmatch(_EMPHASIS.sub("", match["name"].split()[-1]))
            or _NON_PIN_SUFFIX.match(text, end)
            or any(start < covered_end and covered_start < end for covered_start, covered_end in covered)
        ):
            continue
        ambiguous = bool(_AMBIGUOUS_SUFFIX.match(bounded, end))
        if source:
            end = _source_case_end(bounded, end, end, len(text))
        yield _Candidate("short_form", start, end, _short_fold(match[0]), ambiguous)


def _source_spans(spans: Sequence[FinderResult], cases: Iterable[_Candidate]) -> tuple[_Span, ...]:
    excluded = {(case.start, case.end) for case in cases}
    excluded.update((found.start, found.end) for found in spans if found.form == "full" and found.kind in ("law", "journal"))
    return tuple(sorted(excluded))


def citation_spans(text: str, findings: Sequence[FinderResult]) -> tuple[_Span, ...]:
    """Return source citation spans, including page runs and name-and-pin references."""

    spans = _ordered_findings(text, findings)
    return _source_spans(spans, _case_candidates(text, spans, source=True))


def _authority_candidates(
    text: str, spans: Sequence[FinderResult], case_spans: Sequence[_Span],
) -> Iterable[_Candidate]:
    extraction = extract(text)
    numbered = tuple((obj, _authority_number(text, extraction, index)) for index, obj in enumerate(extraction))
    # A number inside a case citation is its volume or page, never a bare section.
    objects = tuple(
        (obj, number) for obj, number in numbered
        if _OPAQUE_TAG not in obj.text and not any(start <= obj.start and obj.end <= end for start, end in case_spans)
    )
    superseded: set[ExactObject] = set()
    for found in spans:
        if found.form != "full" or found.kind not in ("law", "journal"):
            continue
        overlaps = [obj for obj, _ in objects if obj.start < found.end and found.start < obj.end]
        if any(obj.start <= found.start and found.end <= obj.end for obj in overlaps):
            continue
        # A wider finding keeps the code or journal name that a bare section or number leaves out.
        superseded.update(overlaps)
        yield _Candidate("other_cite", found.start, found.end, fold_detail(text[found.start:found.end]))
    for obj, number in objects:
        if obj not in superseded:
            yield _Candidate("exact_object", obj.start, obj.end, exact=obj, number=number)


def _passage_object(obj: ExactObject) -> _PassageObject:
    return obj.type, obj.key.casefold() if obj.key is not None else fold_detail(obj.text)


def _authority_number(text: str, objects: Sequence[ExactObject], index: int) -> _AuthorityNumber | None:
    """Read one section or rule number in the context of its full extraction."""

    obj = objects[index]
    family = _BARE_FAMILIES.get(obj.type)
    if family is not None:
        number = _BARE_MARK.sub("", obj.text.partition("(")[0])
    else:
        if obj.key is None:
            return None
        _, separator, segment = obj.key.rpartition("/")
        if not separator:
            return None
        if obj.type in ("statute", "appendix_statute"):
            family = "section"
            match = re.fullmatch(r"s([0-9]+[A-Za-z]{0,2}(?:[-–][0-9]+[A-Za-z]{0,2})?)", segment)
        elif obj.type == "regulation":
            family = "section"
            match = re.fullmatch(r"([0-9]+\.[0-9]+(?:[A-Za-z]{1,2}(?:[-–][0-9]+)?)?)", segment)
        elif obj.type in ("court_rule", "habeas_rule"):
            family = "rule"
            match = re.fullmatch(r"rule([0-9]+(?:\.[0-9]+)?)", segment)
        elif obj.type == "scotus_rule":
            family = "rule"
            match = re.fullmatch(r"rule([0-9]+)", segment)
        else:
            return None
        if match is None:
            return None
        number = match[1]

    number = number.casefold().replace("–", "-")
    number_only = obj.text.casefold().replace("–", "-") == number
    if number_only and obj.type in _BARE_FAMILIES:
        if not index or objects[index - 1].type != "bare_section":
            return None
        previous = objects[index - 1]
        if previous.end != obj.start - 1 or text[previous.end:obj.start] not in ("-", "–"):
            return None
    if (
        _NON_PIN_SUFFIX.match(text, obj.end) or _RUNS_ON.match(text, obj.end) or _RUNS_IN.match(text, obj.start)
        or (number_only and _JOINED_NON_PIN_SUFFIX.match(text, obj.end))
    ):
        return None
    return family, number


def _messages_hold_name(name: str, user_details: UserDetails) -> bool:
    folded = fold_detail(name)
    return any(folded in text and case_name_occurrences(text, folded) for text in user_details.messages)


def _nested_cases(
    hits: Sequence[tuple[CitationHit, Sequence[CitedCase]]], user_details: UserDetails,
) -> tuple[NestedCase, ...]:
    reporters = {_fold(reporter) for hit, _ in hits for reporter in hit.reporter_cites}
    names = {_fold(hit.case_name) for hit, _ in hits if hit.case_name}
    cases: dict[str, NestedCase] = {}
    for _, citations in hits:
        for cite in citations:
            caption = _fold(cite.caption)
            if not caption or caption in cases or caption in names or _fold(cite.reporter_cite) in reporters:
                continue
            lone_name = None
            if " v. " in caption:
                party = short_name(caption)
                if party and not _messages_hold_name(party, user_details) and not any(
                    case_name_occurrences(name, party) for name in names
                ):
                    lone_name = party
            cases[caption] = NestedCase(caption, lone_name)
    return tuple(cases.values())


def build_citation_evidence(
    messages: Iterable[tuple[str, Sequence[FinderResult]]], user_details: UserDetails,
    *, hits: Sequence[tuple[CitationHit, Sequence[CitedCase]]] = (),
    passage_findings: Mapping[int, Sequence[FinderResult]] | None = None,
    eased_types: tuple[ObjectType, ...] = EASED_TYPES,
) -> CitationEvidence:
    """Read citation evidence and the figures outside citations in each source."""

    forms: set[_UserForm] = set()
    message_sources = []
    for text, findings in messages:
        spans = _ordered_findings(text, findings)
        cases = tuple(_case_candidates(text, spans, source=True))
        forms.update(case.user_form for case in cases if case.user_form is not None and not case.ambiguous_suffix)
        excluded = (*_source_spans(spans, cases), *((obj.start, obj.end) for obj in extract(text)))
        message_sources.append((text, excluded))

    findings_by_hit = passage_findings or {}
    families = {_BARE_FAMILIES[bare_type] for bare_type in eased_types}
    passages = {}
    passage_sources = {}
    record_sources = {}
    for hit, _ in hits:
        footnote, author = shown_section_attribution(hit)
        record_sources[hit.number] = RecordFacts(
            decided_date=hit.decided_date, case_name=hit.case_name, court_form=hit.court_form,
            footnote_label=footnote, section_author=author, risk_year=None if hit.risk is None else hit.risk.year,
        )
        if hit.span is None:
            continue
        text = hit.span.text
        objects = extract(text)
        numbers = frozenset(
            number for index in range(len(objects))
            if (number := _authority_number(text, objects, index)) is not None and number[0] in families
        )
        passages[hit.number] = PassageEvidence(frozenset(map(_passage_object, objects)), fold_detail(text), numbers)
        excluded = (*citation_spans(text, findings_by_hit.get(hit.number, ())), *((obj.start, obj.end) for obj in objects))
        passage_sources[hit.number] = (text, excluded)

    detail_evidence = build_detail_evidence(passage_sources, message_sources, records=record_sources)
    user_details = replace(user_details, values=detail_evidence.user_values)
    return CitationEvidence(
        frozenset(forms), user_details, MappingProxyType(passages), _nested_cases(hits, user_details), detail_evidence,
    )


def _project_line(sentences: Sequence[Sequence[Piece]]) -> tuple[str, list[int], list[int]]:
    chunks: list[str] = []
    offsets: list[int] = []
    sentence_ends: list[int] = []
    offset = 0
    for pieces in sentences:
        for piece in pieces:
            end = offset + len(piece.text)
            if isinstance(piece, TextPiece):
                chunks.append(piece.text)
                offsets.extend(range(offset, end))
            else:
                chunks.append(_OPAQUE_TAG)
                offsets.append(offset)
            offset = end
        sentence_ends.append(offset)
    offsets.append(offset)
    return "".join(chunks), offsets, sentence_ends


def _unread(lengths: Sequence[int]) -> tuple[SentenceReading, ...]:
    return tuple(SentenceReading((Finding("unread", 0, length),)) for length in lengths)


def _user_holds(candidate: _Candidate, evidence: CitationEvidence) -> bool:
    if candidate.exact is not None:
        return ("citation", citation_form(candidate.exact)) in evidence.user_details.forms
    if candidate.reason == "other_cite" and isinstance(candidate.user_form, str):
        return any(_holds_whole(candidate.user_form, message) for message in evidence.user_details.messages)
    return not candidate.ambiguous_suffix and candidate.user_form in evidence.user_forms


def _passages_hold(candidate: _Candidate, passages: Sequence[PassageEvidence]) -> bool:
    if candidate.exact is not None:
        exact = _passage_object(candidate.exact)
        if any(exact in passage.objects for passage in passages):
            return True
        return (
            candidate.exact.type in _BARE_FAMILIES and candidate.number is not None
            and any(candidate.number in passage.numbers for passage in passages)
        )
    if candidate.reason == "other_cite" and isinstance(candidate.user_form, str):
        return any(_holds_whole(candidate.user_form, passage.text) for passage in passages)
    return False


def _inside_passed_quotation(span: _Span, quote: QuotationEntry, offset: int) -> bool:
    start, end = span[0] - offset, span[1] - offset
    # An alteration is the model's own text, so a bare marker there is held as in prose: the
    # renderer cuts it and would join the words around it into a string no check read.
    return (
        quote.verdict == "passed" and quote.start <= start and end <= quote.end
        and not any(start < right and left < end for left, right in quote.alteration_spans)
    )


def _place_findings(
    candidates: Iterable[_Candidate], offsets: list[int], sentence_ends: list[int],
    quotations: Sequence[Sequence[QuotationEntry]], evidence: CitationEvidence, passages: Sequence[Sequence[PassageEvidence]],
) -> tuple[SentenceReading, ...]:
    findings: list[list[Finding]] = [[] for _ in sentence_ends]
    shields: list[list[_Span]] = [[] for _ in sentence_ends]
    cut_held = [False for _ in sentence_ends]
    for candidate in sorted(candidates, key=lambda item: (item.start, item.end, item.reason)):
        start, end = offsets[candidate.start], offsets[candidate.end]
        user_held = _user_holds(candidate, evidence)
        fragments: list[tuple[int, int, int]] = []
        index = bisect_right(sentence_ends, start)
        while index < len(sentence_ends):
            floor = sentence_ends[index - 1] if index else 0
            if floor >= end:
                break
            local_start, local_end = max(start, floor) - floor, min(end, sentence_ends[index]) - floor
            if local_start < local_end:
                fragments.append((index, local_start, local_end))
            index += 1
        cut = len(fragments) > 1
        # A citation the sentence rule cuts is judged once, by every passage its fragments' sentences tag.
        tagged = [passage for index, _, _ in fragments for passage in passages[index]]
        supported = user_held or _passages_hold(candidate, tagged)
        for index, local_start, local_end in fragments:
            floor = sentence_ends[index - 1] if index else 0
            in_quote = any(
                _inside_passed_quotation((start, end), quote, floor)
                for quote in quotations[index]
            )
            findings[index].append(Finding(
                candidate.reason, local_start, local_end, user_held, supported or in_quote,
                candidate.ambiguous_suffix, cut,
            ))
            if cut:
                cut_held[index] = True
            # The kind rule cannot read a cut exact object, so its fragments are no figures.
            if candidate.reason in ("reporter_cite", "short_form", "other_cite") or (cut and candidate.exact is not None):
                shields[index].append((local_start, local_end))
    return tuple(
        SentenceReading(tuple(found), tuple(shielded), cut_citation=cut)
        for found, shielded, cut in zip(findings, shields, cut_held, strict=True)
    )


def _name_spans(
    text: str, folded: str, names: Iterable[str], placed_quotes: Sequence[tuple[int, QuotationEntry]],
) -> set[_Span]:
    return {
        span for name in names if name in folded
        for span in case_name_occurrences(text, name)
        if not any(_inside_passed_quotation(span, quote, offset) for offset, quote in placed_quotes)
    }


def _read_nested(
    sentences: Sequence[Sequence[Piece]], quotations: Sequence[Sequence[QuotationEntry]],
    evidence: CitationEvidence, readings: tuple[SentenceReading, ...],
) -> tuple[SentenceReading, ...]:
    if not evidence.nested_cases:
        return readings
    captions = tuple(
        case.caption for case in evidence.nested_cases if not _messages_hold_name(case.caption, evidence.user_details)
    )
    names = {case.lone_name for case in evidence.nested_cases if case.lone_name is not None}
    # The whole line is read at typed offsets, so a caption the sentence rule cuts is still found.
    text = "".join(
        piece.text if isinstance(piece, TextPiece) else _OPAQUE_TAG * len(piece.text)
        for pieces in sentences for piece in pieces
    )
    folded = _fold(text)
    floors: list[int] = []
    placed_quotes: list[tuple[int, QuotationEntry]] = []
    floor = 0
    for pieces, entries in zip(sentences, quotations, strict=True):
        floors.append(floor)
        placed_quotes.extend((floor, entry) for entry in entries)
        floor += sum(len(piece.text) for piece in pieces)
    ends = [*floors[1:], floor]
    found = _name_spans(text, folded, captions, placed_quotes)
    lone = [
        start for start, end in _name_spans(text, folded, names, placed_quotes)
        if not any(start < right and left < end for left, right in found)
    ]
    results = []
    for reading, low, high in zip(readings, floors, ends, strict=True):
        captions_here = tuple(sorted(
            (max(start, low) - low, min(end, high) - low) for start, end in found if start < high and low < end
        ))
        lone_names = sum(low <= start < high for start in lone)
        cut = reading.cut_citation or any(start < high and low < end and (start < low or high < end) for start, end in found)
        results.append(replace(reading, nested_captions=captions_here, lone_names=lone_names, cut_citation=cut))
    return tuple(results)


def read_line(
    sentences: Sequence[Sequence[Piece]], finder: Finder, evidence: CitationEvidence,
    *, quotations: Sequence[Sequence[QuotationEntry]], passage_numbers: Iterable[int] | None = None,
) -> tuple[SentenceReading, ...]:
    """Read a closed line once, using quotation verdicts at typed sentence offsets.

    Supplied passage numbers replace the sentences' own tags for citation support.
    """

    if len(sentences) != len(quotations):
        raise ValueError("expected one quotation reading per sentence")
    lengths = tuple(sum(len(piece.text) for piece in pieces) for pieces in sentences)
    if sum(lengths) > READ_CHAR_LIMIT:
        return _unread(lengths)
    text, offsets, sentence_ends = _project_line(sentences)
    try:
        found = finder(text)
    except Exception:  # noqa: BLE001 - a finder failure holds the line without diagnostics.
        return _read_nested(sentences, quotations, evidence, _unread(lengths))
    spans = _ordered_findings(text, found)
    candidates = [*_case_candidates(text, spans)]
    candidates.extend(_authority_candidates(text, spans, [(case.start, case.end) for case in candidates]))
    candidates.extend(_Candidate("bare_marker", *match.span()) for match in BARE_MARKER.finditer(text))
    candidates.extend(_Candidate("rendered_line", *match.span()) for match in _RENDERED_LINE.finditer(text))
    if passage_numbers is None:
        passages = tuple(tuple(
            passage for piece in pieces
            if isinstance(piece, ResolvedTag) and (passage := evidence.passages.get(piece.hit.number)) is not None
        ) for pieces in sentences)
    else:
        supplied = tuple(passage for number in passage_numbers if (passage := evidence.passages.get(number)) is not None)
        passages = (supplied,) * len(sentences)
    readings = _place_findings(candidates, offsets, sentence_ends, quotations, evidence, passages)
    return _read_nested(sentences, quotations, evidence, readings)
