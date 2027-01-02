"""Build Legal's fixed notices and the text that closes a searched answer.

The service composes this product text from fixed sentences, the search word
bound, the pinned generation's lockfile labels, the court file's names, the
gate's removal reasons and counts, validated references, the statute sections and their
cited opinions' year. No other word comes from the message or a model's output.
The closing paragraphs are labelled parts, so a reader can show each apart from the answer.
The corpus notes close a checked answer that shows an authority or has a closing sentence.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final, Literal, Protocol, TypedDict

_OPENING: Final = "Legal found nothing in GIDEON's corpus that supports an answer to this question."
_SEARCHED: Final = "Searched: {courts}, case law as of {case_law_date}."
_PAST_CAP_ONE_SEARCHED: Final = (
    "Legal searched for the first reference in your question by name and not the {past_cap} after it."
)
_PAST_CAP_MANY_SEARCHED: Final = (
    "Legal searched for the first {searched} different references in your question by name and not the {past_cap} after them."
)
_UNSEATED: Final = "Legal found passages for {references} in your question that were too long to include."
_BOUND: Final = "This answer is built from the top-ranked passages and is not a complete list."
_EVERY_INSTANCE: Final = "A case missing from this answer is not evidence that no such case exists."
_THIN_SUPPORT: Final = (
    "Support for this answer is thin: Legal found few passages that met its bar. Treat it as a starting point."
)
_CUT_SHORT: Final = (
    "This answer reached Legal's length limit and was cut short. A narrower question may get a complete answer."
)
_STATUTE_SECTION: Final = "{title} U.S.C. § {section}"
_STATUTES_OTHERS: Final = "others"
_STATUTES_OPENING: Final = (
    "Legal holds no statutes. Congress may have changed {sections} since the opinions cited here were decided."
)
_STATUTES_YEAR_ONE: Final = "The newest of them that cites it is from {year}."
_STATUTES_YEAR_MANY: Final = "The newest of them that cites any of them is from {year}."
_STATUTES_CHECK_ONE: Final = "Check the statute's text before you rely on this answer."
_STATUTES_CHECK_MANY: Final = "Check each statute's text before you rely on this answer."
# exempt: display bound for the statute notice.
STATUTE_SECTION_CAP: Final = 3
# exempt: display bound for failed matter document names.
MATTER_FAILED_NAME_CAP: Final = 5
# exempt: display bound for the looked-for paragraph.
LOOKED_FOR_CAP: Final = 5
_LOOKED_FOR: Final = "Looked for: {items}."
_NOT_FOUND: Final = "Not found in GIDEON's corpus: {items}."
_NOT_FOUND_SCOPED: Final = "Not found in the courts searched: {items}."
_NOT_SEARCHED: Final = "Recognized and not searched by name: {items}."
_NONE_RECOGNIZED: Final = (
    "Legal recognized no case citation, statute, rule, or docket number in your question and searched by its words."
)
# Keyed by object type, or by rule set where one type has several forms.
REFERENCE_FORMS: Final[dict[str, str]] = {
    "statute": _STATUTE_SECTION,
    "guideline": "U.S.S.G. § {id}",
    "Crim": "Fed. R. Crim. P. {number}",
    "Civil": "Fed. R. Civ. P. {number}",
    "App": "Fed. R. App. P. {number}",
    "Evid": "Fed. R. Evid. {number}",
    "regulation": "{title} C.F.R. § {regulation}",
    "2254": "Rule {number} of the Rules Governing Section 2254 Cases",
    "2255": "Rule {number} of the Rules Governing Section 2255 Proceedings",
    "scotus_rule": "Sup. Ct. R. {integer}",
    "case_cite": "{cite}",
}
_KIND_PHRASES: Final = {
    "case_cite": ("a case citation", "{count} case citations"),
    "case_name": ("a case named by its parties", "{count} cases named by their parties"),
    "docket": ("a docket number", "{count} docket numbers"),
    "bare_section": ("a section number with no title", "{count} section numbers with no title"),
    "bare_rule": ("a rule number with no rule set", "{count} rule numbers with no rule set"),
    "state_code": ("a state code section", "{count} state code sections"),
    "appendix_statute": ("a statute in a title's appendix", "{count} statutes in a title's appendix"),
}
_FOOTER: Final = (
    "Quotes and pincites verified against GIDEON's corpus text ({labels}). "
    "GIDEON does not check whether a source supports the proposition it is cited for, "
    "whether a passage states the court's holding, or whether contrary authority exists. "
    "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
    "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
    "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
)
# Stored chats and kept answers files still hold the footer from v0.4.13 to v0.5.9.
_RETIRED_FOOTER: Final = (
    "Quotes and pincites verified against GIDEON's corpus text ({labels}). "
    "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
    "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
    "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
)
_OUT_OF_CORPUS_COURT: Final = "The court you named, {court}, is outside GIDEON's corpus."
_OUT_OF_CORPUS_COURTS: Final = "The courts you named, {courts}, are outside GIDEON's corpus."
_SCOPE_REASON_ONE: Final = "Legal does not answer a question about that court from other courts' case law."
_SCOPE_REASON_MANY: Final = "Legal does not answer a question about those courts from other courts' case law."
_SCOPE_HOLDINGS: Final = "GIDEON holds: {courts}, case law as of {case_law_date}."
_SCOPE_CLOSING: Final = "To search what GIDEON holds, ask the question again without naming a court."
_SUGGEST_NOT_FOUND: Final = (
    "Legal found no match for a reference in your question. "
    "Check how it is typed, or ask about the point of law without it."
)
_SUGGEST_NOT_FOUND_MANY: Final = (
    "Legal found no match for some references in your question. "
    "Check how each is typed, or ask about the point of law without them."
)
_SUGGEST_NOT_FOUND_ALL: Final = (
    "Legal found no match for any of the references it looked for. "
    "Check how each is typed, or ask about the point of law without them."
)
_SUGGEST_NAMED_COURT: Final = (
    "Your question named a court, so Legal searched only the courts listed above. "
    "To search every court GIDEON holds, ask again without naming a court."
)
_SUGGEST_PAST_CAP: Final = (
    "To have Legal search for the references beyond its search limit, ask about them in a separate question."
)
_SUGGEST_PLAIN: Final = "Asking the question in different words may find passages."
_SUGGEST_NONE_RECOGNIZED: Final = (
    f"{_SUGGEST_PLAIN} To have Legal search for a case, statute, or rule by name, "
    "give its citation or its section or rule number."
)
_KEPT_SENTENCE: Final = "A question about a source GIDEON does not hold cannot be answered here."
_EMPTY_RESULT_OPENING: Final = "Legal found no holding on this in GIDEON's corpus."
FAILED_TURN: Final = "The answer could not be completed. Try again in a minute."
BUSY: Final = "Too many questions are running at once. Try again in a minute."
SIGN_IN: Final = "The sign-in could not be confirmed. Sign in again."
SEARCH_UNAVAILABLE: Final = "Search is unavailable right now. Try again later."
# exempt: a starting bound, the developer's ruling of 2026-12-27; the pinned frontend's longest label is 24 characters.
FORM_REQUEST_LIMIT: Final = 500
FORM_REQUEST_TOO_LONG: Final = (
    f"The requested change is too long. Shorten it to {FORM_REQUEST_LIMIT} characters, "
    "or send it as a new message."
)
_MESSAGE_TOO_LONG: Final = "This message is too long to search. Keep it under about {words:,} words, or name the case."
EXISTENCE_SCOPE: Final = "Not finding a holding here is not evidence that none exists."
VERIFYING_PLACEHOLDER: Final = "[verifying…]"
REMOVAL_NOTICE: Final = "[A sentence has been removed. Legal could not confirm it against the passages it found.]"
# Leads an uploaded passage's citation and chip when its document shows no agreed name.
MATTER_DOCUMENT: Final = "Matter document"
MATTER_FAILURE_PHRASES: Final[dict[str, str]] = {
    "media": "an audio or video file",
    "case-file": "a phone extraction report",
    "database": "a database file",
    "disk-image": "a disk image",
    "program": "a program or a system file",
    "encrypted": "encrypted",
    "empty": "nothing in it to read",
    "zeros": "only zero bytes",
    "unlisted": "a type of file not read in this release",
    "undecodable": "not readable as text",
    "unparseable": "could not be read",
    "damaged": "damaged",
    "split": "one part of a split archive",
    "members": "more files than one archive may hold",
    "pages": "more pages than one file may hold",
    **dict.fromkeys(
        ("memory", "cpu", "wall", "written", "scratch", "processes", "nesting"), "too large or too complex to read",
    ),
    "deadline": "not ready in time, send it again",
    "interrupted": "interrupted, send it again",
    "room": "no room for more files right now",
    "path": "its path inside the archive cannot be shown",
    "archive-nesting": "an archive inside too many others to open",
    "ratio": "it expands too far for its size",
    "too-large": "larger than accepted",
    "unsupported": "stored in a way that is not read",
    "withdrawn": "withdrawn",
}
# A matter passage's asserted citations: a case not held, a shared cite, no coordinate, a document never read.
ASSERTED_NOT_HELD: Final = "GIDEON does not hold this case."
ASSERTED_SEVERAL_HELD: Final = "GIDEON holds more than one case at this citation and cannot tell which is meant."
ASSERTED_NO_COORDINATE: Final = "GIDEON cannot tell which case this citation means."
ASSERTED_UNREAD: Final = "The citations in this document were not read."
# Follows a full-form citation showing a reporter cite with no computed page.
UNPINCITEABLE_LINE: Final = "(pincite unavailable — no page data for this text)"
NOTHING_SURVIVES_NOTICE: Final = (
    "Legal found passages on this question but could not give an answer it could match to them. "
    "The passages are included with this reply. Asking again or rewording the question may help."
)
# exempt: fixed frontend label text.
ANALYSIS_LABEL: Final = "[analysis]"

RemovalReason = Literal[
    "cited_without_passage", "case_without_passage", "figure_without_passage", "quote_without_passage",
    "source_not_found", "quote_not_in_passage", "detail_not_in_question", "citation_written_out",
    "case_only_mentioned", "figure_not_in_passage", "web_address_written", "leaned_on_removed",
]
LEANED_ON_REMOVED: Final[RemovalReason] = "leaned_on_removed"

_REMOVAL_PHRASES: Final[dict[RemovalReason, str]] = {
    "cited_without_passage": "cited a case without pointing to a passage it found",
    "case_without_passage": "named a case without pointing to a passage it found",
    "figure_without_passage": "gave a date or number without pointing to a passage it found",
    "quote_without_passage": "quoted words without pointing to the passage they came from",
    "source_not_found": "pointed to a source Legal did not find",
    "quote_not_in_passage": "quoted words that are not in the passage it cited",
    "detail_not_in_question": "stated a detail that is not in your question",
    "citation_written_out": "wrote out a citation itself instead of pointing to a passage",
    "case_only_mentioned": "named a case that the cited opinion only mentions",
    "figure_not_in_passage": "gave a date or number that is not in the passage it cited",
    "web_address_written": "gave a web address that is not in your question or in a passage it quoted",
    LEANED_ON_REMOVED: "depended on a sentence Legal removed",
}

_REMOVAL_REASONS: Final[dict[tuple[str, str | None], RemovalReason]] = {
    ("analysis_rule", "citation"): "cited_without_passage",
    ("analysis_rule", "case"): "case_without_passage",
    ("analysis_rule", "figure"): "figure_without_passage",
    ("analysis_rule", "quotation"): "quote_without_passage",
    ("tag_resolution", None): "source_not_found",
    ("quote_verbatim", None): "quote_not_in_passage",
    ("user_fact", None): "detail_not_in_question",
    ("free_citation", None): "citation_written_out",
    ("nested_citation", None): "case_only_mentioned",
    ("details", None): "figure_not_in_passage",
    ("web_link", None): "web_address_written",
}

_MONTHS: Final = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _join_names(names: Sequence[str]) -> str:
    if len(names) <= 2:
        return " and ".join(names)
    return ", ".join(names[:-1]) + f", and {names[-1]}"


_LOCKFILE_LABEL_PATTERN = r"corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}"
LOCKFILE_LABELS_PATTERN: Final = rf"{_LOCKFILE_LABEL_PATTERN}(?:, {_LOCKFILE_LABEL_PATTERN})*"
_DATE_PATTERN = rf"(?:{'|'.join(_MONTHS)}) (?:[1-9]|[12][0-9]|3[01]), [0-9]{{4}}"
_COURT_NAMES_PATTERN = r"[^\r\n]+?"
SEARCHED_PATTERN: Final = (
    re.escape(_SEARCHED)
    .replace(re.escape("{courts}"), _COURT_NAMES_PATTERN)
    .replace(re.escape("{case_law_date}"), _DATE_PATTERN)
)
_CLOSING_SENTENCE_PATTERN = rf"(?:{re.escape(EXISTENCE_SCOPE)}|{re.escape(_EVERY_INSTANCE)})"
_BOUND_PATTERN = rf"{re.escape(_BOUND)}(?: {_CLOSING_SENTENCE_PATTERN})?"
_PLURAL_COUNT_PATTERN = r"(?:[2-9]|[1-9][0-9]+)"
_PAST_CAP_PATTERN = "(?:" + "|".join(
    re.escape(template)
    .replace(re.escape("{searched}"), _PLURAL_COUNT_PATTERN)
    .replace(re.escape("{past_cap}"), rf"(?:one|{_PLURAL_COUNT_PATTERN})")
    for template in (_PAST_CAP_ONE_SEARCHED, _PAST_CAP_MANY_SEARCHED)
) + ")"
_UNSEATED_PATTERN = re.escape(_UNSEATED).replace(
    re.escape("{references}"), rf"(?:one reference|{_PLURAL_COUNT_PATTERN} references)",
)
_REACH_SENTENCE_PATTERNS = (SEARCHED_PATTERN, _PAST_CAP_PATTERN, _UNSEATED_PATTERN, _BOUND_PATTERN)
# Require a first sentence, then allow only the sentences that can follow it.
REACH_PATTERN: Final = "(?:" + "|".join(
    first + "".join(rf"(?: {later})?" for later in _REACH_SENTENCE_PATTERNS[index + 1:])
    for index, first in enumerate(_REACH_SENTENCE_PATTERNS)
) + ")"
THIN_SUPPORT_PATTERN: Final = re.escape(_THIN_SUPPORT)
_STATUTE_TITLE_PATTERN = r"[0-9]{1,3}"
# Match the extraction grammar's case-insensitive letters and either range dash.
_STATUTE_ATOM_PATTERN = r"[0-9]{1,6}(?i:[a-z]{0,2})"
_STATUTE_NUMBER_PATTERN = rf"{_STATUTE_ATOM_PATTERN}(?:[-–]{_STATUTE_ATOM_PATTERN})?"
_STATUTE_SECTION_PATTERN = (
    re.escape(_STATUTE_SECTION)
    .replace(re.escape("{title}"), _STATUTE_TITLE_PATTERN)
    .replace(re.escape("{section}"), _STATUTE_NUMBER_PATTERN)
)
_STATUTES_MANY_PATTERN = "(?:" + "|".join((
    *(_join_names((_STATUTE_SECTION_PATTERN,) * count) for count in range(2, STATUTE_SECTION_CAP + 1)),
    _join_names((*(_STATUTE_SECTION_PATTERN,) * STATUTE_SECTION_CAP, re.escape(_STATUTES_OTHERS))),
)) + ")"
_STATUTES_YEAR_PATTERN = r"(?!0000)[0-9]{4}"
STATUTES_PATTERN: Final = "(?:" + "|".join(
    re.escape(_STATUTES_OPENING).replace(re.escape("{sections}"), sections)
    + rf"(?: {re.escape(year).replace(re.escape('{year}'), _STATUTES_YEAR_PATTERN)})?"
    + " " + re.escape(check)
    for sections, year, check in (
        (_STATUTE_SECTION_PATTERN, _STATUTES_YEAR_ONE, _STATUTES_CHECK_ONE),
        (_STATUTES_MANY_PATTERN, _STATUTES_YEAR_MANY, _STATUTES_CHECK_MANY),
    )
) + ")"
_FORM_FIELDS = {
    "title": _STATUTE_TITLE_PATTERN,
    "section": _STATUTE_NUMBER_PATTERN,
    "id": r"[0-9][A-Z][0-9]{1,3}\.[0-9]{1,3}",
    "number": r"[0-9]{1,4}(?:\.[0-9]{1,2})?",
    "integer": r"[0-9]{1,4}",
    "regulation": r"[0-9]{1,6}\.[0-9]{1,6}(?:(?i:[a-z]{1,2})(?:[-–][0-9]{1,6})?)?",
    # Bound the reporter and admit only single spaces between its words.
    "cite": r"[0-9]+ [A-Za-z0-9.'](?: ?[A-Za-z0-9.']){0,39} [0-9]+",
}


def _form_pattern(template: str) -> str:
    pattern = re.escape(template)
    for name, value in _FORM_FIELDS.items():
        pattern = pattern.replace(re.escape("{" + name + "}"), value)
    return pattern


_FORM_PATTERNS = {name: _form_pattern(template) for name, template in REFERENCE_FORMS.items()}
_KIND_PATTERNS = {
    kind: rf"(?:{re.escape(one)}|{re.escape(many).replace(re.escape('{count}'), _PLURAL_COUNT_PATTERN)})"
    for kind, (one, many) in _KIND_PHRASES.items()
}
_ITEM_PATTERN = "(?:" + "|".join((
    *_FORM_PATTERNS.values(), *(pattern for kind, pattern in _KIND_PATTERNS.items() if kind != "state_code"),
)) + ")"
_ITEMS_PATTERN = "(?:" + "|".join((
    *(_join_names((_ITEM_PATTERN,) * count) for count in range(1, LOOKED_FOR_CAP + 1)),
    _join_names((*(_ITEM_PATTERN,) * LOOKED_FOR_CAP, re.escape(_STATUTES_OTHERS))),
)) + ")"
_LOOKED_FOR_SENTENCE = re.escape(_LOOKED_FOR).replace(re.escape("{items}"), _ITEMS_PATTERN)
_NOT_FOUND_SENTENCE = "(?:" + "|".join(
    re.escape(template).replace(re.escape("{items}"), _ITEMS_PATTERN)
    for template in (_NOT_FOUND, _NOT_FOUND_SCOPED)
) + ")"
_NOT_SEARCHED_SENTENCE = re.escape(_NOT_SEARCHED).replace(re.escape("{items}"), _KIND_PATTERNS["state_code"])
LOOKED_FOR_PATTERN: Final = (
    rf"(?:{_LOOKED_FOR_SENTENCE}(?: {_NOT_FOUND_SENTENCE})?(?: {_NOT_SEARCHED_SENTENCE})?"
    rf"|{_NOT_SEARCHED_SENTENCE}|{re.escape(_NONE_RECOGNIZED)})"
)
# A miss needs a recognized reference. The plain suggestion stands alone.
_SUGGESTION_PATTERN = "(?:" + "|".join(
    re.escape(first) + "".join(rf"(?: {re.escape(later)})?" for later in following)
    for first, following in (
        (_SUGGEST_NOT_FOUND, (_SUGGEST_NAMED_COURT, _SUGGEST_PAST_CAP)),
        (_SUGGEST_NOT_FOUND_ALL, (_SUGGEST_NAMED_COURT, _SUGGEST_PAST_CAP)),
        (_SUGGEST_NOT_FOUND_MANY, (_SUGGEST_NAMED_COURT, _SUGGEST_PAST_CAP)),
        (_SUGGEST_NAMED_COURT, (_SUGGEST_PAST_CAP, _SUGGEST_NONE_RECOGNIZED)),
        (_SUGGEST_PAST_CAP, (_SUGGEST_NONE_RECOGNIZED,)),
        (_SUGGEST_NONE_RECOGNIZED, ()),
        (_SUGGEST_PLAIN, ()),
    )
) + ")"
_ABSTENTION_CLOSE_PATTERN = rf"{_SUGGESTION_PATTERN} {re.escape(_KEPT_SENTENCE)}"
FOOTER_PATTERN: Final = re.escape(_FOOTER).replace(re.escape("{labels}"), LOCKFILE_LABELS_PATTERN)
RETIRED_FOOTER_PATTERN: Final = re.escape(_RETIRED_FOOTER).replace(re.escape("{labels}"), LOCKFILE_LABELS_PATTERN)
_OUT_OF_CORPUS_COURT_PATTERN = re.escape(_OUT_OF_CORPUS_COURT).replace(re.escape("{court}"), r"[^\r\n]+")
FIXED_PARAGRAPH_PATTERN: Final = "|".join((
    THIN_SUPPORT_PATTERN,
    REACH_PATTERN,
    STATUTES_PATTERN,
    LOOKED_FOR_PATTERN,
    FOOTER_PATTERN,
    _OUT_OF_CORPUS_COURT_PATTERN,
    _OUT_OF_CORPUS_COURT_PATTERN + re.escape(f" {_SCOPE_REASON_ONE}"),
    re.escape(f"{_OUT_OF_CORPUS_COURTS} {_SCOPE_REASON_MANY}").replace(re.escape("{courts}"), _COURT_NAMES_PATTERN),
    re.escape(_SCOPE_HOLDINGS)
    .replace(re.escape("{courts}"), _COURT_NAMES_PATTERN)
    .replace(re.escape("{case_law_date}"), _DATE_PATTERN),
    re.escape(_SCOPE_CLOSING),
    _ABSTENTION_CLOSE_PATTERN,
    *(re.escape(text) for text in (_OPENING, _EMPTY_RESULT_OPENING, EXISTENCE_SCOPE, NOTHING_SURVIVES_NOTICE)),
))


class _SearchedCorpus(Protocol):
    @property
    def court_names(self) -> tuple[str, ...]: ...

    @property
    def case_law_date(self) -> str: ...


@dataclass(frozen=True, slots=True)
class OverflowCounts:
    """Distinct references searched, skipped at the cap, or left without evidence by the budget."""

    searched: int = 0
    past_cap: int = 0
    unseated: int = 0


_NO_OVERFLOW: Final = OverflowCounts()


@dataclass(frozen=True, slots=True)
class LookedForItem:
    """A validated reference form or a counted kind of reference."""

    form: str
    text: str | None = field(default=None, repr=False)
    count: int = 1

    def __post_init__(self) -> None:
        if type(self.count) is not int or self.count < 1:
            raise ValueError("invalid reference count")
        if self.text is None:
            if self.form not in _KIND_PHRASES:
                raise ValueError("invalid reference kind")
        elif (
            self.count != 1 or self.form not in _FORM_PATTERNS
            or not isinstance(self.text, str) or not re.fullmatch(_FORM_PATTERNS[self.form], self.text)
        ):
            raise ValueError("invalid reference form")

    def render(self) -> str:
        """Display a validated form or the kind in its singular or plural phrase."""

        if self.text is not None:
            return self.text
        one, many = _KIND_PHRASES[self.form]
        return one if self.count == 1 else many.format(count=self.count)


@dataclass(frozen=True, slots=True)
class LookedForFacts:
    """The question's own references, with each list in message order."""

    recognized: bool
    items: tuple[LookedForItem, ...] = ()
    others: bool = False
    not_found: tuple[LookedForItem, ...] = ()
    not_found_others: bool = False
    every_missed: bool = False
    not_searched: tuple[LookedForItem, ...] = ()
    scoped: bool = False

    def __post_init__(self) -> None:
        for items, others in ((self.items, self.others), (self.not_found, self.not_found_others)):
            if len(items) > LOOKED_FOR_CAP or (others and len(items) != LOOKED_FOR_CAP):
                raise ValueError("invalid reference list length")
            if any(item.form == "state_code" for item in items):
                raise ValueError("state code sections have no search")
        if self.not_found and not self.items:
            raise ValueError("a missing reference requires a search")
        same_lists = bool(self.not_found) and self.not_found == self.items and self.not_found_others == self.others
        if (self.every_missed and not same_lists) or (same_lists and not self.others and not self.every_missed):
            raise ValueError("invalid every-missed reading")
        if any(item.text is not None or item.form != "state_code" for item in self.not_searched):
            raise ValueError("invalid unsearched kind")
        if len(self.not_searched) > 1:
            raise ValueError("unsearched kinds must be counted together")
        if not self.recognized and (self.items or self.not_searched):
            raise ValueError("items require a recognized reference")


