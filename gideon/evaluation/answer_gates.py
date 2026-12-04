"""The ``answer-gates@4`` definition for the three Research answer rows.

The measure reads final text, the question, the numbered passages, their
record facts, and five counts from the gate report. It excludes the fixed
notices, closing paragraphs, and guardrail refusals from the generator text
before scanning. The fixed un-pinciteable line is counted separately.

A marker is a bracketed number. A footnote badge's label contains no square
brackets, so a bracketed number after ``[fn `` is a marker. A marker's window
runs from the previous marker or paragraph start. Its own cite is the nearest
preceding non-vendor reporter cite or docket with only pages, parentheticals,
and badges between.
Full-form pages follow a comma and short-form pages follow ``at``. A shown
page list can contain separate pages and ranges, with abbreviated range ends
expanded to full page numbers.

Citation precision requires each marker to name a passage of the turn
(``marker-outside-evidence``) with its chunk and opinion in the record
(``no-record``). A full own cite must be one of the opinion's non-vendor
reporter cites. A short own cite matches its volume and reporter. If the
opinion has no non-vendor reporter cite, its docket is the reference when
present. A different reference is ``cite-not-of-record``. An absent own cite
is ``reference-missing`` when the record requires one. More reported
citations than markers found is ``citation-unseen``.

Fabrication reads typed shapes outside the windows' own cites. The versioned
shape rule looks for full and short reporter forms, vendor cites, Id., Ibid.,
supra, marked dockets, and section marks and abbreviations for codes,
regulations, guidelines, and rules; a reporter form whose series carries a
journal abbreviation is another law citation. The extraction grammar also scans the
answer, question, and passages. Overlapping shapes are one finding labelled
``both``, with single-detector findings labelled ``own`` or ``grammar``. A
typed shape is allowed when the question holds its form, it is inside a
verbatim double quotation from a turn passage, quotations nesting by balance
so a verified outer quotation covers what it encloses, or it is an exact object or
other law citation held by a passage cited in the same paragraph. For keyed
objects, sameness requires the same type and key, plus the same subsection
designators for the question. Unkeyed grammar finds compare type and folded
text. Finds from the shape rule alone compare folded text. Id., Ibid., and
supra are allowed only in verified quotations. A marker in such a quotation
is quoted text. Disallowed forms are ``free-case-cite``, ``free-short-form``,
or ``free-exact-object``, each with its detector. More markers found than
citations reported is ``marker-not-rendered``.

Pincite precision compares the shown pages to candidate page sets. One
candidate is the whole chunk. Others are nonempty combinations of the
paragraph's double quotations placed in the cited passage. The placement
fold covers whitespace runs, straight and curly quotation marks, and dash
forms. Each occurrence is a separate placement. The chunk's recorded start
translates placement offsets into canonical spans. Numeric reporter-page
rows of one scheme must cover every span without a gap. Partial coverage
yields no candidate pages. A passage hash mismatch leaves only the whole
chunk candidate. A shown page absent from the numeric rows intersecting the
chunk is immediately ``off-page``. A matching candidate explains the pages.
An unexplained page set is ``unlocated`` when the hash differs, a quotation
in the paragraph is unplaced in all turn passages, or the candidate bound
is exceeded. Otherwise it is ``off-page``. Pages below the own cite's first
page give ``before-first-page``. The displayed page-showing citations and
un-pinciteable lines must agree with the report (``page-count-differs``).

Citation precision counts cases with markers found or citations reported.
Fabrication counts cases with generator text. Pincite precision counts cases
with pages shown or reported, and any case whose page-showing citations or
un-pinciteable lines disagree with the report. Otherwise a case with every
page-showing citation unlocated is unread and leaves the count. Unlocated
citations are tallied without assigning a verdict. A counted case with a
null report receives ``no-report``. An unfinished ``[SRC:`` literal is
tallied by case and carries no failure. Readings retain booleans, counts,
and code words. Rows report counts, unexercised cases, failing case ids and
codes, and unread and unlocated ids where applicable. The rule-of-three
bound is descriptive. A row with zero counted cases passes with no bound.

The measure leaves citation names, courts, and years unread. Its law-cite
acceptance and pincite pairing use the whole paragraph, so a different page
quoted from the same passage in the same paragraph can explain a shown page.
That pairing includes every sentence-level pairing used to render the
answer. The shape rule is a starting list. A changed definition takes the
next ``@N``.
"""

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import islice, product
from typing import Final, Literal, Protocol

