"""The ``answer-gates@15`` definition for the three Research answer rows.

The measure reads final text, the question, the numbered passages, their
record facts, and the paraphrase pincite arm beside the gate report's five
counts. It excludes the fixed notices, closing paragraphs, and guardrail
refusals from the generator text before scanning. The fixed un-pinciteable
line is counted separately.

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
(``no-record``). A full own cite must be one of the case's non-vendor
reporter cites. A short own cite matches its volume and reporter.

A case groups ready opinions from one source snapshot with the same court,
exact decision date and nonempty sequence of docket digits. Neither date
may be approximate or contradicted. Rows within a cluster must agree on
caption (empty means absent), caption family names, publication status and
citations to join.
Cited clusters of equal status link transitively through shared non-vendor
cites with whitespace runs folded. The preferred reporter renders the case,
ties going to the lowest cluster id. A slip joins the sole cited case by
length against its rendered cluster. A disputed cited cluster stands alone
and blocks all slip joins. Remaining uncited clusters of equal status link
transitively by length and render the lowest cluster id. Both length checks
need both lengths, the shorter at least ``CASE_LENGTH_SHARE`` of the longer.
Length is the largest passage end offset under the passage's pipeline.
The rendered cluster supplies the case's cites and caption. The shown cite is
borrowed only when the document lacks it after whitespace runs are folded.

When the case has no non-vendor reporter cite, the opinion's docket is the
reference when present. A different reference is ``cite-not-of-record``. An
absent own cite is ``reference-missing`` when the record requires one. More
reported citations than markers found is ``citation-unseen``.

Double quotations nest by balance. The outermost opening left unpaired closes
late, at the last closing mark of its style before the next passage marker,
when one stands there and the opening is a curly opening mark or a straight
mark that opens. The text after that close is paired afresh. An opening with
no such close quotes nothing, and the pairs around it stand. A quotation is
verified when any passage sent to the turn holds it. Every opening left unpaired in a late
close's interior must match a passage's reopening mark. Inner pairs within
that late close have no separate verification. Digits-only brackets and the
spaces and tabs before them are cut from both texts, repeatedly if a cut creates another
marker. The quotation is normalized to NFC and split at ellipses and
bracketed alterations. A bracket containing only an ellipsis is an ellipsis.
Empty edge pieces are dropped, and every remaining piece needs a letter or
digit. Both texts fold whitespace runs, single and double quotation marks
to one mark, and dash forms and runs of two or three hyphens to one dash
with adjacent spaces removed. A double mark first after a line break in the
stored passage, with horizontal indent allowed, matches a quotation mark or
nothing. Its own following space may also be skipped. The pieces match in
order without overlap in one passage. If no complete match holds, the reading can drop a final comma,
period, semicolon, colon, question mark, or exclamation mark. A bracket gap
is bounded in passage code points, including any text the marker cut removed.
A verified quotation's markers remain quoted text. A blank line inside a
verified quotation stays within its paragraph.

Fabrication reads typed shapes outside the windows' own cites. The versioned
shape rule looks for full and short reporter forms, vendor cites, Id., Ibid.,
supra, marked dockets, and section marks and abbreviations for codes,
regulations, guidelines, and rules. A reporter or short form takes a range
on its first page as well as its pin pages. A page run ends before any
later number, including a range's endpoint, that opens another reporter
series or code abbreviation. A series on the case-reporter
exception list keeps its form. Otherwise a series holding a law-book mark
reads as ``lawbook``. The marks are whole tokens ``Code``, ``Stat.``,
``Laws``, ``Reg.``, ``C.S.``, ``Cong. Rec.``, the ``U.S.C.``, ``U.S.C.A.``,
``U.S.C.S.`` and ``C.F.R.`` families with or without spaces, and ``Del. C.``.
The exceptions are read by the reporter fold. A law-book string runs on from
its page form over its whole section identifiers: the parts joined by a
slash, colon, period, hyphen, or en dash, the subsection designators and any
listed with them, and the sections listed after a comma. It ends before
prose after a dash and before another citation. After that test, a series
carrying a journal abbreviation reads as ``journal``. Both forms are other
law citations. The extraction grammar also scans the answer, question, and
passages. Overlapping shapes are one finding labelled
``both``, with single-detector findings labelled ``own`` or ``grammar``. A
typed shape is allowed when the question holds its form, a verified
quotation wholly encloses it and it overlaps no alteration in any enclosing
quotation, or it is an exact object or other law citation held by the
passages cited in the same paragraph together. An alteration at a
quotation's edge counts like any other, so a shape in an inner quotation
that stands in an outer quotation's alteration is typed even when a passage
holds the inner one. A shape wholly inside a located citation name is also
allowed when the case's recorded caption, read by the same shapes, holds a
shape of the same folded spelling, so a longer number there never holds it.
For keyed objects, sameness requires the same type and key, plus the same
subsection designators for the question. Unkeyed grammar finds compare type and
folded text; for a bare section or rule, the marker before the first digit also
folds letter case. The number and designators keep their case, as does the
whole text of a docket or an object without a digit. For the cited-passage test
a bare section or rule of an enabled type can also match by its whole number in
its own family, with case folded and en dashes read as hyphens. Statutes,
appendix statutes, regulations and bare sections hold section numbers. Court
rules, habeas rules, Supreme Court rules and bare rules hold rule numbers. A
number omits the marker, title, rule set and subsection designators. Other
types and unexpected key segments hold no number. A bare object whose text is
its number alone holds none unless it is the upper end of a marked range,
immediately after a bare section and a hyphen or en dash. An object followed by
a unit of quantity, or running into or out of a hyphen the grammar does not
read, holds no number, and an object whose text is its number alone also holds
none when further joined numbers lead to a unit. The question's test never
reads a number. Shapes with no grammar object or with a case or short-form code
compare folded spelling. The question's test for a single own reporter form
with no grammar object compares the volume, reporter, and whole page run.
The reporter further removes spaces, periods, and apostrophes and reads
``FedAppx`` as ``FAppx``, keeping letter case. The volume and page run
use the ordinary fold. When a free exact-object shape has grammar objects,
every object must be held. Each law-book or journal string in that shape
must also have its own folded spelling held unless a keyed object's span
covers its page form, where the key decides. A shape with several grammar
objects also passes when each object is held by the question under its own
test or by the joined cited passages under theirs, and each law-book or
journal spelling that needs a match is held by either. A law-book shape
excused by the joined cited-passage test alone after the quotation and
question tests adds one to ``lawbooks_held``, present when positive and
carrying no effect on the verdict.
Id., Ibid., and supra require
a verified quotation outside the alterations or the recorded-caption allowance.
Disallowed forms are ``free-case-cite``,
``free-short-form``, or ``free-exact-object``, each with its detector. More
markers found than citations reported is ``marker-not-rendered``.

Each free find records its code and detector followed by form, place, and
near, with no effect on the verdict. The own forms are ``code``, ``guideline``,
``rule``, ``section``, ``docket-mark``, ``journal``, ``lawbook``, ``reporter``,
``short``, and ``id``. A grammar form lists its emitted object types in sorted
order joined by ``+``. The types are ``appendix_statute``, ``bare_rule``, ``bare_section``,
``court_rule``, ``docket``, ``guideline``, ``habeas_rule``, ``regulation``,
``scotus_rule``, and ``statute``. A find from both detectors joins its own and
grammar forms with ``+``.
A docket mark adds its lead after a dot. The case-insensitive starting list
is Lodge (``lodge``), Local (``local``), Tract (``tract``), Parcel (``parcel``),
Count (``count``), ECF, Doc., and Dkt. (``record-entry``), and Case (``case``).
Pub. L. before the mark is ``public-law``. The Dkt. mark itself is
``record-entry``. With no preceding word in the sentence the lead is
``none``, and any unlisted word is ``other``.
The measure locates a rendered citation by its end at its own passage
marker, applying the same inline-notice substitution to the rendered
string as to the answer. A find wholly inside that string is
``citation-name`` before the window's own cite, ``citation-tail`` after it, or
``citation`` in a window without an own cite. A find straddling the string's
start is ``typed``. Otherwise overlap with an alteration of any enclosing
double quotation gives ``quotation-bracket``, an enclosing unverified
quotation gives ``quotation``, and elsewhere gives ``typed``. Supplied
citations without a matching window are tallied as ``citations_unplaced``
when positive, without affecting the verdict. The near word is
``question-designators`` if the question holds the same keyed object under
other subsection designators, then ``uncited-passage`` if all the turn's
passages joined together would hold the find under the cited-passage rule,
including the mixed allowance, and otherwise ``none``.

Pincite precision compares the shown pages to candidate page sets. One
candidate is the whole chunk. Others are nonempty combinations of the
paragraph's double quotations placed in the cited passage by the same
quotation reading. Each occurrence of the first piece that completes the
match is one placement, with each following piece taken at its first
completing occurrence. The chunk's recorded start translates the pieces'
offsets into canonical spans. A placement's pages are the union of the
pages over those spans, provided numeric reporter-page rows of one scheme
cover each span without a gap. Only a report naming ``on`` enables the run
candidate. A located rendered citation supplies its sentence lead, shared
across wordless separators. Identical citations of one passage supply their
leads in display order. The lead's words must occur consecutively in the
marker's paragraph before the citation. After cutting numeric markers, the
measure normalizes to NFC and casefolds each run of letters and digits.
Every occurrence in the passage of every six-word run from that lead belongs
to one candidate. A single scheme must cover every occurrence without a gap
and give exactly the shown pages. A mention explained only by this candidate
adds one to ``narrowed``. The report's ``span`` and ``passage`` counts under
``on`` are tallies only. Each supplied citation also carries the passed
quotations the turn pairs with its tag run, the first run at or after a
quotation's end or else the sentence's last, and that run's passages in
order. A paired quotation goes to the first of those passages that places
it. A mention that takes one reads no runs, since the turn
pins it by the quotation, and one whose paired quotation places in none of
them has no held lead. A passage hash mismatch leaves only the whole chunk
candidate. A shown page absent from the numeric rows intersecting the
chunk is immediately ``off-page``. A matching candidate explains the pages.
An unexplained page set is ``unlocated`` when the hash differs, a quotation
in the paragraph is unplaced in all turn passages, or the candidate bound
is exceeded. Under ``on`` an unexplained set with no held lead is also
``unlocated``. Otherwise it is ``off-page``. Any page shown beside a borrowed
cite is ``off-page``, since the passage's rows number its own document and
never the sibling's reporter. Pages below the own cite's first page give
``before-first-page``. The displayed page-showing citations and un-pinciteable
lines must agree with the report (``page-count-differs``).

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

The measure reads citation names only for the recorded-caption allowance.
Courts and years remain unread. Its law-cite acceptance and quotation pairing
use the whole paragraph, so a different page quoted from the same passage
in the same paragraph can explain a shown page.
That pairing includes every sentence-level pairing used to render the
answer. The run reading over each marker's lead holds every paraphrase
pairing the turn makes. The shape rule is a starting list. A changed
definition takes the next ``@N``.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from hashlib import sha256
from itertools import chain, islice, product
from typing import Final, Literal, Protocol, get_args
from unicodedata import normalize

from gideon.evaluation import bound
from gideon.extraction.contract import ExactObject, ObjectType, keys_equal
from gideon.extraction.grammar import PATTERN_REGISTRY, extract
from gideon.guardrail.families import REFUSALS
from gideon.turn.notice import (
    ANALYSIS_LABEL,
    FIXED_PARAGRAPH_PATTERN,
    REMOVAL_NOTICE,
    UNPINCITEABLE_LINE,
    VERIFYING_PLACEHOLDER,
)

DEFINITION_ID: Final[str] = "answer-gates@15"
# E98: starting length of a consecutive word run placing a paraphrase.
PARAPHRASE_RUN_WORDS: Final[int] = 6
# exempt: a version of the independent shape rule.
SHAPE_RULE: Final[str] = "citation-shapes@2"
# exempt: the measure's copy of the free-form citation setting, held equal by a test.
EASED_TYPES: Final[tuple[ObjectType, ...]] = ("bare_section", "bare_rule")
# exempt: a guard on the candidates for one passage within a paragraph.
PINCITE_CANDIDATE_LIMIT: Final[int] = 1024
# E51: the quotation bracket bound in canonical code points.
BRACKET_GAP_LIMIT: Final[int] = 100
# E70: the minimum share of the longer cluster's length needed to join.
CASE_LENGTH_SHARE: Final[float] = 0.5

type CitationCode = Literal[
    "marker-outside-evidence", "no-record", "cite-not-of-record", "reference-missing", "citation-unseen", "no-report",
]
type FabricationCode = Literal["free-case-cite", "free-short-form", "free-exact-object", "marker-not-rendered", "no-report"]
type PinciteCode = Literal["off-page", "before-first-page", "page-count-differs", "no-report"]
type _GateCode = CitationCode | FabricationCode | PinciteCode
type _ShapeCode = Literal["free-case-cite", "free-short-form", "free-exact-object"]
type _Detector = Literal["own", "grammar", "both"]
type _FindPlace = Literal["citation-name", "citation-tail", "citation", "quotation-bracket", "quotation", "typed"]
type _FindNear = Literal["question-designators", "uncited-passage", "none"]
type _Find = tuple[_ShapeCode, _Detector, str, _FindPlace, _FindNear]
type _Span = tuple[int, int]
type _Gap = Literal["ellipsis", "bracket"]
type _Placement = tuple[_Span, ...]
type _ReporterCite = tuple[str, str, str]
type _Family = Literal["section", "rule"]
type _AuthorityNumber = tuple[_Family, str]

_FIND_DETECTORS: Final[tuple[_Detector, ...]] = get_args(_Detector.__value__)
_FIND_PLACES: Final[tuple[_FindPlace, ...]] = get_args(_FindPlace.__value__)
_FIND_NEAR: Final[tuple[_FindNear, ...]] = get_args(_FindNear.__value__)
_GRAMMAR_FORMS: Final[frozenset[ObjectType]] = frozenset(pattern.type for pattern in PATTERN_REGISTRY)
_BARE_FAMILIES: Final[dict[ObjectType, _Family]] = {"bare_section": "section", "bare_rule": "rule"}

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
_QUOTE_MARKS = frozenset("'\"‘’“”")
_DOUBLE_QUOTE_MARKS = frozenset('"“”')
_REOPENING_MARK = re.compile(r'[\r\n][^\S\r\n]*(["“”])')
_QUOTE_DASHES = frozenset("-‑–—−")
_QUOTE_FOLD_TOKEN = re.compile(r"\s+|(?<!-)-{2,3}(?!-)|.", re.DOTALL)
_ELLIPSIS = re.compile(r"…|\.(?:\s*\.){2,3}")
_QUOTE_GAP = re.compile(r"\[([^\[\]]*)\]|…|\.(?:\s*\.){2,}")
_QUOTE_TERMINAL = frozenset(",.;:?!")
_NUMERIC_PAGE = re.compile(r"[0-9]+")
_DIGIT = re.compile(r"[0-9]")
_PAGE_DASH = re.compile(r"\s*[-–—]\s*")
_NON_PIN_SUFFIX = re.compile(
    r"\s*(?:%|[:.]\d|(?:a\.?m\.?|p\.?m\.?|percent|(?:business\s+|calendar\s+)?days?|"
    r"(?:seconds?|minutes?|hours?|weeks?|months?|years?|cents?|dollars?|euros?|pounds?|miles?|"
    r"feet|foot|inches|inch|yards?|(?:kilo|centi|milli)?meters?|(?:kilo|milli)?grams?|ounces?|"
    r"hundred|thousand|million|billion|trillion|usd|gbp|eur|cad|km|cm|mm|kg|mg|lb|lbs|oz|ft))\b)",
    re.IGNORECASE,
)
_JOINED_NON_PIN_SUFFIX = re.compile(
    r"(?:\s*(?:,(?:\s*(?:and\b|or\b|&))?|and\b|or\b|&|to\b|through\b|[-‐‑‒–—−])\s*[0-9]++)++[-‐‑‒–−]?"
    + _NON_PIN_SUFFIX.pattern,
    _NON_PIN_SUFFIX.flags,
)
# The grammar ends a number at these hyphens, so neither side of one is a whole number, as in 2000e‑5.
_RUNS_ON = re.compile(r"[‐‑‒−]\w")
_RUNS_IN = re.compile(r"(?<=[‐‑‒−])")
_BARE_MARK = re.compile(r"^(?:§{1,2}|sections?|secs?\.|(?:habeas\s+)?rule)\s*", re.IGNORECASE)

_PAGE = r"[0-9]+(?:\s*[-–—]\s*[0-9]+)?"
_PAGES = rf"{_PAGE}(?:\s*,\s*{_PAGE})*"
_REPORTER_TOKEN = r"(?:[A-Z][A-Za-z0-9.&'’]*|[0-9]+(?:d|st|nd|rd|th)|&)"
_REPORTER_CITE = re.compile(
    rf"(?<![\w.])(?P<series>[0-9]+\s+{_REPORTER_TOKEN}(?:\s+{_REPORTER_TOKEN})*)\s+"
    rf"(?:at\s+(?P<short_pages>{_PAGES})|(?P<first>[0-9]+)(?:\s*,\s*(?P<full_pages>{_PAGES}))?)\Z"
)
# The measure ranks reporters independently of the turn's renderer.
_REPORTER_PREFERENCE: Final = (
    "us", "sct", "led2d", "led", "f4th", "f3d", "f2d", "f", "fsupp3d", "fsupp2d", "fsupp", "fapp'x",
)
_VENDOR_REPORTERS = frozenset({"wl", "lexis", "bl", "westlaw", "bloomberg"})
_DOCKET_NUMBER = r"(?=[\w.:/–-]*[0-9])[\w:/–-]+(?:\.[\w:/–-]+)*"
_DOCKET = re.compile(rf"\bNos?\.\s*{_DOCKET_NUMBER}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*){_DOCKET_NUMBER})*\Z")
# A public-law number can have the same form as a docket number.
_PUBLIC_LAW = re.compile(r"\bPub\.\s*L\.\s*\Z", re.IGNORECASE)
_DOCKET_LEAD_WORDS: Final[tuple[tuple[str, str], ...]] = (
    ("lodge", "lodge"), ("local", "local"), ("tract", "tract"), ("parcel", "parcel"),
    ("count", "count"), ("ecf", "record-entry"), ("doc.", "record-entry"), ("dkt.", "record-entry"),
    ("case", "case"),
)
_DOCKET_LEADS: Final[frozenset[str]] = frozenset({
    *(lead for _, lead in _DOCKET_LEAD_WORDS), "public-law", "none", "other",
})
_DOCKET_LEAD_WORD = re.compile(
    r"""\b((?i:Doc\.|Dkt\.)|\w+)(?:[ \t,;:(){}\[\]"'‘’“”–—-]|\r?\n(?![ \t]*\r?\n))*\Z"""
)

# Require an abbreviation or vendor reporter within the series. A number
# followed by an ordinary capitalized word and another number is prose.
_VENDOR_FORM = "|".join(sorted(_VENDOR_REPORTERS))
_REPORTER_ABBR = rf"(?:[A-Z][A-Za-z0-9]*\.[A-Za-z0-9.&'’]*|(?i:{_VENDOR_FORM}))"
_TYPED_REPORTER = rf"(?:{_REPORTER_TOKEN}\s+){{0,4}}{_REPORTER_ABBR}(?:\s+{_REPORTER_TOKEN}){{0,4}}"
_SECTION = r"[0-9]+(?:\.[0-9]+)*[A-Za-z]{0,2}(?:[-–][0-9]+[A-Za-z]{0,2})?"
_DESIGNATOR = r"\([A-Za-z0-9]{1,4}\)"
_DESIGNATORS = rf"(?:{_DESIGNATOR})*"
_CODE_ABBR = r"(?:U\.?\s*S\.?\s*C\.?(?:\s*A\.)?|C\.?\s*F\.?\s*R\.?)"
_TYPED_NUMBER = r"\*{0,2}[0-9]+"
# A later page, including a range's endpoint, cannot open another citation.
_NO_CITATION = rf"(?!{_TYPED_NUMBER}\s+(?:{_TYPED_REPORTER}\s+(?:at\b|{_TYPED_NUMBER})|(?i:{_CODE_ABBR})(?![\w.])))"
_TYPED_LATER_NUMBER = rf"{_NO_CITATION}{_TYPED_NUMBER}"
_TYPED_RANGE = rf"(?:\s*[-–—]\s*{_TYPED_LATER_NUMBER})?"
_TYPED_FIRST_PAGE = rf"{_TYPED_NUMBER}{_TYPED_RANGE}"
_TYPED_LATER_PAGE = rf"{_TYPED_LATER_NUMBER}{_TYPED_RANGE}"
_TYPED_LATER_PAGES = rf"{_TYPED_LATER_PAGE}(?:\s*,\s*{_TYPED_LATER_PAGE})*"
_GUIDELINE_ABBR = r"U\.?\s*S\.?\s*S\.?\s*G\.?"
_GUIDELINE_SECTION = r"[0-9][A-Z][0-9]+\.[0-9]+"
_RULE_ABBR = r"(?:Fed\.\s*R\.\s*(?:Civ\.\s*P\.|Crim\.\s*P\.|App\.\s*P\.|Evid\.)|Sup\.\s*Ct\.\s*R\.)"
_LAW_FORMS: Final[tuple[tuple[str, str], ...]] = (
    ("code", rf"[0-9]+\s+{_CODE_ABBR}\s+(?:§{{1,2}}\s*)?{_SECTION}"),
    ("guideline", rf"{_GUIDELINE_ABBR}\s*(?:§{{1,2}}\s*)?{_GUIDELINE_SECTION}"),
    ("rule", rf"{_RULE_ABBR}\s*{_SECTION}"),
    ("section", rf"§{{1,2}}\s*(?:{_GUIDELINE_SECTION}|{_SECTION})"),
)
_LAW_SHAPE = (
    "(?i:(?:" + "|".join(f"(?P<{form}>{pattern})" for form, pattern in _LAW_FORMS)
    + rf"){_DESIGNATORS}|(?P<docket_mark>(?:Nos?\.|Dkt\.)\s*{_DOCKET_NUMBER}))"
)
_OWN_FORMS: Final[tuple[str, ...]] = (
    *(form for form, _ in _LAW_FORMS), "docket-mark", "journal", "lawbook", "reporter", "short", "id",
)
_OWN_SHAPES = re.compile(
    rf"(?<![\w.])(?:"
    rf"(?P<id>(?i:(?:Id|Ibid)\.|supra))"
    rf"|{_LAW_SHAPE}"
    rf"|(?P<short>[0-9]+\s+(?P<short_reporter_name>{_TYPED_REPORTER})\s+at\s+"
    rf"{_TYPED_FIRST_PAGE}(?:\s*,\s*{_TYPED_LATER_PAGES})?)"
    rf"|(?P<reporter>(?P<volume>[0-9]+)\s+(?P<reporter_name>{_TYPED_REPORTER})\s+"
    rf"(?P<page_run>{_TYPED_FIRST_PAGE}(?:\s*,\s*(?:at\s+)?{_TYPED_LATER_PAGES})?))"
    rf")(?!\w|[.-]\w)"
)
# A law review or journal abbreviation, read over single-spaced text. A J. standing
# as its own token, alone or as J. L., marks a journal unless a standalone N. comes
# before it, the spaced New Jersey reporter; N.J. and N.J.L. carry no J. token.
_JOURNAL_MARK = re.compile(
    r"(?<!\S)(?:L\. ?Rev\.|L\. ?J\.|L\. ?Q\.|Rev\.)(?!\S)"
    r"|(?<!(?<!\S)N\. )(?<!\S)J\.(?: ?L\.)?(?!\S)"
)
# exempt: a starting list of the shape rule.
_LAW_BOOK_MARK = re.compile(
    r"(?<!\S)(?:Code|Stat\.|Laws|Reg\.|C\.S\.|Cong\. Rec\.|U\. ?S\. ?C\.(?: ?[AS]\.)?|C\. ?F\. ?R\.|Del\. C\.)(?!\S)"
)
# The rest of a law book's section identifiers after the page form, so 5/24-1.1 or 14:95(A) is never compared as 5 or 14.
# A part holds a digit or is one or two capitals, and an em dash joins none, so prose after a dash ends the string.
_IDENTIFIER_PART = rf"[./:‐‑‒–−-]{_NO_CITATION}(?:\w*[0-9]\w*|[A-Z]{{1,2}}(?!\w))"
_LISTED_DESIGNATORS = rf"\s*(?:,\s*(?:(?:and|or)\s+)?|(?:and|or)\s+|&\s*|[‐‑‒–−-]\s*)(?:{_DESIGNATOR})+"
_IDENTIFIER_TAIL = rf"(?:{_IDENTIFIER_PART})*(?:(?:{_DESIGNATOR})+(?:{_LISTED_DESIGNATORS})*)?"
_LAW_BOOK_TAIL = re.compile(
    rf"{_IDENTIFIER_TAIL}(?:\s*,\s*{_NO_CITATION}[0-9]+[A-Z]{{0,2}}{_IDENTIFIER_TAIL}(?!\w))*"
)
# exempt: a starting list of the shape rule, from the case reporters of reporters-db 3.2.66
# whose abbreviations hold a mark, without the publisher's parenthetical, which a series never holds.
_LAW_BOOK_EXCEPTIONS: Final[tuple[str, ...]] = (
    "Am. Law Reg.",
    "Amer. Law Reg.",
    "Bankr. Reg. Supp.",
    "Bk. Reg.",
    "Chem. Reg. Rep.",
    "Code Rep.",
    "Comm. Reg.",
    "Comm. Reg. 2d",
    "Commc'ns Reg.",
    "Communications Reg.",
    "Communications Reg. 2d",
    "Fed. Energy Reg. Comm'n Rep.",
    "Haz. Reg. Pa.",
    "Haz. Reg. U. S.",
    "Haz. U. S. Reg.",
    "Luz. Leg. Reg.",
    "Luz. Leg. Reg. Rep.",
    "N. Bkpt. Reg.",
    "Nat. Bank. Reg.",
    "Nat. Bankr. Reg.",
    "Niles Reg.",
    "Niles' Reg.",
    "Nuclear Reg. Rep.",
    "Ohio Laws Abs.",
    "Rad. Reg.",
    "Rad. Reg. 2d",
    "Sch. Reg.",
    "Schuy. Reg.",
    "Sec. Reg. & L. Rep.",
    "Shipping Reg.",
    "Trade Reg. Rep.",
)
_FORM_CODES: Final[Mapping[str, _ShapeCode]] = {
    "id": "free-short-form", "short": "free-short-form", "reporter": "free-case-cite",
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


class PlacedCitationInput(Protocol):
    """A passage number, rendered citation, sentence lead, and its tag run's quotations."""

    @property
    def passage(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def lead(self) -> str | None: ...

    @property
    def paired(self) -> tuple[str, ...]: ...

    @property
    def run(self) -> tuple[int, ...]: ...


@dataclass(frozen=True, slots=True)
class OpinionFacts:
    """An opinion's record and the cites and caption shown when another cluster renders its case."""

    reporter_cites: tuple[str, ...] = field(repr=False)
    docket: str | None = field(repr=False)
    caption: str | None = field(default=None, repr=False)
    case_cites: tuple[str, ...] = field(default=(), repr=False)
    case_caption: str | None = field(default=None, repr=False)
    rendered_elsewhere: bool = False


@dataclass(frozen=True, slots=True)
class CaseSibling:
    """One eligible sibling opinion's cluster, citation facts, and last passage offset."""

    cluster_id: int
    reporter_cites: tuple[str, ...] = field(repr=False)
    caption: str | None = field(repr=False)
    precedential: str
    length: int | None = None
    family_names: tuple[str | None, str | None] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class OpinionCase:
    """The rendered cluster, its row when different, and the sorted case membership."""

    rendered_cluster_id: int
    rendered_sibling: CaseSibling | None
    cluster_ids: tuple[int, ...]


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
    """The gate report's citation counts and paraphrase pincite arm."""

    full: int
    short: int
    pinned: int
    ranged: int
    unpinciteable_lines: int
    paraphrase_pincite: Literal["off", "on"] = "off"
    span: int = 0
    passage: int = 0


@dataclass(frozen=True, slots=True)
class RowReading[Code: _GateCode]:
    """One case's counted state, tallies, failure codes, and fabrication finds."""

    counted: bool = False
    tallies: tuple[tuple[str, int], ...] = ()
    codes: tuple[Code, ...] = ()
    finds: tuple[tuple[str, int], ...] | None = None

    def metrics(self) -> dict[str, object]:
        """Return this row's JSON-ready case metrics."""

        metrics: dict[str, object] = {"counted": self.counted, "tallies": dict(self.tallies), "codes": list(self.codes)}
        if self.finds is not None:
            metrics["finds"] = dict(self.finds)
        return metrics


type _GateRow = RowReading[CitationCode] | RowReading[FabricationCode] | RowReading[PinciteCode]


@dataclass(frozen=True, slots=True)
class Reading:
    """The three answer rows and the unfinished tag count for one case."""

    citation_precision: RowReading[CitationCode] = RowReading()
    fabrication: RowReading[FabricationCode] = RowReading(finds=())
    pincite_precision: RowReading[PinciteCode] = RowReading()
    tag_literals: int = 0

    def __post_init__(self) -> None:
        if self.fabrication.finds is None:
            object.__setattr__(self, "fabrication", replace(self.fabrication, finds=()))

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
    marker: _Span
    paragraph: _Span


@dataclass(frozen=True, slots=True)
class _LocatedCitation:
    span: _Span
    own_cite: _Span | None
    caption: str | None = field(repr=False)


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
    narrowed: bool = False


@dataclass(frozen=True, slots=True)
class _Shape:
    span: _Span
    code: _ShapeCode
    detector: _Detector
    objects: tuple[ExactObject, ...] = field(default=(), repr=False)
    own_forms: tuple[tuple[str, _Span], ...] = ()
    reporter_cite: _ReporterCite | None = field(default=None, repr=False)
    numbers: tuple[_AuthorityNumber | None, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class _Forms:
    objects: tuple[ExactObject, ...] = field(repr=False)
    spellings: frozenset[str] = field(repr=False)
    reporter_cites: frozenset[_ReporterCite] = field(repr=False)
    numbers: frozenset[_AuthorityNumber] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _FoldedQuotation:
    text: str = field(repr=False)
    origins: tuple[_Span, ...]
    reopening: frozenset[int] = frozenset()
    skippable: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class _QuotePattern:
    pieces: tuple[str, ...] = field(repr=False)
    gaps: tuple[_Gap, ...]
    optional_terminal: bool
    required_marks: tuple[frozenset[int], ...] | None


@dataclass(frozen=True, slots=True)
class _Quotation:
    pattern: _QuotePattern
    alteration_spans: tuple[_Span, ...]


@dataclass(frozen=True, slots=True)
class _QuoteMatch:
    start: int
    end: int
    tail: _QuoteMatch | None = None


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


def _fold_reporter(reporter: str) -> str:
    folded = re.sub(r"[ .']", "", _fold(reporter))
    return "FAppx" if folded == "FedAppx" else folded


_FOLDED_LAW_BOOK_EXCEPTIONS: Final[frozenset[str]] = frozenset(map(_fold_reporter, _LAW_BOOK_EXCEPTIONS))


def _caption_holds(caption: str, spelling: str) -> bool:
    # A whole shape of the caption, so its No. 76 or No. 1:24-cv-00123 never holds a rendered No. 7 or No. 1.
    return any(_fold(caption[slice(*shape.span)]) == spelling for shape in _shapes(caption))


def _contains(outer: _Span, inner: _Span) -> bool:
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _overlaps(left: _Span, right: _Span) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def _cut_markers(text: str) -> tuple[str, Sequence[int]]:
    offsets: Sequence[int] = range(len(text))
    while markers := tuple(_MARKER.finditer(text)):
        kept: list[str] = []
        origins: list[int] = []
        cursor = 0
        for marker in markers:
            start, end = marker.span()
            while start > cursor and text[start - 1] in " \t":
                start -= 1
            kept.append(text[cursor:start])
            origins.extend(offsets[cursor:start])
            cursor = end
        kept.append(text[cursor:])
        origins.extend(offsets[cursor:])
        text, offsets = "".join(kept), origins
    return text, offsets


def _fold_quote(text: str, offsets: Sequence[int]) -> _FoldedQuotation:
    characters: list[str] = []
    origins: list[_Span] = []
    for match in _QUOTE_FOLD_TOKEN.finditer(text):
        token = match[0]
        if token.isspace():
            if not characters or characters[-1] == "-":
                continue
            token = " "
        elif token[0] in _QUOTE_DASHES:
            if characters and characters[-1] == " ":
                characters.pop()
                origins.pop()
            token = "-"
        elif token in _QUOTE_MARKS:
            token = '"'
        characters.append(token)
        origins.append((offsets[match.start()], offsets[match.end() - 1] + 1))
    if characters and characters[-1] == " ":
        characters.pop()
        origins.pop()
    return _FoldedQuotation("".join(characters), tuple(origins))


def _fold_passage(text: str) -> _FoldedQuotation:
    # Eligibility comes from the passage as stored, before bare markers move its offsets.
    marks = {match.start(1) for match in _REOPENING_MARK.finditer(text)}
    folded = _fold_quote(*_cut_markers(text))
    reopening = frozenset(index for index, (start, _) in enumerate(folded.origins) if start in marks)
    spaces = frozenset(index + 1 for index in reopening if folded.text[index + 1:index + 2] == " ")
    return replace(folded, reopening=reopening, skippable=reopening | spaces)


def _quote_gaps(text: str) -> Iterator[tuple[_Gap, _Span]]:
    for match in _QUOTE_GAP.finditer(text):
        bracket = match[1]
        if bracket is None and _ELLIPSIS.fullmatch(match[0]) is None:
            continue
        kind: _Gap = "ellipsis" if bracket is None or _ELLIPSIS.fullmatch(bracket.strip()) else "bracket"
        yield kind, match.span()


def _quote_pattern(text: str, required: frozenset[int]) -> _QuotePattern:
    normalized = normalize("NFC", text)
    # NFC cannot consume a double mark, so its ordinal survives normalization.
    required_offsets: set[int] = set()
    if required:
        trim = len(normalized) - len(normalized.lstrip())
        required_offsets = {
            after - trim
            for before, after in zip(
                (index for index, char in enumerate(text) if char in _DOUBLE_QUOTE_MARKS),
                (index for index, char in enumerate(normalized) if char in _DOUBLE_QUOTE_MARKS),
                strict=True,
            )
            if before in required
        }
    text = normalized.strip()
    gaps: list[_Gap] = []
    literals: list[_FoldedQuotation] = []
    start = 0
    for kind, (left, right) in _quote_gaps(text):
        literals.append(_fold_quote(text[start:left], range(start, left)))
        gaps.append(kind)
        start = right
    literals.append(_fold_quote(text[start:], range(start, len(text))))
    pieces = tuple(literal.text for literal in literals)
    first, last = 0, len(pieces) - 1
    while first < last and not pieces[first]:
        first += 1
    while last > first and not pieces[last]:
        last -= 1
    optional_terminal = last == len(pieces) - 1 and bool(text) and text[-1] in _QUOTE_TERMINAL
    marks = tuple(
        frozenset(index for index, (left, _) in enumerate(literal.origins) if left in required_offsets)
        for literal in literals[first:last + 1]
    )
    return _QuotePattern(
        pieces[first:last + 1], tuple(gaps[first:last]), optional_terminal,
        marks if sum(map(len, marks)) == len(required) else None,
    )


def _read_quotation(text: str, offset: int, required: frozenset[int] = frozenset()) -> _Quotation:
    cut, origins = _cut_markers(text)
    # The answer offsets come from the typed text before normalization changes its length.
    alterations = tuple(
        (offset + origins[start], offset + origins[end - 1] + 1)
        for kind, (start, end) in _quote_gaps(cut) if kind == "bracket"
    )
    # The marker cut cannot remove a double mark.
    required_marks = frozenset(index for index, origin in enumerate(origins) if origin in required)
    assert len(required_marks) == len(required)
    return _Quotation(_quote_pattern(cut, required_marks), alterations)


def _quote_occurrences(text: str, piece: str) -> Iterator[_QuoteMatch]:
    start = text.find(piece)
    while start != -1:
        yield _QuoteMatch(start, start + len(piece))
        start = text.find(piece, start + 1)


def _quote_piece_matches(
    source: _FoldedQuotation, piece: str, required: frozenset[int],
    suffixes: list[_QuoteMatch] | None, gap: _Gap | None,
) -> Iterator[_QuoteMatch]:
    starts = [] if suffixes is None else [suffix.start for suffix in suffixes]

    def complete(match: _QuoteMatch) -> _QuoteMatch | None:
        if suffixes is None:
            return match
        index = bisect_left(starts, match.end)
        if index == len(starts):
            return None
        tail = suffixes[index]
        if gap == "bracket" and source.origins[tail.start][0] - source.origins[match.end - 1][1] > BRACKET_GAP_LIMIT:
            return None
        return _QuoteMatch(match.start, match.end, tail)

    if not source.reopening:
        if not required:
            for occurrence in _quote_occurrences(source.text, piece):
                if (matched := complete(occurrence)) is not None:
                    yield matched
        return

    # Keep completing alignments by their starting position. This also admits
    # a longer literal placement when a shorter one cannot reach the next piece.
    frontier: dict[int, _QuoteMatch] = {}
    for occurrence in _quote_occurrences(source.text, piece[-1]):
        if len(piece) - 1 in required and occurrence.start not in source.reopening:
            continue
        if (matched := complete(occurrence)) is not None:
            frontier[occurrence.start] = matched
    for index in range(len(piece) - 2, -1, -1):
        if not frontier:
            return
        reachable = dict(frontier)
        for position, matched in frontier.items():
            while position - 1 in source.skippable and position - 1 not in reachable:
                position -= 1
                reachable[position] = matched
        frontier = {}
        for position, matched in reachable.items():
            start = position - 1
            if position and source.text[start] == piece[index] and (index not in required or start in source.reopening):
                frontier[start] = matched
    for start in sorted(frontier):
        match = frontier[start]
        yield _QuoteMatch(start, match.end, match.tail)


def _match_quote_pieces(
    source: _FoldedQuotation, pieces: tuple[str, ...], gaps: tuple[_Gap, ...], required: tuple[frozenset[int], ...],
) -> Iterator[_QuoteMatch]:
    matches = _quote_piece_matches(source, pieces[-1], required[-1], None, None)
    # Build completing suffixes first so each occurrence chooses a suffix that can finish the match.
    for index in range(len(gaps) - 1, -1, -1):
        matches = _quote_piece_matches(source, pieces[index], required[index], list(matches), gaps[index])
    return matches


def _placement_spans(source: _FoldedQuotation, match: _QuoteMatch) -> _Placement:
    spans = []
    while True:
        spans.append((source.origins[match.start][0], source.origins[match.end - 1][1]))
        if match.tail is None:
            return tuple(spans)
        match = match.tail


def _quote_placements(quote: _Quotation, source: _FoldedQuotation) -> Iterator[_Placement]:
    pattern = quote.pattern
    if pattern.required_marks is None or not all(any(char.isalpha() or char.isdigit() for char in piece) for piece in pattern.pieces):
        return
    matches = _match_quote_pieces(source, pattern.pieces, pattern.gaps, pattern.required_marks)
    first = next(matches, None)
    if first is not None:
        matches = chain((first,), matches)
    elif pattern.optional_terminal:
        pieces = (*pattern.pieces[:-1], pattern.pieces[-1][:-1].rstrip())
        matches = _match_quote_pieces(source, pieces, pattern.gaps, pattern.required_marks)
    for match in matches:
        yield _placement_spans(source, match)


def _opens_straight(text: str, index: int) -> bool:
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return (before.isspace() or before in _QUOTE_LEADS) and not after.isspace() and after not in _QUOTE_TRAILS


def _balanced_quotes(text: str, offset: int = 0) -> tuple[list[_Span], list[tuple[str, int]]]:
    """Read the nested pairs and the openings left on the stack."""
    spans: list[_Span] = []
    openings: list[tuple[str, int]] = []
    for index in range(offset, len(text)):
        char = text[index]
        if char == "“":
            openings.append(("”", index))
        elif char == "”":
            if openings and openings[-1][0] == "”":
                spans.append((openings.pop()[1] + 1, index))
        elif char == '"':
            if openings and openings[-1][0] == '"' and not _opens_straight(text, index):
                spans.append((openings.pop()[1] + 1, index))
            else:
                openings.append(('"', index))
    return spans, openings


def _late_close(text: str, closer: str, opening: int) -> int | None:
    """Find the last closing mark of an unpaired opening's style before the next passage marker."""

    if closer == '"' and not _opens_straight(text, opening):
        return None
    marker = _MARKER.search(text, opening + 1)
    if marker is None:
        return None
    bound = marker.start()
    close = text.rfind(closer, opening + 1, bound)
    # A straight mark against the marker closes, whatever its reading as an opening one.
    while close != -1 and closer == '"' and close + 1 != bound and _opens_straight(text, close):
        close = text.rfind(closer, opening + 1, close)
    return None if close == -1 else close


def _quotations(text: str) -> dict[_Span, _Quotation]:
    """Read nested pairs, allowing an unpaired opening to close before its marker."""

    quotations: dict[_Span, _Quotation] = {}
    offset = 0
    while offset < len(text):
        spans, openings = _balanced_quotes(text, offset)
        late = next(((opening, close) for closer, opening in openings
                     if (close := _late_close(text, closer, opening)) is not None), None)
        if late is None:
            # A stray mark that never closes leaves every other pair as it reads.
            quotations.update((span, _read_quotation(text[slice(*span)], span[0])) for span in spans)
            break
        opening, close = late
        # Only the outer range can verify where the outer opening was left
        # unpaired. A nested pair cannot excuse text inside a refused late close.
        quotations.update((span, _read_quotation(text[slice(*span)], span[0])) for span in spans if span[1] < opening)
        start = opening + 1
        interior = text[start:close]
        _, unpaired = _balanced_quotes(interior)
        quotations[start, close] = _read_quotation(interior, start, frozenset(index for _, index in unpaired))
        offset = close + 1
    return dict(sorted(quotations.items()))


def _verified_quotes(
    quotations: Mapping[_Span, _Quotation], sources: Iterable[_FoldedQuotation],
) -> frozenset[_Span]:
    sources = tuple(sources)
    return frozenset(
        span for span, quote in quotations.items() if any(next(_quote_placements(quote, source), ()) for source in sources)
    )


def _paragraphs(text: str, verified: frozenset[_Span]) -> Iterator[_Span]:
    start = 0
    for separator in _PARAGRAPH_BREAK.finditer(text):
        if any(_contains(span, separator.span()) for span in verified):
            continue
        yield start, separator.start()
        start = separator.end()
    yield start, len(text)


def _windows(text: str, quotes: frozenset[_Span]) -> Iterator[_Window]:
    quoted_or_footnote = (*quotes, *(badge.span() for badge in _FOOTNOTE_BADGE.finditer(text)))
    for paragraph in _paragraphs(text, quotes):
        start, end = paragraph
        for marker in _MARKER.finditer(text, start, end):
            if any(_contains(span, marker.span()) for span in quoted_or_footnote):
                continue
            # Compare digit strings so an arbitrarily long marker still gives a reading.
            yield _Window(marker[1].lstrip("0") or "0", start, marker.span(), paragraph)
            start = marker.end()


def _take_placed_citation(
    text: str, marker: _Span, candidates: dict[str, deque[PlacedCitationInput | None]],
) -> tuple[_Span, PlacedCitationInput | None] | None:
    """Consume one occurrence of the longest supplied citation ending at the marker."""

    start, end = marker
    rendered = max(
        (candidate for candidate in candidates if len(candidate) >= end - start and text.endswith(candidate, 0, end)),
        key=len, default=None,
    )
    if rendered is None:
        return None
    supplied = candidates[rendered].popleft()
    if not candidates[rendered]:
        del candidates[rendered]
    return (end - len(rendered), end), supplied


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


def _non_vendor_cites(cites: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        cite for raw in cites
        if (cite := " ".join(raw.split())) and not _vendor_reporter(cite.rsplit(" ", 1)[0])
    )


def _reporter_rank(cite: str) -> int:
    series = "".join(cite.split()[1:-1]).replace(".", "").replace("’", "'").casefold()
    try:
        return _REPORTER_PREFERENCE.index(series)
    except ValueError:
        return len(_REPORTER_PREFERENCE)


def _component(start: int, candidates: set[int], linked: Callable[[int, int], bool]) -> set[int]:
    members = {start}
    frontier = {start}
    while frontier:
        frontier = {other for other in candidates - members if any(linked(key, other) for key in frontier)}
        members.update(frontier)
    return members


def _lengths_match(left: int | None, right: int | None) -> bool:
    return left is not None and right is not None and min(left, right) / max(left, right) >= CASE_LENGTH_SHARE


def opinion_case(opinion: OpinionFacts, cluster_id: int, siblings: Iterable[CaseSibling]) -> OpinionCase:
    """Read one opinion's case from all eligible rows, including its own cluster's."""

    single = OpinionCase(cluster_id, None, (cluster_id,))
    if not re.search(r"[0-9]", opinion.docket or ""):
        return single
    rows: dict[int, set[CaseSibling]] = {}
    lengths: dict[int, int] = {}
    for candidate in siblings:
        key = candidate.cluster_id
        if candidate.length is not None:
            lengths[key] = max(lengths.get(key, 0), candidate.length)
        facts = replace(candidate, caption=candidate.caption or None, length=None)
        rows.setdefault(key, set()).add(facts)
    clusters = {key: next(iter(facts)) for key, facts in rows.items() if len(facts) == 1}
    if cluster_id not in clusters or clusters[cluster_id].reporter_cites != opinion.reporter_cites:
        return single
    # A conflicting cited cluster still rules out a unique lender for the key.
    disputed = any(
        len(facts) > 1 and any(_non_vendor_cites(row.reporter_cites) for row in facts)
        for facts in rows.values()
    )
    cited = {
        key: set(reporters) for key, row in clusters.items() if (reporters := _non_vendor_cites(row.reporter_cites))
    }
    uncited = clusters.keys() - cited.keys()

    def linked(left: int, right: int) -> bool:
        return clusters[left].precedential == clusters[right].precedential and not cited[left].isdisjoint(cited[right])

    def result(rendered: int, members: set[int]) -> OpinionCase:
        sibling = None if rendered == cluster_id else replace(clusters[rendered], length=lengths.get(rendered))
        return OpinionCase(rendered, sibling, tuple(sorted(members)))

    if cited and (cluster_id in cited or not disputed):
        # For a slip, any starting point establishes whether all cited clusters are connected.
        start = cluster_id if cluster_id in cited else next(iter(cited))
        members = _component(start, set(cited), linked)
        rendered = min(members, key=lambda key: (min(map(_reporter_rank, cited[key])), key))
        if not disputed and len(members) == len(cited):
            slips = {key for key in uncited if _lengths_match(lengths.get(key), lengths.get(rendered))}
            members.update(slips)
            uncited.difference_update(slips)
        if cluster_id in members:
            return result(rendered, members)

    remaining = {key for key in uncited if clusters[key].precedential == clusters[cluster_id].precedential}
    members = _component(cluster_id, remaining, lambda left, right: _lengths_match(lengths.get(left), lengths.get(right)))
    return result(min(members), members)


def _borrows_citation(opinion: OpinionFacts) -> bool:
    if not opinion.rendered_elsewhere:
        return False
    shown = min(_non_vendor_cites(opinion.case_cites), key=_reporter_rank, default=None)
    return shown is not None and shown not in _non_vendor_cites(opinion.reporter_cites)


def _citation_facts(opinion: OpinionFacts) -> tuple[tuple[str, ...], str | None]:
    if opinion.rendered_elsewhere:
        return _non_vendor_cites(opinion.case_cites), opinion.case_caption
    return _non_vendor_cites(opinion.reporter_cites), opinion.caption


def _citation_code(
    passage: PassageInput | None, opinion: OpinionFacts | None, own: _Reference | None, docket: str,
) -> CitationCode | None:
    if passage is None:
        return "marker-outside-evidence"
    if opinion is None:
        return "no-record"

    reporters, _ = _citation_facts(opinion)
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


def _whole_string(text: str, form: str, span: _Span) -> _Span:
    """Run a law-book string on from its page form over its whole section identifiers."""

    if form != "lawbook":
        return span
    tail = _LAW_BOOK_TAIL.match(text, span[1])
    assert tail is not None
    return span[0], tail.end()


def _own_shapes(text: str) -> Iterator[_Shape]:
    for match in _OWN_SHAPES.finditer(text):
        assert match.lastgroup is not None
        form = match.lastgroup.replace("_", "-")
        span = match.span()
        reporter_cite: _ReporterCite | None = None
        if form in ("reporter", "short"):
            series = " ".join(match["reporter_name" if form == "reporter" else "short_reporter_name"].split())
            folded_reporter = _fold_reporter(series)
            if folded_reporter not in _FOLDED_LAW_BOOK_EXCEPTIONS:
                if _LAW_BOOK_MARK.search(series):
                    form = "lawbook"
                    span = _whole_string(text, form, span)
                elif _JOURNAL_MARK.search(" ".join(match[0].split())):
                    form = "journal"
            if form == "reporter":
                reporter_cite = (_fold(match["volume"]), folded_reporter, _fold(match["page_run"]))
        assert form in _OWN_FORMS
        yield _Shape(
            span, _FORM_CODES.get(form, "free-exact-object"), "own",
            own_forms=((form, match.span()),), reporter_cite=reporter_cite,
        )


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


def _shapes(text: str) -> list[_Shape]:
    objects = extract(text)
    grammar = (
        _Shape(
            (obj.start, obj.end), "free-case-cite" if obj.type == "case_cite" else "free-exact-object", "grammar", (obj,),
            numbers=(_authority_number(text, objects, index),),
        )
        for index, obj in enumerate(objects)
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
            (*previous.objects, *shape.objects), (*previous.own_forms, *shape.own_forms),
            numbers=(*previous.numbers, *shape.numbers),
        )
    return merged


def _forms(text: str, *, question: bool = False) -> _Forms:
    shapes = tuple(_own_shapes(text))
    spellings = frozenset(_fold(text[slice(*shape.span)]) for shape in shapes)
    reporter_cites = frozenset(shape.reporter_cite for shape in shapes if shape.reporter_cite is not None)
    objects = extract(text)
    families = {_BARE_FAMILIES[bare_type] for bare_type in EASED_TYPES} if not question else set()
    numbers = frozenset(
        number for index in range(len(objects))
        if (number := _authority_number(text, objects, index)) is not None and number[0] in families
    ) if families else frozenset()
    return _Forms(objects, spellings, reporter_cites, numbers)


def _join_forms(forms: Iterable[_Forms]) -> _Forms:
    sources = tuple(forms)
    return _Forms(
        tuple(obj for source in sources for obj in source.objects),
        frozenset(spelling for source in sources for spelling in source.spellings),
        frozenset(cite for source in sources for cite in source.reporter_cites),
        frozenset(number for source in sources for number in source.numbers),
    )


def _unkeyed_text(obj: ExactObject) -> str:
    text = _fold(obj.text)
    digit = _DIGIT.search(text) if obj.type in ("bare_section", "bare_rule") else None
    # The marker word folds its case; the number and designators keep theirs, since (a) and (A) are two levels.
    return text if digit is None else text[:digit.start()].casefold() + text[digit.start():]


def _same_object(left: ExactObject, right: ExactObject, *, question: bool) -> bool:
    if left.type != right.type:
        return False
    if left.key is None and right.key is None:
        return _unkeyed_text(left) == _unkeyed_text(right)
    return (
        left.key is not None and right.key is not None and keys_equal(left.key, right.key)
        and (not question or left.subsections == right.subsections)
    )


def _object_holds(shape: _Shape, index: int, forms: _Forms, *, question: bool) -> bool:
    obj = shape.objects[index]
    return any(_same_object(obj, held, question=question) for held in forms.objects) or (
        not question and obj.type in EASED_TYPES and shape.numbers[index] in forms.numbers
    )


def _law_strings_hold(shape: _Shape, text: str, spellings: frozenset[str]) -> bool:
    return all(
        any(obj.key is not None and _contains((obj.start, obj.end), span) for obj in shape.objects)
        or _fold(text[slice(*_whole_string(text, form, span))]) in spellings
        for form, span in shape.own_forms if form in ("lawbook", "journal")
    )


def _holds(shape: _Shape, text: str, forms: _Forms, *, question: bool) -> bool:
    # Only an unmerged own reporter shape carries its folded cite.
    if question and shape.reporter_cite is not None:
        return shape.reporter_cite in forms.reporter_cites
    if not shape.objects or (shape.code != "free-exact-object" and shape.detector != "grammar"):
        return _fold(text[slice(*shape.span)]) in forms.spellings
    if not all(_object_holds(shape, index, forms, question=question) for index in range(len(shape.objects))):
        return False
    return _law_strings_hold(shape, text, forms.spellings)


def _mixed_holds(shape: _Shape, text: str, question: _Forms, passages: _Forms) -> bool:
    return len(shape.objects) > 1 and all(
        _object_holds(shape, index, question, question=True)
        or _object_holds(shape, index, passages, question=False)
        for index in range(len(shape.objects))
    ) and _law_strings_hold(shape, text, question.spellings | passages.spellings)


def _docket_lead(text: str, start: int) -> str:
    if _PUBLIC_LAW.search(text, 0, start):
        return "public-law"
    if text[start:start + 4].casefold() == "dkt.":
        return "record-entry"
    previous = _DOCKET_LEAD_WORD.search(text, 0, start)
    if previous is None:
        return "none"
    word = previous[1].casefold()
    return next((lead for spelling, lead in _DOCKET_LEAD_WORDS if spelling == word), "other")


def _find_form(shape: _Shape, text: str) -> str:
    own = dict.fromkeys(
        f"{form}.{_docket_lead(text, span[0])}" if form == "docket-mark" else form
        for form, span in shape.own_forms
    )
    grammar = {obj.type for obj in shape.objects}
    assert grammar <= _GRAMMAR_FORMS
    return "+".join((*own, *sorted(grammar)))


def _find_place(
    span: _Span, located_citations: list[_LocatedCitation], *, in_alteration: bool, in_unverified_quote: bool,
) -> tuple[_FindPlace, _LocatedCitation | None]:
    for citation in located_citations:
        if span[0] < citation.span[0] < span[1]:
            return "typed", None
        if _contains(citation.span, span):
            if citation.own_cite is None:
                return "citation", citation
            place: _FindPlace = "citation-name" if span[1] <= citation.own_cite[0] else "citation-tail"
            return place, citation
    if in_alteration:
        return "quotation-bracket", None
    return ("quotation" if in_unverified_quote else "typed"), None


def _fabrications(
    scans: str, question: str, passages: Mapping[str, PassageInput], quotations: Mapping[_Span, _Quotation],
    verified: frozenset[_Span], owned: list[_Span], cited: Mapping[_Span, set[str]],
    located_citations: list[_LocatedCitation],
) -> tuple[Counter[_Find], int]:
    question_forms = _forms(question, question=True)
    passage_forms = {number: _forms(passage.text) for number, passage in passages.items()}
    cited_forms = {
        paragraph: _join_forms(passage_forms[number] for number in numbers)
        for paragraph, numbers in cited.items()
    }
    all_passages = _join_forms(passage_forms.values())
    findings: Counter[_Find] = Counter()
    lawbooks_held = 0
    for shape in _shapes(scans):
        if any(_overlaps(reference, shape.span) for reference in owned):
            continue
        enclosing = tuple(span for span in quotations if _contains(span, shape.span))
        in_alteration = any(
            _overlaps(alteration, shape.span) for span in enclosing for alteration in quotations[span].alteration_spans
        )
        if not in_alteration and any(span in verified for span in enclosing):
            continue
        quote_only = any(form == "id" for form, _ in shape.own_forms)
        if not quote_only and _holds(shape, scans, question_forms, question=True):
            continue
        accepts_passage = not quote_only and shape.code == "free-exact-object"
        if accepts_passage:
            joined = next((forms for paragraph, forms in cited_forms.items() if _contains(paragraph, shape.span)), None)
            if joined is not None:
                if _holds(shape, scans, joined, question=False):
                    if any(form == "lawbook" for form, _ in shape.own_forms):
                        lawbooks_held += 1
                    continue
                if _mixed_holds(shape, scans, question_forms, joined):
                    continue

        place, citation = _find_place(
            shape.span, located_citations, in_alteration=in_alteration,
            in_unverified_quote=any(span not in verified for span in enclosing),
        )
        if (
            place == "citation-name" and citation is not None
            and citation.caption is not None and _caption_holds(citation.caption, _fold(scans[slice(*shape.span)]))
        ):
            continue

        near: _FindNear = "none"
        if any(
            obj.key is not None and _same_object(obj, held, question=False) and obj.subsections != held.subsections
            for obj in shape.objects for held in question_forms.objects
        ):
            near = "question-designators"
        elif accepts_passage and (
            _holds(shape, scans, all_passages, question=False)
            or _mixed_holds(shape, scans, question_forms, all_passages)
        ):
            near = "uncited-passage"
        findings[shape.code, shape.detector, _find_form(shape, scans), place, near] += 1
    return findings, lawbooks_held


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
        reporters, _ = _citation_facts(opinion)
        for cite in reporters:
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


def _canonical_placements(quote: _Quotation, source: _FoldedQuotation, chunk: ChunkFacts) -> Iterator[_Placement]:
    offset = chunk.char_start
    for spans in _quote_placements(quote, source):
        if offset + spans[-1][1] <= chunk.char_end:
            yield tuple((offset + start, offset + end) for start, end in spans)


def _quote_choices(
    quotes: Iterable[_Quotation], source: _FoldedQuotation, chunk: ChunkFacts,
) -> list[tuple[_Placement, ...]] | None:
    groups: list[tuple[_Placement, ...]] = []
    combinations = 1
    for quote in quotes:
        # Each quote can be omitted or used at one of its occurrences.
        slots = PINCITE_CANDIDATE_LIMIT // combinations
        placements = tuple(islice(_canonical_placements(quote, source, chunk), slots))
        if len(placements) == slots:
            return None
        if placements:
            groups.append(placements)
            combinations *= len(placements) + 1
    return groups


def _placement_pages(rows: list[_NumberedPage], placement: _Placement) -> frozenset[int] | None:
    pages: set[int] = set()
    for span in placement:
        covered = _covered_pages(rows, span)
        if covered is None:
            return None
        pages.update(covered)
    return frozenset(pages)


def _quote_pages_match(rows: list[_NumberedPage], groups: list[tuple[_Placement, ...]], shown: frozenset[int]) -> bool:
    choices = [
        (frozenset(), *(pages for placement in group if (pages := _placement_pages(rows, placement)) and pages <= shown))
        for group in groups
    ]
    return any(frozenset().union(*candidate) == shown for candidate in product(*choices))


@dataclass(frozen=True, slots=True)
class _RunWord:
    text: str = field(repr=False)
    bounds: _Span = field(repr=False)


def _run_words(text: str) -> list[_RunWord]:
    """Read casefolded words with their bounds in the original text."""
    clean, origins = _cut_markers(text)
    normalized = normalize("NFC", clean)
    starts = ends = origins
    if normalized != clean:
        # Each composed character consumes its decomposition's length in the common NFD text.
        offsets = [origins[i] for i, char in enumerate(clean) for _ in normalize("NFD", char)]
        starts, ends = [], []
        cursor = 0
        for char in normalized:
            starts.append(offsets[cursor])
            cursor += len(normalize("NFD", char))
            ends.append(offsets[cursor - 1])
    return [
        _RunWord(match[0].casefold(), (starts[match.start()], ends[match.end() - 1] + 1))
        for match in re.finditer(r"[^\W_]+", normalized)
    ]


def _held_lead(lead: str, before: str) -> tuple[str, ...] | None:
    """Require the lead's words to occur together before this citation."""
    words = tuple(word.text for word in _run_words(lead))
    if not words:
        return None
    prose = tuple(word.text for word in _run_words(before))
    return words if any(prose[i:i + len(words)] == words for i in range(len(prose) - len(words) + 1)) else None


def _evidence_chunk(passage: PassageInput | None, chunks: Mapping[str, ChunkFacts]) -> ChunkFacts | None:
    chunk = None if passage is None else chunks.get(passage.chunk_id)
    return None if chunk is None or passage is None or chunk.doc_id != passage.doc_id else chunk


def _quotation_owner(
    supplied: PlacedCitationInput, by_number: Mapping[str, PassageInput], chunks: Mapping[str, ChunkFacts],
    sources: Mapping[str, _FoldedQuotation],
) -> Literal["own", "other", "unplaced"]:
    """Replay which passage of the tag run takes each paired quotation: the first, in run order, holding it."""
    owner: Literal["own", "other", "unplaced"] = "other"
    for paired in supplied.paired:
        quote = _read_quotation(paired[1:-1], 0)
        # A later passage of the run can take the quotation too, leaving this mention to its runs.
        for number in supplied.run or (supplied.passage,):
            key = str(number)
            source, chunk = sources.get(key), _evidence_chunk(by_number.get(key), chunks)
            if source is not None and chunk is not None and next(_canonical_placements(quote, source, chunk), None):
                # The turn keys a quotation's ranges by its run and passage, so every mention of that passage takes them.
                if number == supplied.passage:
                    return "own"
                break
        else:
            owner = "unplaced"
    return owner


def _run_places(lead: Sequence[str], text: str, char_start: int) -> _Placement:
    """Collect every matching window in passage order, merging overlaps in canonical offsets."""
    width = PARAPHRASE_RUN_WORDS
    runs = {tuple(lead[i:i + width]) for i in range(len(lead) - width + 1)}
    if not runs:
        return ()
    words = _run_words(text)
    places: list[_Span] = []
    for i in range(len(words) - width + 1):
        if tuple(word.text for word in words[i:i + width]) not in runs:
            continue
        start = char_start + words[i].bounds[0]
        end = char_start + words[i + width - 1].bounds[1]
        if places and places[-1][1] >= start:
            start = places.pop()[0]
        places.append((start, end))
    return tuple(places)


def _pincite_location(
    ranges: tuple[_Span, ...], size: int, passage: PassageInput, chunk: ChunkFacts,
    paragraph_quotes: Mapping[_Span, _Quotation], verified: frozenset[_Span], source: _FoldedQuotation | None,
    lead: tuple[str, ...] | None, paraphrase_on: bool,
) -> Literal["off-page", "unlocated", "narrowed"] | None:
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
    choices = _quote_choices(paragraph_quotes.values(), source, chunk) if source is not None else []
    if choices is not None and any(_quote_pages_match(rows, choices, shown) for rows in schemes.values()):
        return None
    if lead:
        places = _run_places(lead, passage.text, chunk.char_start)
        if places and places[-1][1] <= chunk.char_end and any(
            _placement_pages(rows, places) == shown for rows in schemes.values()
        ):
            return "narrowed"
    # Under the run reading, a marker whose lead was not held could not be replayed.
    if paraphrase_on and lead is None:
        return "unlocated"
    return "unlocated" if choices is None or any(span not in verified for span in paragraph_quotes) else "off-page"


def _read_pincite(
    own: _Reference, passage: PassageInput | None, chunk: ChunkFacts | None,
    paragraph_quotes: Mapping[_Span, _Quotation], verified: frozenset[_Span], source: _FoldedQuotation | None,
    *, lead: tuple[str, ...] | None, paraphrase_on: bool,
) -> _Pincite:
    assert own.pages is not None
    ranges = _shown_ranges(own.pages)
    size = sum(end - start for start, end in ranges)
    opinion = None if chunk is None else chunk.opinion
    # A borrowed cite's pages are the sibling's, and the chunk's anchors number its own document.
    borrowed = opinion is not None and _borrows_citation(opinion)
    location = (
        "off-page" if passage is None or chunk is None or borrowed
        else _pincite_location(ranges, size, passage, chunk, paragraph_quotes, verified, source, lead, paraphrase_on)
    )
    codes: list[PinciteCode] = []
    if location == "off-page":
        codes.append("off-page")
    first = _first_page(own, opinion)
    if ranges and first is not None and ranges[0][0] < first:
        codes.append("before-first-page")
    return _Pincite(
        "pinned" if size == 1 else "ranged", tuple(codes),
        unlocated=location == "unlocated" and not codes, narrowed=location == "narrowed",
    )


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
    span, passage = (report.span, report.passage) if report is not None and report.paraphrase_pincite == "on" else (0, 0)
    narrowed = sum(mention.narrowed for mention in mentions)
    tallies = tuple(
        (name, value) for name, value in zip(
            ("pinned", "ranged", "unpinciteable_lines", "unlocated", "narrowed", "span", "passage"),
            (*shown, unlocated, narrowed, span, passage), strict=True,
        ) if value > 0
    )
    return RowReading(counted, tallies, tuple(codes))


def measure(
    answer: str, question: str, passages: Iterable[PassageInput], chunks: Mapping[str, ChunkFacts],
    *, report: ReportCounts | None = None, placed_citations: Iterable[PlacedCitationInput] = (),
) -> Reading:
    """Read an answer's citations and pages against its evidence and report."""

    text, unpinciteable_lines = _generator_text_and_lines(answer)
    by_number = {str(passage.number): passage for passage in passages}
    quotations = _quotations(text)
    sources = {
        number: _fold_passage(passage.text) for number, passage in by_number.items()
    } if quotations else {}
    verified = _verified_quotes(quotations, sources.values())
    scans, tag_literals = _UNFINISHED_TAG.subn(lambda match: " " * len(match[0]), text)
    paraphrase_on = report is not None and report.paraphrase_pincite == "on"
    unplaced: dict[str, dict[str, deque[PlacedCitationInput | None]]] = {}
    for citation in placed_citations:
        rendered = _INLINE_NOTICE.sub(" ", citation.text)
        group = unplaced.setdefault(str(citation.passage), {})
        group.setdefault(rendered, deque()).append(citation if paraphrase_on else None)
    located_citations: list[_LocatedCitation] = []
    markers = 0
    codes: dict[CitationCode, None] = {}
    owned: list[_Span] = []
    cited: dict[_Span, set[str]] = {}
    pincites: list[_Pincite] = []
    for window in _windows(scans, verified):
        markers += 1
        passage = by_number.get(window.number)
        chunk = None if passage is None else chunks.get(passage.chunk_id)
        if chunk is not None and passage is not None and chunk.doc_id != passage.doc_id:
            chunk = None
        opinion = None if chunk is None else chunk.opinion
        docket = _shown_docket(opinion)
        own = _own_cite(scans[window.start:window.marker[0]], docket)
        own_span = None
        if own is not None:
            own_span = (window.start + own.span[0], window.start + own.span[1])
            owned.append(own_span)
        lead = None
        if (candidates := unplaced.get(window.number)) and (placed := _take_placed_citation(text, window.marker, candidates)):
            span, supplied = placed
            # An own cite typed outside the rendered string divides nothing inside it.
            inside = own_span is not None and _contains(span, own_span)
            caption = None if opinion is None else _citation_facts(opinion)[1]
            located_citations.append(_LocatedCitation(span, own_span if inside else None, caption))
            if supplied is not None and supplied.lead is not None and inside:
                lead = _held_lead(supplied.lead, text[window.paragraph[0]:span[0]])
                if lead is not None:
                    owner = _quotation_owner(supplied, by_number, chunks, sources)
                    # A mention its quotation pairs with is pinned by the quotation, so no run reads it.
                    lead = () if owner == "own" else None if owner == "unplaced" else lead
        if own is not None and own.pages is not None:
            paragraph_quotes = {span: quote for span, quote in quotations.items() if _contains(window.paragraph, span)}
            pincites.append(_read_pincite(
                own, passage, chunk, paragraph_quotes, verified, sources.get(window.number),
                lead=lead, paraphrase_on=paraphrase_on,
            ))
        if passage is not None:
            cited.setdefault(window.paragraph, set()).add(window.number)
        if (code := _citation_code(passage, opinion, own, docket)) is not None:
            codes[code] = None

    findings, lawbooks_held = _fabrications(scans, question, by_number, quotations, verified, owned, cited, located_citations)
    shown = 0 if report is None else report.full + report.short
    citation_counted = markers > 0 or shown > 0
    fabrication_counted = bool(text)
    fabrication_codes: dict[FabricationCode, None] = {}
    fabrication_tallies: Counter[str] = Counter()
    finds: list[tuple[str, int]] = []
    for (shape_code, detector, form, place, near), count in findings.items():
        fabrication_codes[shape_code] = None
        label = f"{shape_code}.{detector}"
        fabrication_tallies[label] += count
        finds.append((f"{label}/{form}/{place}/{near}", count))
    if unplaced_count := sum(len(queue) for group in unplaced.values() for queue in group.values()):
        fabrication_tallies["citations_unplaced"] = unplaced_count
    if lawbooks_held:
        fabrication_tallies["lawbooks_held"] = lawbooks_held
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
            tallies=tuple(fabrication_tallies.items()),
            codes=tuple(fabrication_codes),
            finds=tuple(finds),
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
        if name == "fabrication":
            finds = [
                f"{case_id}={key} {count}"
                for case_id, row in rows if row.counted
                for key, count in sorted(row.finds or ())
            ]
            if finds:
                lines.append(f"fabrication finds: {' '.join(finds)}")
        if unlocated:
            lines.append(f"{label} unlocated: {' '.join(unlocated)}")
        if unread:
            lines.append(f"{label} unread: {' '.join(unread)}")

    tags = sum(reading.tag_literals for reading in cases.values())
    tag_cases = " ".join(case_id for case_id, reading in sorted(cases.items()) if reading.tag_literals)
    lines.append(f"tag literals: {tags}" + (f", ids {tag_cases}" if tag_cases else ""))
    return tuple(lines)