@dataclass(frozen=True, slots=True)
class StatuteSection:
    """A United States Code title and section as displayed."""

    title: str
    section: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.title, str) or not re.fullmatch(_STATUTE_TITLE_PATTERN, self.title)
            or not isinstance(self.section, str) or not re.fullmatch(_STATUTE_NUMBER_PATTERN, self.section)
        ):
            raise ValueError("invalid statute title or section")


@dataclass(frozen=True, slots=True)
class StatuteFacts:
    """Sections in display order and the newest standing year of their cited opinions."""

    sections: tuple[StatuteSection, ...]
    others: bool = False
    year: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.sections) <= STATUTE_SECTION_CAP:
            raise ValueError("invalid number of statute sections")
        if self.others and len(self.sections) != STATUTE_SECTION_CAP:
            raise ValueError("other statutes require a full list")
        if self.year is not None and (type(self.year) is not int or not date.min.year <= self.year <= date.max.year):
            raise ValueError("invalid statute opinion year")


class FailedDocument(TypedDict):
    name: str
    container: bool
    reasons: dict[str, int]


class _MatterDocuments(TypedDict):
    counts: dict[str, int]
    failed: list[FailedDocument]
    failed_more: dict[str, int]


@dataclass(frozen=True, slots=True)
class ClosingPart:
    """One labelled paragraph of an answer's close."""

    kind: Literal[
        "refusal", "thin_support", "cut_short", "removals", "attachments", "matter_documents", "reach", "statutes", "footer",
    ]
    text: str = field(repr=False)
    counts: tuple[tuple[RemovalReason, int], ...] = ()
    matter_documents: _MatterDocuments | None = field(default=None, repr=False)