from gideon.evaluation import bound
from gideon.extraction.contract import ExactObject, keys_equal
from gideon.extraction.grammar import extract
from gideon.guardrail.families import REFUSALS
from gideon.turn.notice import (
    ANALYSIS_LABEL,
    FIXED_PARAGRAPH_PATTERN,
    REMOVAL_NOTICE,
    UNPINCITEABLE_LINE,
    VERIFYING_PLACEHOLDER,
)

DEFINITION_ID: Final[str] = "answer-gates@4"
# exempt: a version of the independent shape rule.
SHAPE_RULE: Final[str] = "citation-shapes@1"
# exempt: a guard on the candidates for one passage within a paragraph.
PINCITE_CANDIDATE_LIMIT: Final[int] = 1024

type CitationCode = Literal[
    "marker-outside-evidence", "no-record", "cite-not-of-record", "reference-missing", "citation-unseen", "no-report",
]
type FabricationCode = Literal["free-case-cite", "free-short-form", "free-exact-object", "marker-not-rendered", "no-report"]
type PinciteCode = Literal["off-page", "before-first-page", "page-count-differs", "no-report"]
type _GateCode = CitationCode | FabricationCode | PinciteCode
type _ShapeCode = Literal["free-case-cite", "free-short-form", "free-exact-object"]
type _Detector = Literal["own", "grammar", "both"]
type _Span = tuple[int, int]

_PARAGRAPH_BREAK = re.compile(r"\r?\n[^\S\r\n]*\r?\n")
_FIXED_PARAGRAPH = re.compile(FIXED_PARAGRAPH_PATTERN)
_INLINE_NOTICE = re.compile("|".join(map(re.escape, (
    REMOVAL_NOTICE, VERIFYING_PLACEHOLDER, ANALYSIS_LABEL, UNPINCITEABLE_LINE,
))))
_MARKER = re.compile(r"\[([0-9]+)\]")
# A footnote label contains no square brackets, so a bracketed number after `[fn ` is a marker.
_FOOTNOTE_LABEL = r"[^\[\]]+"
_DISPLAY_BADGE = r"\[(?:persuasive|unpublished|publication status unknown)\]"
# A rendered footnote badge stands before its citation's marker, only display badges between.
_FOOTNOTE_BADGE = re.compile(rf"\[fn(?: {_FOOTNOTE_LABEL})?\](?=(?:\s*{_DISPLAY_BADGE})*\s*\[[0-9]+\])")
_BADGE = re.compile(rf"\[(?:persuasive|unpublished|publication status unknown|fn(?: {_FOOTNOTE_LABEL})?)\]\Z")
_QUOTE_LEADS = "([{‐‑‒–—−-"
_QUOTE_TRAILS = ".,;:!?)]}"
_UNFINISHED_TAG = re.compile(r"\[SRC:(?![^\[\]]*\])[^\[\]\r\n]*")
_FOLD_MARKS = str.maketrans({
    "“": '"', "”": '"', "‘": "'", "’": "'",
    **dict.fromkeys("‐‑‒–—−", "-"),
})
_WORD = re.compile(r"\S+")
_NUMERIC_PAGE = re.compile(r"[0-9]+")
_PAGE_DASH = re.compile(r"\s*[-–—]\s*")

_PAGE = r"[0-9]+(?:\s*[-–—]\s*[0-9]+)?"
_PAGES = rf"{_PAGE}(?:\s*,\s*{_PAGE})*"
_REPORTER_TOKEN = r"(?:[A-Z][A-Za-z0-9.&'’]*|[0-9]+(?:d|st|nd|rd|th)|&)"
_REPORTER_CITE = re.compile(
    rf"(?<![\w.])(?P<series>[0-9]+\s+{_REPORTER_TOKEN}(?:\s+{_REPORTER_TOKEN})*)\s+"
    rf"(?:at\s+(?P<short_pages>{_PAGES})|(?P<first>[0-9]+)(?:\s*,\s*(?P<full_pages>{_PAGES}))?)\Z"
)
_VENDOR_REPORTERS = frozenset({"wl", "lexis", "bl", "westlaw", "bloomberg"})
_DOCKET_NUMBER = r"(?=[\w.:/–-]*[0-9])[\w:/–-]+(?:\.[\w:/–-]+)*"
_DOCKET = re.compile(rf"\bNos?\.\s*{_DOCKET_NUMBER}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*){_DOCKET_NUMBER})*\Z")
# A public-law number can have the same form as a docket number.
_PUBLIC_LAW = re.compile(r"\bPub\.\s*L\.\s*\Z", re.IGNORECASE)

