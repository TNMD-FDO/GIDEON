"""Classify Legal answer sentences using tags and details from the user's messages."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from gideon.extraction.contract import ExactObject
from gideon.extraction.grammar import extract
from gideon.turn.citation import Piece, TextPiece
from gideon.turn.history import USER_ROLE, HistoryEntry

if TYPE_CHECKING:
    from gideon.turn.freeform import SentenceReading

# exempt: a version.
KIND_RULE: Final = 2

# exempt: the kind rule's closed vocabulary.
SentenceKind = Literal["source_claim", "user_fact", "analysis"]
DetailType = Literal["figure", "quotation", "citation", "case"]

type _Span = tuple[int, int]
type _Canonical = str | tuple[str, ...]

# exempt: digit grouping in figures, without stripping decimal or list punctuation.
_DIGIT_GROUP: Final = r"[,\u0020\u00a0\u2009\u202f]"
_GROUPED_INTEGER: Final = rf"\d{{1,3}}(?:{_DIGIT_GROUP}\d{{3}})+(?!\d)"
_UNGROUP_DIGITS: Final = re.compile(rf"(?<=\d){_DIGIT_GROUP}(?=\d{{3}}(?:\D|$))")

# exempt: written number forms in figures.
_ONES: Final = r"(?:one|two|three|four|five|six|seven|eight|nine)"
_TENS: Final = r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
_SMALL_NUMBER: Final = (
    rf"(?:{_TENS}(?:(?:\s+|-){_ONES})?|{_ONES}|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen)"
)
_NUMBER_GROUP: Final = rf"(?:{_ONES}\s+hundred(?:\s+(?:and\s+)?{_SMALL_NUMBER})?|{_SMALL_NUMBER})"
_LARGE_SCALE: Final = r"(?:trillion|billion|million|thousand)"
_NUMBER_WORDS: Final = (
    rf"(?:(?:{_NUMBER_GROUP}\s+{_LARGE_SCALE}\s+(?:and\s+)?){{0,4}}"
    rf"{_NUMBER_GROUP}(?:\s+{_LARGE_SCALE})?|zero)"
)

# exempt: date and time forms for the figure reader.
# May and March start with a capital letter, so a modal "may" or the verb "march" before a number
# is no date; every other month is read in any case.
_MONTH: Final = (
    r"(?:Jan(?:uary)?\.?|Feb(?:ruary)?\.?|(?-i:M)ar(?:ch)?\.?|Apr(?:il)?\.?|(?-i:M)ay|Jun(?:e)?\.?|"
    r"Jul(?:y)?\.?|Aug(?:ust)?\.?|Sep(?:t(?:ember)?)?\.?|Oct(?:ober)?\.?|Nov(?:ember)?\.?|Dec(?:ember)?\.?)"
)
_DAY: Final = (
    r"(?:\d{1,2}(?:st|nd|rd|th)?|(?:twenty|thirty)(?:\s+|-)"
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)|"
    r"first|second|third|fourth|fifth|sixth|"
    r"seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|"
    rf"seventeenth|eighteenth|nineteenth|twentieth|thirtieth|{_SMALL_NUMBER})"
)
_DATE: Final = (
    rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?|"
    rf"{_MONTH}\s+\d{{4}}|{_MONTH}\s+{_DAY}(?:,?\s+\d{{4}})?|"
    rf"{_DAY}\s+(?:of\s+)?{_MONTH}(?:,?\s+\d{{4}})?)"
)
_MERIDIEM: Final = r"(?:am|pm|a\.m\.?|p\.m\.?)"
_TIME: Final = rf"(?:\d{{1,2}}:\d{{2}}(?::\d{{2}})?(?:[ \t]*{_MERIDIEM})?|\d{{1,2}}[ \t]*{_MERIDIEM})"

# exempt: the figure reader's currency codes and unit forms.
_CURRENCY_CODE: Final = r"(?:usd|gbp|eur|cad)"
_UNIT: Final = {
    form: singular
    for singular, forms in (
        ("second", ("seconds",)), ("minute", ("minutes",)), ("hour", ("hours",)),
        ("day", ("days",)), ("week", ("weeks",)), ("month", ("months",)), ("year", ("years",)),
        ("business day", ("business days",)), ("calendar day", ("calendar days",)),
        ("cent", ("cents",)), ("dollar", ("dollars",)), ("euro", ("euros",)), ("pound", ("pounds",)),
        ("mile", ("miles",)), ("foot", ("feet",)), ("inch", ("inches",)), ("yard", ("yards",)),
        ("kilometer", ("kilometers",)), ("meter", ("meters",)), ("centimeter", ("centimeters",)),
        ("gram", ("grams",)), ("kilogram", ("kilograms",)), ("ounce", ("ounces",)),
        ("percent", ()),
    )
    for form in (singular, *forms)
}
_UNIT_FORM: Final = rf"(?:{'|'.join(_UNIT).replace(' ', r'\s+')}|{_CURRENCY_CODE})\b|%"

# exempt: figure syntax and the list marker and ASCII bracket exclusions.
_FIGURE: Final = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:{_DATE}|{_TIME})(?!\w)"
    rf"|[-+−]?(?:[$€£¥]\s*|{_CURRENCY_CODE}\s+)?"
    rf"(?:(?:{_GROUPED_INTEGER}|\d+)(?:\.\d+)?(?:st|nd|rd|th)?|\.\d+)"
    rf"(?:\s+(?:{_LARGE_SCALE}|hundred)\b)?"
    # A short letter suffix (50k, 10x, 5mg) stays with its numeral, never dropping the figure.
    rf"(?:[\s-]*(?P<unit>{_UNIT_FORM})|[a-z]{{0,3}}(?!\w))"
    rf"|{_NUMBER_WORDS}[\s-]+(?P<word_unit>{_UNIT_FORM})"
    rf")",
    re.IGNORECASE,
)
_NON_FIGURE: Final = re.compile(r"(?:\A|(?<=[\r\n]))[^\S\r\n]*[0-9]+\.(?=\s)|\[[0-9]+\]")

# exempt: quotation marks and the blank-line rule for ending a user-message paragraph.
_QUOTE_MARK: Final = re.compile(r'["“”]')
_LINE_END: Final = r"(?:\r\n|\r(?!\n)|\n)"
_PARAGRAPH_BREAK: Final = re.compile(rf"{_LINE_END}[^\S\r\n]*{_LINE_END}")

# exempt: caption forms and the tokens that join party names.
_NAME_WORD: Final = r"[A-ZÀ-ÖØ-Þ][\w'’&-]*(?:\.[A-ZÀ-ÖØ-Þ][\w'’&-]*)*"
_NAME_PARTY: Final = (
    rf"{_NAME_WORD}(?:[ \t]+(?:(?i:of|the|and|de|del|la|du|van|von|&)[ \t]+){{0,3}}{_NAME_WORD}){{0,11}}"
)
# A caption starts after the sentence's own introductory word, never on it, so the party it
# reads is the one the prose names.
_CAPTION_LEADS: Final = (
    "see|compare|cf|in|under|per|as|like|unlike|after|before|following|since|because|although|while|when|"
    "applying|citing|both|neither|whether|if|but|and|so|then|thus|here|there|also|even|only|the|a|an|this|that|"
    "however|moreover|similarly|likewise|accordingly|consider|compare|contrast|discuss|review|apply|cite|"
    "note|recall|distinguish|follow|examine|given|from|with|without|by|on|at|for|to|of|regarding|about|"
    "against|beyond|during|within|therefore|hence|yet"
)
_CAPTION: Final = re.compile(
    rf"(?<![\w.'’-])(?:(?i:in[ \t]+re|ex[ \t]+parte|matter[ \t]+of)[ \t]+{_NAME_PARTY}"
    rf"|(?!(?i:{_CAPTION_LEADS})\b){_NAME_PARTY}\.?[ \t]+(?i:vs?\.)[ \t]+{_NAME_PARTY})(?!\w)"
    # A caption never ends inside an abbreviation, and its right party never runs into the next caption's.
    rf"(?!\.\w)(?!(?:[ \t]+{_NAME_WORD})*\.?[ \t]+(?i:vs?\.))"
    rf"(?!(?<=[ \t](?i:in))[ \t]+(?i:re)\b)(?!(?<=[ \t](?i:ex))[ \t]+(?i:parte)\b)"
)


@dataclass(frozen=True, slots=True)
class Detail:
    """A detail's type, code-point span, and private canonical form."""

    type: DetailType
    start: int = field(repr=False)
    end: int = field(repr=False)
    canonical: _Canonical = field(repr=False)