def removal_reason(check: str, reason: str) -> RemovalReason:
    """Map a gate failure to its reader-facing reason word."""

    word = _REMOVAL_REASONS.get((check, reason)) or _REMOVAL_REASONS.get((check, None))
    if word is None:
        raise ValueError("unknown removal reason")
    return word


class _AttachmentCounts(Protocol):
    @property
    def preparing(self) -> int: ...

    @property
    def unconfirmed(self) -> int: ...

    @property
    def failed(self) -> int: ...

    @property
    def unmapped(self) -> int: ...

    @property
    def no_room(self) -> int: ...


def attachment_part(counts: _AttachmentCounts) -> ClosingPart | None:
    """Group unreadable files together because a missing file and a denied read look alike."""
    sentences = []
    if counts.preparing:
        sentences.append(
            "1 attached file is still being prepared and was not searched for this answer. Ask again in a moment."
            if counts.preparing == 1 else
            f"{counts.preparing} attached files are still being prepared and were not searched for this answer. "
            "Ask again in a moment."
        )
    unreadable = counts.unconfirmed + counts.failed + counts.unmapped
    if unreadable:
        sentences.append(
            "1 attached file could not be read and was not searched." if unreadable == 1 else
            f"{unreadable} attached files could not be read and were not searched."
        )
    if counts.no_room:
        sentences.append(
            "1 attached file was not searched because GIDEON has no room for more files right now. Ask your CSA to free room."
            if counts.no_room == 1 else
            f"{counts.no_room} attached files were not searched because GIDEON has no room for more files right now. "
            "Ask your CSA to free room."
        )
    return ClosingPart("attachments", " ".join(sentences)) if sentences else None