# Require an abbreviation or vendor reporter within the series. A number
# followed by an ordinary capitalized word and another number is prose.
_VENDOR_FORM = "|".join(sorted(_VENDOR_REPORTERS))
_REPORTER_ABBR = rf"(?:[A-Z][A-Za-z0-9]*\.[A-Za-z0-9.&'’]*|(?i:{_VENDOR_FORM}))"
_TYPED_SERIES = rf"[0-9]+\s+(?:{_REPORTER_TOKEN}\s+){{0,4}}{_REPORTER_ABBR}(?:\s+{_REPORTER_TOKEN}){{0,4}}"
_TYPED_PAGE = r"\*{0,2}[0-9]+(?:\s*[-–—]\s*\*{0,2}[0-9]+)?"
_TYPED_PAGES = rf"{_TYPED_PAGE}(?:\s*,\s*{_TYPED_PAGE})*"
_SECTION = r"[0-9]+(?:\.[0-9]+)*[A-Za-z]{0,2}(?:[-–][0-9]+[A-Za-z]{0,2})?"
_DESIGNATORS = r"(?:\([A-Za-z0-9]{1,4}\))*"
_CODE_ABBR = r"(?:U\.?\s*S\.?\s*C\.?(?:\s*A\.)?|C\.?\s*F\.?\s*R\.?)"
_GUIDELINE_ABBR = r"U\.?\s*S\.?\s*S\.?\s*G\.?"
_GUIDELINE_SECTION = r"[0-9][A-Z][0-9]+\.[0-9]+"
_RULE_ABBR = r"(?:Fed\.\s*R\.\s*(?:Civ\.\s*P\.|Crim\.\s*P\.|App\.\s*P\.|Evid\.)|Sup\.\s*Ct\.\s*R\.)"
_LAW_SHAPE = (
    rf"(?i:(?:[0-9]+\s+{_CODE_ABBR}\s+(?:§{{1,2}}\s*)?{_SECTION}"
    rf"|{_GUIDELINE_ABBR}\s*(?:§{{1,2}}\s*)?{_GUIDELINE_SECTION}"
    rf"|{_RULE_ABBR}\s*{_SECTION}|§{{1,2}}\s*(?:{_GUIDELINE_SECTION}|{_SECTION})){_DESIGNATORS}"
    rf"|(?:Nos?\.|Dkt\.)\s*{_DOCKET_NUMBER})"
)
_OWN_SHAPES = re.compile(
    rf"(?<![\w.])(?:"
    rf"(?P<quote_only>(?i:(?:Id|Ibid)\.|supra))"
    rf"|(?P<law>{_LAW_SHAPE})"
    rf"|(?P<short>{_TYPED_SERIES}\s+at\s+{_TYPED_PAGES})"
    rf"|(?P<case>{_TYPED_SERIES}\s+\*{{0,2}}[0-9]+(?:\s*,\s*(?:at\s+)?{_TYPED_PAGES})?)"
    rf")(?!\w|[.-]\w)"
)
# A law review or journal abbreviation, read over single-spaced text. A J. standing
# as its own token, alone or as J. L., marks a journal unless a standalone N. comes
# before it, the spaced New Jersey reporter; N.J. and N.J.L. carry no J. token.
_JOURNAL_MARK = re.compile(
    r"(?<!\S)(?:L\. ?Rev\.|L\. ?J\.|L\. ?Q\.|Rev\.)(?!\S)"
    r"|(?<!(?<!\S)N\. )(?<!\S)J\.(?: ?L\.)?(?!\S)"
)
_FORM_CODES: Final[Mapping[str, _ShapeCode]] = {
    "quote_only": "free-short-form", "law": "free-exact-object", "short": "free-short-form", "case": "free-case-cite",
}
_CODE_PRIORITY: Final[tuple[_ShapeCode, ...]] = ("free-short-form", "free-case-cite", "free-exact-object")


class PassageInput(Protocol):
    """The numbered source and text supplied by a Research turn."""

    @property
    def number(self) -> int: ...

    @property
    def chunk_id(self) -> str: ...

    @property
    def doc_id(self) -> str: ...

    @property
    def text(self) -> str: ...


@dataclass(frozen=True, slots=True)
class OpinionFacts:
    """The references stored for one opinion."""

    reporter_cites: tuple[str, ...] = field(repr=False)
    docket: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class PageRow:
    """A reporter page's labelled span in one pagination scheme."""

    label: str = field(repr=False)
    char_start: int
    char_end: int
    scheme: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ChunkFacts:
    """A chunk's canonical coordinates, opinion references, and intersecting pages."""

    doc_id: str
    pipeline: str
    char_start: int
    char_end: int
    content_hash: str
    opinion: OpinionFacts | None
    pages: tuple[PageRow, ...]