@dataclass(frozen=True, slots=True)
class UserDetails:
    """The canonical details and folded texts of the user's messages."""

    forms: frozenset[tuple[DetailType, _Canonical]] = field(repr=False)
    messages: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Classification:
    """A sentence's kind, evidence spans, reason words, and outgoing quotation state."""

    kind: SentenceKind
    matched_spans: tuple[_Span, ...] = field(repr=False)
    unmatched_types: tuple[DetailType, ...]
    quote_open: bool
    quote_mark: str | None = field(repr=False)


def fold_detail(text: str) -> str:
    """Fold case, whitespace, and digit grouping for detail matching."""

    return _UNGROUP_DIGITS.sub("", " ".join(text.casefold().split()))


def _overlaps(span: _Span, other: _Span) -> bool:
    return span[0] < other[1] and other[0] < span[1]


def _quote_changes(text: str, quote_open: bool) -> Iterator[tuple[re.Match[str], bool]]:
    for mark in _QUOTE_MARK.finditer(text):
        after = mark[0] == "“" or (mark[0] == '"' and not quote_open)
        if quote_open != after:
            yield mark, after
            quote_open = after


def _quotation(start: int, end: int, text: str) -> Detail | None:
    part = text[start:end]
    stripped = part.strip()
    if not stripped:
        return None
    start += len(part) - len(part.lstrip())
    return Detail("quotation", start, start + len(stripped), fold_detail(stripped))