class _MatterCounts(Protocol):
    def provenance(self) -> dict[str, int]: ...


class _FailedEntry(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def container(self) -> bool: ...

    @property
    def reasons(self) -> Mapping[str, int]: ...


class _MatterGroup(Protocol):
    @property
    def counts(self) -> _MatterCounts: ...

    @property
    def failed(self) -> Sequence[_FailedEntry]: ...

    @property
    def failed_more(self) -> Mapping[str, int]: ...


def _failure_summary(reasons: Mapping[str, int]) -> str:
    ordered = sorted(reasons, key=lambda reason: (-reasons[reason], reason))
    return ", ".join(f"{reasons[word]} {MATTER_FAILURE_PHRASES[word]}" for word in ordered)


def _failed_document(entry: FailedDocument) -> str:
    name = entry["name"]
    reasons = entry["reasons"]
    if not entry["container"]:
        return f"{name} ({MATTER_FAILURE_PHRASES[next(iter(reasons))]})"
    files = sum(reasons.values())
    noun = "file" if files == 1 else "files"
    return f"{name}: {files} {noun} inside not read ({_failure_summary(reasons)})"


def matter_documents_part(group: _MatterGroup | None) -> ClosingPart | None:
    """Describe the distinct documents held across the turn's named matters."""
    if group is None:
        return None
    counts = group.counts.provenance()
    ready, total, processing = counts["ready"], counts["total"], counts["processing"]
    noun = "document" if total == 1 else "documents"
    opening = f"{ready} of {total} matter {noun} ready" if total else "No matter document is ready"
    if processing:
        opening += f" · {processing} processing"
    sentences = [opening + "."]
    if not ready:
        sentences.append("No matter document was searched for this answer.")
    elif processing == 1:
        sentences.append("The document still processing was not searched for this answer.")
    elif processing:
        sentences.append("The documents still processing were not searched for this answer.")

    listed = [
        FailedDocument(name=entry.name, container=entry.container, reasons=dict(entry.reasons))
        for entry in group.failed[:MATTER_FAILED_NAME_CAP]
    ]
    more = Counter(group.failed_more)
    for entry in group.failed[MATTER_FAILED_NAME_CAP:]:
        more.update(entry.reasons)
    failed = counts["failed"]
    if failed:
        entries = [_failed_document(item) for item in listed]
        if more:
            entries.append(f"and {sum(more.values())} more ({_failure_summary(more)})")
        subject = "1 matter document could not be read and was" if failed == 1 else (
            f"{failed} matter documents could not be read and were"
        )
        sentences.append(f"{subject} not searched: {'; '.join(entries)}.")
    return ClosingPart(
        "matter_documents", " ".join(sentences),
        matter_documents={"counts": counts, "failed": listed, "failed_more": dict(more)},
    )


def _removals_part(reasons: Sequence[RemovalReason]) -> ClosingPart:
    counts = Counter(reasons)
    ordered = tuple((word, counts[word]) for word in _REMOVAL_PHRASES if word in counts)
    total = len(reasons)
    if len(ordered) == 1:
        (word, _), = ordered
        phrase = _REMOVAL_PHRASES[word]
        if total == 1:
            text = f"Legal removed one of its own sentences because it {phrase}."
        else:
            text = f"Legal removed {total} of its own sentences because each {phrase}."
    else:
        summary = "; ".join(f"{count} {_REMOVAL_PHRASES[word]}" for word, count in ordered)
        text = f"Legal removed {total} of its own sentences: {summary}."
    return ClosingPart("removals", text, ordered)


def render_case_law_date(iso_date: str) -> str:
    """Spell out a case-law snapshot date in the notice's fixed English form."""

    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        raise ValueError("invalid case law date") from None
    return f"{_MONTHS[parsed.month - 1]} {parsed.day}, {parsed.year:04d}"


def searched_sentence(court_names: Sequence[str], case_law_date: str) -> str:
    """Name the courts searched in display order and the date of their case law."""

    if not court_names:
        raise ValueError("at least one searched court is required")
    return _SEARCHED.format(courts=_join_names(court_names), case_law_date=render_case_law_date(case_law_date))


def _past_cap_sentence(overflow: OverflowCounts) -> str:
    if not overflow.past_cap:
        return ""
    template = _PAST_CAP_ONE_SEARCHED if overflow.searched == 1 else _PAST_CAP_MANY_SEARCHED
    return template.format(searched=overflow.searched, past_cap="one" if overflow.past_cap == 1 else overflow.past_cap)


def _unseated_sentence(overflow: OverflowCounts) -> str:
    if not overflow.unseated:
        return ""
    references = "one reference" if overflow.unseated == 1 else f"{overflow.unseated} references"
    return _UNSEATED.format(references=references)


def statutes_notice(facts: StatuteFacts) -> str:
    """Name the collected sections and advise checking their text."""

    sections = [_STATUTE_SECTION.format(title=section.title, section=section.section) for section in facts.sections]
    if facts.others:
        sections.append(_STATUTES_OTHERS)
    sentences = [_STATUTES_OPENING.format(sections=_join_names(sections))]
    plural = len(sections) > 1
    if facts.year is not None:
        template = _STATUTES_YEAR_MANY if plural else _STATUTES_YEAR_ONE
        sentences.append(template.format(year=f"{facts.year:04d}"))
    sentences.append(_STATUTES_CHECK_MANY if plural else _STATUTES_CHECK_ONE)
    return " ".join(sentences)


def closing_block(
    corpus: _SearchedCorpus, lockfiles: Sequence[str], *, checked_text: bool, cited_text: bool, support_level: str,
    closing_sentence: Literal["scope", "every_instance"] | None = None, overflow: OverflowCounts = _NO_OVERFLOW,
    statutes: StatuteFacts | None = None,
) -> str:
    """Build the closing paragraphs for the search and any displayed checked text."""

    return "\n\n".join(part.text for part in closing_parts(
        corpus, lockfiles, checked_text=checked_text, cited_text=cited_text, support_level=support_level,
        closing_sentence=closing_sentence, overflow=overflow, statutes=statutes,
    ))


def closing_parts(
    corpus: _SearchedCorpus, lockfiles: Sequence[str], *, checked_text: bool, cited_text: bool, support_level: str,
    closing_sentence: Literal["scope", "every_instance"] | None = None, refusal: str | None = None,
    truncated: bool = False, removal_reasons: Sequence[RemovalReason] = (),
    attachments: ClosingPart | None = None, matter_documents: ClosingPart | None = None,
    overflow: OverflowCounts = _NO_OVERFLOW, statutes: StatuteFacts | None = None,
) -> tuple[ClosingPart, ...]:
    """Label the closing paragraphs in display order."""

    if cited_text and not checked_text:
        raise ValueError("cited text requires checked text")
    if statutes is not None and not cited_text:
        raise ValueError("statutes require cited text")

    carries_notes = checked_text and (cited_text or closing_sentence is not None)
    parts = [ClosingPart("refusal", refusal)] if refusal is not None else []
    if carries_notes and support_level == "thin":
        parts.append(ClosingPart("thin_support", _THIN_SUPPORT))
    if truncated:
        parts.append(ClosingPart("cut_short", _CUT_SHORT))
    if removal_reasons:
        parts.append(_removals_part(removal_reasons))
    if attachments is not None:
        parts.append(attachments)
    if matter_documents is not None:
        parts.append(matter_documents)
    searched = ""
    if corpus.court_names and (carries_notes or not checked_text):
        searched = searched_sentence(corpus.court_names, corpus.case_law_date)
    reach = list(filter(None, (searched, _past_cap_sentence(overflow), _unseated_sentence(overflow))))
    if not carries_notes:
        if reach:
            parts.append(ClosingPart("reach", " ".join(reach)))
        return tuple(parts)

    reach.append(_BOUND)
    if closing_sentence == "scope":
        reach.append(EXISTENCE_SCOPE)
    elif closing_sentence == "every_instance":
        reach.append(_EVERY_INSTANCE)

    parts.append(ClosingPart("reach", " ".join(reach)))
    if statutes is not None:
        parts.append(ClosingPart("statutes", statutes_notice(statutes)))
    parts.append(ClosingPart("footer", _FOOTER.format(labels=", ".join(lockfiles))))
    return tuple(parts)


def _search_paragraphs(
    corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str], overflow: OverflowCounts,
) -> tuple[str, ...]:
    searched = (searched_sentence(corpus.court_names, corpus.case_law_date),) if corpus.court_names else ()
    past_cap = _past_cap_sentence(overflow)
    return (
        *searched,
        *(_OUT_OF_CORPUS_COURT.format(court=court) for court in out_of_corpus_courts),
        *((past_cap,) if past_cap else ()),
    )