@dataclass(frozen=True, slots=True)
class ReportCounts:
    """The gate report's displayed citation and page counts."""

    full: int
    short: int
    pinned: int
    ranged: int
    unpinciteable_lines: int


@dataclass(frozen=True, slots=True)
class RowReading[Code: _GateCode]:
    """One case's counted state, tallies, and failure codes for one row."""

    counted: bool = False
    tallies: tuple[tuple[str, int], ...] = ()
    codes: tuple[Code, ...] = ()

    def metrics(self) -> dict[str, object]:
        """Return this row's JSON-ready case metrics."""

        return {"counted": self.counted, "tallies": dict(self.tallies), "codes": list(self.codes)}


type _GateRow = RowReading[CitationCode] | RowReading[FabricationCode] | RowReading[PinciteCode]


@dataclass(frozen=True, slots=True)
class Reading:
    """The three answer rows and the unfinished tag count for one case."""

    citation_precision: RowReading[CitationCode] = RowReading()
    fabrication: RowReading[FabricationCode] = RowReading()
    pincite_precision: RowReading[PinciteCode] = RowReading()
    tag_literals: int = 0

    def _rows(self) -> dict[str, _GateRow]:
        return {
            "citation_precision": self.citation_precision,
            "fabrication": self.fabrication,
            "pincite_precision": self.pincite_precision,
        }

    @property
    def failed(self) -> bool:
        """Whether a counted row has a failure code."""

        return any(row.counted and row.codes for row in self._rows().values())

    def metrics(self) -> dict[str, object]:
        """Return the content-free mapping kept in the result's metrics."""

        return {**{name: row.metrics() for name, row in self._rows().items()}, "tag_literals": self.tag_literals}


@dataclass(frozen=True, slots=True)
class _Window:
    number: str
    start: int
    end: int
    paragraph: _Span


@dataclass(frozen=True, slots=True)
class _Reference:
    form: Literal["full", "short", "docket"]
    text: str = field(repr=False)
    span: _Span
    pages: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Pincite:
    kind: Literal["pinned", "ranged"]
    codes: tuple[PinciteCode, ...]
    unlocated: bool = False


@dataclass(frozen=True, slots=True)
class _Shape:
    span: _Span
    code: _ShapeCode
    detector: _Detector
    objects: tuple[ExactObject, ...] = field(default=(), repr=False)
    quote_only: bool = False


@dataclass(frozen=True, slots=True)
class _Forms:
    objects: tuple[ExactObject, ...] = field(repr=False)
    spellings: frozenset[str] = field(repr=False)


def _generator_text_and_lines(answer: str) -> tuple[str, int]:
    paragraphs = tuple(
        paragraph for paragraph in _PARAGRAPH_BREAK.split(answer)
        if paragraph.strip() not in REFUSALS and not _FIXED_PARAGRAPH.fullmatch(paragraph.strip())
    )
    return (
        "\n\n".join(_INLINE_NOTICE.sub(" ", paragraph) for paragraph in paragraphs).strip(),
        sum(paragraph.count(UNPINCITEABLE_LINE) for paragraph in paragraphs),
    )


def generator_text(answer: str) -> str:
    """Remove the service's fixed paragraphs and inline notices from an answer."""

    return _generator_text_and_lines(answer)[0]


def _fold(text: str) -> str:
    return " ".join(text.translate(_FOLD_MARKS).split())


def _contains(outer: _Span, inner: _Span) -> bool:
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _overlaps(left: _Span, right: _Span) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def _opens_straight(text: str, index: int) -> bool:
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return (before.isspace() or before in _QUOTE_LEADS) and not after.isspace() and after not in _QUOTE_TRAILS


def _quotations(text: str) -> dict[_Span, str]:
    """Read every double-quoted span; quotations nest by balance at every depth.

    A straight mark after a space or opening bracket and before a word opens a
    nested quotation; any other straight mark closes the innermost straight one.
    """

    spans: list[_Span] = []
    openings: list[tuple[str, int]] = []
    for index, char in enumerate(text):
        if char == "“":
            openings.append(("”", index + 1))
        elif char == "”":
            if openings and openings[-1][0] == "”":
                spans.append((openings.pop()[1], index))
        elif char == '"':
            if openings and openings[-1][0] == '"' and not _opens_straight(text, index):
                spans.append((openings.pop()[1], index))
            else:
                openings.append(('"', index + 1))
    return {span: folded for span in sorted(spans) if (folded := _fold(text[slice(*span)]))}


def _verified_quotes(quotations: Mapping[_Span, str], passages: Iterable[PassageInput]) -> tuple[_Span, ...]:
    sources = tuple(_fold(passage.text) for passage in passages)
    return tuple(span for span, quote in quotations.items() if any(quote in source for source in sources))