def _quotations(text: str, quote_open: bool) -> tuple[list[Detail], bool, str | None]:
    details: list[Detail] = []
    start = 0
    mark = None
    for match, after in _quote_changes(text, quote_open):
        mark = match[0]
        quote_open = after
        if quote_open:
            start = match.end()
        elif (detail := _quotation(start, match.start(), text)) is not None:
            details.append(detail)
    if quote_open and (detail := _quotation(start, len(text), text)) is not None:
        details.append(detail)
    return details, quote_open, mark


def citation_form(obj: ExactObject) -> tuple[str, ...]:
    """Return the exact object's canonical form for user-detail matching."""

    if obj.key is None:
        return obj.type, fold_detail(obj.text)
    return obj.type, obj.key.casefold(), *(part.casefold() for part in obj.subsections)


def _cases(text: str, case_names: Iterable[str]) -> Iterator[Detail]:
    recorded: set[_Span] = set()
    for name in case_names:
        if words := name.split():
            pattern = r"\s+".join(map(re.escape, words))
            recorded.update(
                match.span() for match in re.finditer(rf"(?<!\w){pattern}(?!\w)", text, re.IGNORECASE)
            )
    # Of overlapping readings the longest stands, so a recorded name inside a longer caption never
    # hides the caption's other words.
    spans: list[_Span] = []
    # A caption crossing a recorded name's boundary, rather than holding it whole, is no reading.
    captions = {
        match.span() for match in _CAPTION.finditer(text)
        if not any(_overlaps(match.span(), name) and not (match.start() <= name[0] and name[1] <= match.end())
                   and not (name[0] <= match.start() and match.end() <= name[1]) for name in recorded)
    }
    candidates = recorded | captions
    for span in sorted(candidates, key=lambda span: (span[0] - span[1], span[0])):
        if not any(_overlaps(span, kept) for kept in spans):
            spans.append(span)
    for start, end in spans:
        yield Detail("case", start, end, fold_detail(text[start:end]))