def message_too_long(bound_words: int) -> str:
    """Render the search-window refusal with its approximate bound in words."""

    if type(bound_words) is not int or bound_words <= 0:
        raise ValueError("the word bound must be a positive integer")
    return _MESSAGE_TOO_LONG.format(words=bound_words)


def _reference_list(items: Sequence[LookedForItem], others: bool = False) -> str:
    names = [item.render() for item in items]
    if others:
        names.append(_STATUTES_OTHERS)
    return _join_names(names)


def looked_for_paragraph(facts: LookedForFacts) -> str:
    """Describe the searches and misses, leaving past-cap references to the overflow sentence."""

    if not facts.recognized:
        return _NONE_RECOGNIZED
    sentences = []
    if facts.items:
        sentences.append(_LOOKED_FOR.format(items=_reference_list(facts.items, facts.others)))
    if facts.not_found:
        template = _NOT_FOUND_SCOPED if facts.scoped else _NOT_FOUND
        sentences.append(template.format(items=_reference_list(facts.not_found, facts.not_found_others)))
    if facts.not_searched:
        sentences.append(_NOT_SEARCHED.format(items=_reference_list(facts.not_searched)))
    return " ".join(sentences)


def _abstention_close(facts: LookedForFacts | None, past_cap: int) -> str:
    """Give each applicable suggestion in order and keep the corpus limit last."""

    suggestions = []
    if facts is not None:
        if facts.not_found:
            several = facts.not_found_others or sum(item.count for item in facts.not_found) > 1
            if several and facts.every_missed:
                suggestions.append(_SUGGEST_NOT_FOUND_ALL)
            else:
                suggestions.append(_SUGGEST_NOT_FOUND_MANY if several else _SUGGEST_NOT_FOUND)
        if facts.scoped:
            suggestions.append(_SUGGEST_NAMED_COURT)
        if past_cap > 0:
            suggestions.append(_SUGGEST_PAST_CAP)
        if not facts.recognized:
            suggestions.append(_SUGGEST_NONE_RECOGNIZED)
    if not suggestions:
        suggestions.append(_SUGGEST_PLAIN)
    return " ".join((*suggestions, _KEPT_SENTENCE))