def _paragraphs(text: str) -> Iterator[_Span]:
    start = 0
    for separator in _PARAGRAPH_BREAK.finditer(text):
        yield start, separator.start()
        start = separator.end()
    yield start, len(text)


def _windows(text: str, quotes: tuple[_Span, ...]) -> Iterator[_Window]:
    footnotes = tuple(badge.span() for badge in _FOOTNOTE_BADGE.finditer(text))
    for paragraph in _paragraphs(text):
        start, end = paragraph
        for marker in _MARKER.finditer(text, start, end):
            if any(_contains(span, marker.span()) for span in (*quotes, *footnotes)):
                continue
            # Compare digit strings so an arbitrarily long marker still gives a reading.
            yield _Window(marker[1].lstrip("0") or "0", start, marker.start(), paragraph)
            start = marker.end()


def _reference_head(window: str) -> str:
    """Remove trailing badges and balanced parentheticals from the window."""

    text = window.rstrip()
    while text:
        if badge := _BADGE.search(text):
            text = text[:badge.start()].rstrip()
            continue
        if not text.endswith(")"):
            break
        depth = 0
        for index in range(len(text) - 1, -1, -1):
            if text[index] == ")":
                depth += 1
            elif text[index] == "(":
                depth -= 1
                if not depth:
                    text = text[:index].rstrip()
                    break
        else:
            break
    return text


def _vendor_reporter(series: str) -> bool:
    return series.rsplit(" ", 1)[-1].rstrip(".").casefold() in _VENDOR_REPORTERS


def _own_cite(window: str, docket: str) -> _Reference | None:
    head = _reference_head(window)
    if docket:
        spelling = r"\s+".join(map(re.escape, docket.split()))
        if (known := re.search(rf"(?<!\w){spelling}\Z", head)) and not _PUBLIC_LAW.search(head, 0, known.start()):
            return _Reference("docket", docket, known.span())
    if (marked := _DOCKET.search(head)) is not None and not _PUBLIC_LAW.search(head, 0, marked.start()):
        return _Reference("docket", " ".join(marked[0].split()), marked.span())
    cite = _REPORTER_CITE.search(head)
    if cite is None:
        return None
    series, first = " ".join(cite["series"].split()), cite["first"]
    if _vendor_reporter(series):
        return None
    if first is None:
        return _Reference("short", series, cite.span(), cite["short_pages"])
    reference = f"{series} {first}"
    if re.fullmatch(_LAW_SHAPE, reference):
        return None
    return _Reference("full", reference, cite.span(), cite["full_pages"])


def _shown_docket(opinion: OpinionFacts | None) -> str:
    docket = "" if opinion is None else " ".join((opinion.docket or "").split())
    return f"No. {docket}" if docket and not docket.startswith(("No.", "Nos.")) else docket


def _reporter_cites(opinion: OpinionFacts) -> tuple[str, ...]:
    return tuple(
        cite for raw in opinion.reporter_cites
        if (cite := " ".join(raw.split())) and not _vendor_reporter(cite.rsplit(" ", 1)[0])
    )


def _citation_code(
    passage: PassageInput | None, opinion: OpinionFacts | None, own: _Reference | None, docket: str,
) -> CitationCode | None:
    if passage is None:
        return "marker-outside-evidence"
    if opinion is None:
        return "no-record"

    reporters = _reporter_cites(opinion)
    if own is None:
        return "reference-missing" if reporters or docket else None
    if reporters:
        if own.form == "full" and own.text in reporters:
            return None
        if own.form == "short" and any(own.text == cite.rsplit(" ", 1)[0] for cite in reporters):
            return None
    elif own.form == "docket" and own.text == docket:
        return None
    return "cite-not-of-record"


def _own_shapes(text: str) -> Iterator[_Shape]:
    for match in _OWN_SHAPES.finditer(text):
        group = match.lastgroup
        assert group is not None
        code = _FORM_CODES[group]
        # A journal series is another law citation, which a cited passage may hold.
        if group in ("case", "short") and _JOURNAL_MARK.search(" ".join(match[0].split())):
            code = "free-exact-object"
        yield _Shape(match.span(), code, "own", quote_only=group == "quote_only")


def _shapes(text: str) -> list[_Shape]:
    grammar = (
        _Shape((obj.start, obj.end), "free-case-cite" if obj.type == "case_cite" else "free-exact-object", "grammar", (obj,))
        for obj in extract(text)
    )
    merged: list[_Shape] = []
    for shape in sorted((*_own_shapes(text), *grammar), key=lambda item: item.span):
        if not merged or not _overlaps(merged[-1].span, shape.span):
            merged.append(shape)
            continue
        previous = merged[-1]
        merged[-1] = _Shape(
            (previous.span[0], max(previous.span[1], shape.span[1])),
            min((previous.code, shape.code), key=_CODE_PRIORITY.index),
            previous.detector if previous.detector == shape.detector else "both",
            (*previous.objects, *shape.objects), previous.quote_only or shape.quote_only,
        )
    return merged