def _figures(text: str, claimed: Iterable[_Span]) -> Iterator[Detail]:
    excluded = (*claimed, *(match.span() for match in _NON_FIGURE.finditer(text)))
    for match in _FIGURE.finditer(text):
        if any(_overlaps(match.span(), span) for span in excluded):
            continue
        group = "unit" if match["unit"] is not None else "word_unit"
        form = match[0]
        if (unit := match[group]) is not None:
            singular = _UNIT.get(fold_detail(unit), unit)
            form = f"{text[match.start():match.start(group)].rstrip(' -\t')} {singular}"
        yield Detail("figure", *match.span(), fold_detail(form))


def _details(
    text: str, quote_open: bool, case_names: Iterable[str] = (),
    *, shielded_spans: Iterable[_Span] = (),
) -> tuple[list[Detail], bool, str | None]:
    shielded = tuple(shielded_spans)
    details, quote_open, mark = _quotations(text, quote_open)
    # A grammar object inside a shielded citation is that citation's number, never its own detail.
    details.extend(
        Detail("citation", obj.start, obj.end, citation_form(obj)) for obj in extract(text)
        if not any(start <= obj.start and obj.end <= end for start, end in shielded)
    )
    details.extend(_cases(text, case_names))
    claimed = (*shielded, *((detail.start, detail.end) for detail in details))
    details.extend(_figures(text, claimed))
    details.sort(key=lambda detail: (detail.start, detail.end))
    return details, quote_open, mark


def read_user_details(question: str, history: Iterable[HistoryEntry] = ()) -> UserDetails:
    """Read the question and prior user messages once for use throughout the turn."""

    messages = (question, *(entry.text for entry in history if entry.role == USER_ROLE))
    forms = frozenset(
        (detail.type, detail.canonical)
        for message in messages
        for paragraph in _PARAGRAPH_BREAK.split(message)
        for detail in _details(paragraph, False)[0]
    )
    return UserDetails(forms, tuple(map(fold_detail, messages)))


def _match(detail: Detail, text: str, user_details: UserDetails) -> _Span | None:
    if detail.type in ("quotation", "case"):
        assert isinstance(detail.canonical, str)
        found = any(detail.canonical in message for message in user_details.messages)
    else:
        found = (detail.type, detail.canonical) in user_details.forms
    return (detail.start, detail.end) if found else None


def classify_sentence(
    pieces: Iterable[Piece], quote_open: bool, user_details: UserDetails, case_names: Iterable[str],
    *, reading: SentenceReading | None = None,
) -> Classification:
    """Classify one closed sentence and carry its quotation state to the next."""

    pieces = tuple(pieces)
    text = "".join(piece.text for piece in pieces if isinstance(piece, TextPiece))
    quote_start = quote_open
    if any(not isinstance(piece, TextPiece) for piece in pieces):
        mark = None
        for match, after in _quote_changes(text, quote_open):
            mark = match[0]
            quote_open = after
        return Classification("source_claim", (), (), quote_open, mark if quote_open != quote_start else None)

    shielded_spans = frozenset(reading.shielded_spans if reading is not None else ())
    details, quote_open, mark = _details(text, quote_open, case_names, shielded_spans=shielded_spans)
    matched: list[_Span] = []
    unmatched: dict[DetailType, None] = {}
    for detail in details:
        if (span := _match(detail, text, user_details)) is not None:
            matched.append(span)
        else:
            unmatched[detail.type] = None
    if reading is not None:
        for finding in reading.findings:
            span = finding.start, finding.end
            if finding.user_held and span in shielded_spans:
                matched.append(span)
        matched.sort()
    return Classification(
        "user_fact" if matched else "analysis", tuple(matched), tuple(unmatched),
        quote_open, mark if quote_open != quote_start else None,
    )