def _search_notice(
    corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str], *, opening: str, close: str,
    overflow: OverflowCounts, facts: LookedForFacts | None,
) -> str:
    paragraphs = [opening]
    if facts is not None and (paragraph := looked_for_paragraph(facts)):
        paragraphs.append(paragraph)
    paragraphs.extend(_search_paragraphs(corpus, out_of_corpus_courts, overflow))
    paragraphs.append(close)
    return "\n\n".join(paragraphs)


def abstention_notice(
    corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str], *, overflow: OverflowCounts = _NO_OVERFLOW,
    facts: LookedForFacts | None = None,
) -> str:
    """Render the abstention with the supplied references and search details."""

    return _search_notice(
        corpus, out_of_corpus_courts, opening=_OPENING, close=_abstention_close(facts, overflow.past_cap),
        overflow=overflow, facts=facts,
    )


def scope_notice(corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str]) -> str:
    """Explain a scope abstention and list the pinned corpus's holdings."""

    if not out_of_corpus_courts:
        raise ValueError("at least one out-of-corpus court is required")
    if not corpus.court_names:
        raise ValueError("at least one installed court is required")

    if len(out_of_corpus_courts) == 1:
        reason = f"{_OUT_OF_CORPUS_COURT.format(court=out_of_corpus_courts[0])} {_SCOPE_REASON_ONE}"
    else:
        named = _join_names(out_of_corpus_courts)
        reason = f"{_OUT_OF_CORPUS_COURTS.format(courts=named)} {_SCOPE_REASON_MANY}"
    holdings = _SCOPE_HOLDINGS.format(
        courts=_join_names(corpus.court_names), case_law_date=render_case_law_date(corpus.case_law_date),
    )
    return "\n\n".join((reason, holdings, _SCOPE_CLOSING))


def empty_result(
    corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str], *, overflow: OverflowCounts = _NO_OVERFLOW,
    facts: LookedForFacts | None = None,
) -> str:
    """Render an empty existence result with the supplied references and search details."""

    return _search_notice(
        corpus, out_of_corpus_courts, opening=_EMPTY_RESULT_OPENING, close=EXISTENCE_SCOPE,
        overflow=overflow, facts=facts,
    )