def _forms(text: str) -> _Forms:
    spellings = frozenset(_fold(text[slice(*shape.span)]) for shape in _own_shapes(text))
    return _Forms(extract(text), spellings)


def _same_object(left: ExactObject, right: ExactObject, *, question: bool) -> bool:
    if left.type != right.type:
        return False
    if left.key is None and right.key is None:
        return _fold(left.text) == _fold(right.text)
    return (
        left.key is not None and right.key is not None and keys_equal(left.key, right.key)
        and (not question or left.subsections == right.subsections)
    )


def _holds(shape: _Shape, spelling: str, forms: _Forms, *, question: bool) -> bool:
    if not shape.objects or (shape.code != "free-exact-object" and shape.detector != "grammar"):
        return spelling in forms.spellings
    return all(any(_same_object(obj, held, question=question) for held in forms.objects) for obj in shape.objects)


def _fabrications(
    text: str, question: str, passages: Mapping[str, PassageInput],
    quotes: tuple[_Span, ...], owned: list[_Span], cited: Mapping[_Span, set[str]],
) -> Counter[tuple[_ShapeCode, _Detector]]:
    question_forms = _forms(question)
    passage_forms = {number: _forms(passage.text) for number, passage in passages.items()}
    findings: Counter[tuple[_ShapeCode, _Detector]] = Counter()
    for shape in _shapes(text):
        if any(_overlaps(reference, shape.span) for reference in owned) or any(_contains(quote, shape.span) for quote in quotes):
            continue
        if not shape.quote_only:
            spelling = _fold(text[slice(*shape.span)])
            if _holds(shape, spelling, question_forms, question=True):
                continue
            if shape.code == "free-exact-object" and any(
                _holds(shape, spelling, passage_forms[number], question=False)
                for paragraph, numbers in cited.items() if _contains(paragraph, shape.span)
                for number in numbers
            ):
                continue
        findings[shape.code, shape.detector] += 1
    return findings


def _page_number(text: str) -> int | None:
    if not _NUMERIC_PAGE.fullmatch(text):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _shown_ranges(spelling: str) -> tuple[_Span, ...]:
    """Read the displayed set as half-open numeric ranges without expanding it."""

    ranges: list[_Span] = []
    for run in spelling.split(","):
        first, *suffix = _PAGE_DASH.split(run.strip(), maxsplit=1)
        last = suffix[0] if suffix else first
        if suffix and len(last) == 2 and len(first) > 2:
            last = first[:-2] + last
        start, end = _page_number(first), _page_number(last)
        if start is None or end is None or end < start:
            return ()
        ranges.append((start, end + 1))

    merged: list[_Span] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _first_page(own: _Reference, opinion: OpinionFacts | None) -> int | None:
    if own.form == "full":
        return _page_number(own.text.rpartition(" ")[2])
    if own.form == "short" and opinion is not None:
        for cite in _reporter_cites(opinion):
            series, _, page = cite.rpartition(" ")
            if series == own.text:
                return _page_number(page)
    return None


type _NumberedPage = tuple[int, PageRow]


def _page_schemes(chunk: ChunkFacts) -> dict[str, list[_NumberedPage]]:
    schemes: dict[str, list[_NumberedPage]] = {}
    for row in sorted(chunk.pages, key=lambda row: row.char_start):
        page = _page_number(row.label)
        if page is not None and _overlaps((row.char_start, row.char_end), (chunk.char_start, chunk.char_end)):
            schemes.setdefault(row.scheme, []).append((page, row))
    return schemes


def _covered_pages(rows: list[_NumberedPage], span: _Span) -> frozenset[int] | None:
    start, end = span
    covered = start
    pages: set[int] = set()
    for page, row in rows:
        if row.char_start >= end:
            break
        if row.char_end > start:
            if row.char_start > covered:
                return None
            pages.add(page)
            covered = max(covered, row.char_end)
    return frozenset(pages) if covered >= end else None


def _hash_matches(passage: PassageInput, chunk: ChunkFacts) -> bool:
    try:
        return sha256(passage.text.encode("utf-8")).hexdigest() == chunk.content_hash
    except UnicodeEncodeError:
        return False


def _fold_offsets(text: str) -> list[int]:
    """Map folded characters to source offsets, retaining one space between words."""

    offsets: list[int] = []
    for word in _WORD.finditer(text):
        if offsets:
            offsets.append(offsets[-1] + 1)
        offsets.extend(range(word.start(), word.end()))
    return offsets


def _placements(quote: str, source: str, offsets: list[int], chunk: ChunkFacts) -> Iterator[_Span]:
    start = 0
    while (found := source.find(quote, start)) >= 0:
        end = chunk.char_start + offsets[found + len(quote) - 1] + 1
        if end <= chunk.char_end:
            yield chunk.char_start + offsets[found], end
        start = found + 1


def _quote_choices(quotes: Iterable[str], passage: PassageInput, chunk: ChunkFacts) -> list[tuple[_Span, ...]] | None:
    source, offsets = _fold(passage.text), _fold_offsets(passage.text)
    groups: list[tuple[_Span, ...]] = []
    combinations = 1
    for quote in quotes:
        # Each quote can be omitted or used at one of its occurrences.
        slots = PINCITE_CANDIDATE_LIMIT // combinations
        placements = tuple(islice(_placements(quote, source, offsets, chunk), slots))
        if len(placements) == slots:
            return None
        if placements:
            groups.append(placements)
            combinations *= len(placements) + 1
    return groups


def _quote_pages_match(rows: list[_NumberedPage], groups: list[tuple[_Span, ...]], shown: frozenset[int]) -> bool:
    choices = [
        (frozenset(), *(pages for span in group if (pages := _covered_pages(rows, span)) and pages <= shown))
        for group in groups
    ]
    return any(frozenset().union(*candidate) == shown for candidate in product(*choices))


def _pincite_location(
    ranges: tuple[_Span, ...], size: int, passage: PassageInput, chunk: ChunkFacts,
    paragraph_quotes: Mapping[_Span, str], verified: tuple[_Span, ...],
) -> Literal["off-page", "unlocated"] | None:
    hash_matches = _hash_matches(passage, chunk)
    schemes = _page_schemes(chunk)
    shown = frozenset(
        page for rows in schemes.values() for page, _ in rows
        if any(start <= page < end for start, end in ranges)
    )
    if size == 0 or len(shown) != size:
        return "off-page"
    if any(_covered_pages(rows, (chunk.char_start, chunk.char_end)) == shown for rows in schemes.values()):
        return None
    if not hash_matches:
        return "unlocated"
    choices = _quote_choices(paragraph_quotes.values(), passage, chunk)
    if choices is not None and any(_quote_pages_match(rows, choices, shown) for rows in schemes.values()):
        return None
    return "unlocated" if choices is None or any(span not in verified for span in paragraph_quotes) else "off-page"


def _read_pincite(
    own: _Reference, passage: PassageInput | None, chunk: ChunkFacts | None,
    paragraph_quotes: Mapping[_Span, str], verified: tuple[_Span, ...],
) -> _Pincite:
    assert own.pages is not None
    ranges = _shown_ranges(own.pages)
    size = sum(end - start for start, end in ranges)
    location = (
        "off-page" if passage is None or chunk is None
        else _pincite_location(ranges, size, passage, chunk, paragraph_quotes, verified)
    )
    codes: list[PinciteCode] = []
    if location == "off-page":
        codes.append("off-page")
    first = _first_page(own, None if chunk is None else chunk.opinion)
    if ranges and first is not None and ranges[0][0] < first:
        codes.append("before-first-page")
    return _Pincite("pinned" if size == 1 else "ranged", tuple(codes), unlocated=location == "unlocated" and not codes)


def _pincite_row(mentions: list[_Pincite], lines: int, report: ReportCounts | None) -> RowReading[PinciteCode]:
    kinds = Counter(mention.kind for mention in mentions)
    unlocated = sum(mention.unlocated for mention in mentions)
    codes = dict.fromkeys(code for mention in mentions for code in mention.codes)
    shown = kinds["pinned"], kinds["ranged"], lines
    reported = (0, 0, 0) if report is None else (report.pinned, report.ranged, report.unpinciteable_lines)
    if report is not None and shown != reported:
        codes["page-count-differs"] = None
    exercised = bool(mentions) or bool(reported[0] or reported[1])
    # A count that disagrees with the report is read whatever the location, so it always counts.
    counted = (exercised and (not mentions or unlocated < len(mentions))) or "page-count-differs" in codes
    if counted and report is None:
        codes["no-report"] = None
    tallies = tuple(
        (name, value) for name, value in zip(
            ("pinned", "ranged", "unpinciteable_lines", "unlocated"), (*shown, unlocated), strict=True,
        ) if value
    )
    return RowReading(counted, tallies, tuple(codes))


def measure(
    answer: str, question: str, passages: Iterable[PassageInput], chunks: Mapping[str, ChunkFacts],
    *, report: ReportCounts | None = None,
) -> Reading:
    """Read an answer's citations and pages against its evidence and report."""

    text, unpinciteable_lines = _generator_text_and_lines(answer)
    by_number = {str(passage.number): passage for passage in passages}
    quotations = _quotations(text)
    quotes = _verified_quotes(quotations, by_number.values())
    scans, tag_literals = _UNFINISHED_TAG.subn(lambda match: " " * len(match[0]), text)
    markers = 0
    codes: dict[CitationCode, None] = {}
    owned: list[_Span] = []
    cited: dict[_Span, set[str]] = {}
    pincites: list[_Pincite] = []
    for window in _windows(scans, quotes):
        markers += 1
        passage = by_number.get(window.number)
        chunk = None if passage is None else chunks.get(passage.chunk_id)
        if chunk is not None and passage is not None and chunk.doc_id != passage.doc_id:
            chunk = None
        opinion = None if chunk is None else chunk.opinion
        docket = _shown_docket(opinion)
        own = _own_cite(scans[window.start:window.end], docket)
        if own is not None:
            owned.append((window.start + own.span[0], window.start + own.span[1]))
            if own.pages is not None:
                paragraph_quotes = {span: quote for span, quote in quotations.items() if _contains(window.paragraph, span)}
                pincites.append(_read_pincite(own, passage, chunk, paragraph_quotes, quotes))
        if passage is not None:
            cited.setdefault(window.paragraph, set()).add(window.number)
        if (code := _citation_code(passage, opinion, own, docket)) is not None:
            codes[code] = None

    findings = _fabrications(scans, question, by_number, quotes, owned, cited)
    shown = 0 if report is None else report.full + report.short
    citation_counted = markers > 0 or shown > 0
    fabrication_counted = bool(text)
    fabrication_codes: dict[FabricationCode, None] = dict.fromkeys(code for code, _ in findings)
    if report is None:
        if citation_counted:
            codes["no-report"] = None
        if fabrication_counted:
            fabrication_codes["no-report"] = None
    elif shown > markers:
        codes["citation-unseen"] = None
    elif markers > shown:
        fabrication_codes["marker-not-rendered"] = None

    return Reading(
        citation_precision=RowReading(citation_counted, (("markers", markers),), tuple(codes)),
        fabrication=RowReading(
            counted=fabrication_counted,
            tallies=tuple((f"{code}.{detector}", count) for (code, detector), count in findings.items()),
            codes=tuple(fabrication_codes),
        ),
        pincite_precision=_pincite_row(pincites, unpinciteable_lines, report),
        tag_literals=tag_literals,
    )


def report_lines(cases: Mapping[str, Reading]) -> tuple[str, ...]:
    """Summarize each row over its counted cases with the rule-of-three bound."""

    groups: dict[str, list[tuple[str, _GateRow]]] = {name: [] for name in Reading()._rows()}
    for case_id, reading in sorted(cases.items()):
        for name, row in reading._rows().items():
            groups[name].append((case_id, row))

    lines: list[str] = []
    for name, rows in groups.items():
        label = name.replace("_", " ")
        counted = sum(row.counted for _, row in rows)
        failures = [f"{case_id}={code}" for case_id, row in rows if row.counted for code in row.codes]
        passed = not failures
        tallies: Counter[str] = Counter()
        unlocated: list[str] = []
        unread: list[str] = []
        for case_id, row in rows:
            case_tallies = dict(row.tallies)
            tallies.update(case_tallies)
            if case_tallies.get("unlocated", 0):
                unlocated.append(case_id)
                if not row.counted:
                    unread.append(case_id)
        totals = "".join(f", {key.replace('_', ' ')} {value}" for key, value in sorted(tallies.items()))
        lines.append(
            f"{label}: {'pass' if passed else 'fail'}, {bound.bound_text(counted, passed)}{totals}, "
            f"unexercised {len(rows) - counted - len(unread)}"
        )
        if failures:
            lines.append(f"{label} failed: {' '.join(failures)}")
        if unlocated:
            lines.append(f"{label} unlocated: {' '.join(unlocated)}")
        if unread:
            lines.append(f"{label} unread: {' '.join(unread)}")

    tags = sum(reading.tag_literals for reading in cases.values())
    tag_cases = " ".join(case_id for case_id, reading in sorted(cases.items()) if reading.tag_literals)
    lines.append(f"tag literals: {tags}" + (f", ids {tag_cases}" if tag_cases else ""))
    return tuple(lines)
