"""Build Legal's fixed notices and the text that closes a searched answer.

The service composes this product text from fixed sentences, the search word
bound, the pinned generation's lockfile labels, the court file's names, the
gate's removal reasons and counts, the statute sections read from the turn, and their
cited opinions' year. No other word comes from the message or a model's output.
The closing paragraphs are labelled parts, so a reader can show each apart from the answer.
The corpus notes close a checked answer that shows an authority or has a closing sentence.
"""

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final, Literal, Protocol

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
_CLOSING: Final = "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here."
_EMPTY_RESULT_OPENING: Final = "Legal found no holding on this in GIDEON's corpus."
SEARCH_UNAVAILABLE: Final = "Legal's search is unavailable right now. Try again later."
# exempt: a starting bound, the developer's ruling of 2026-12-27; the pinned frontend's longest label is 24 characters.
FORM_REQUEST_LIMIT: Final = 500
FORM_REQUEST_TOO_LONG: Final = (
    f"The requested change is too long. Shorten it to {FORM_REQUEST_LIMIT} characters, "
    "or send it as a new message."
)
_MESSAGE_TOO_LONG: Final = (
    "This message is too long for Legal to search. "
    "Legal searches GIDEON's corpus from a question of up to about {words:,} words. "
    "To ask about a case, name it or give its citation in your question."
)
EXISTENCE_SCOPE: Final = "Not finding a holding here is not evidence that none exists."
VERIFYING_PLACEHOLDER: Final = "[verifying…]"
REMOVAL_NOTICE: Final = "[A sentence has been removed. Legal could not confirm it against the passages it found.]"
# Leads an uploaded passage's citation and chip when its document shows no agreed name.
MATTER_DOCUMENT: Final = "Matter document"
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
FOOTER_PATTERN: Final = re.escape(_FOOTER).replace(re.escape("{labels}"), LOCKFILE_LABELS_PATTERN)
RETIRED_FOOTER_PATTERN: Final = re.escape(_RETIRED_FOOTER).replace(re.escape("{labels}"), LOCKFILE_LABELS_PATTERN)
_OUT_OF_CORPUS_COURT_PATTERN = re.escape(_OUT_OF_CORPUS_COURT).replace(re.escape("{court}"), r"[^\r\n]+")
FIXED_PARAGRAPH_PATTERN: Final = "|".join((
    THIN_SUPPORT_PATTERN,
    REACH_PATTERN,
    STATUTES_PATTERN,
    FOOTER_PATTERN,
    _OUT_OF_CORPUS_COURT_PATTERN,
    _OUT_OF_CORPUS_COURT_PATTERN + re.escape(f" {_SCOPE_REASON_ONE}"),
    re.escape(f"{_OUT_OF_CORPUS_COURTS} {_SCOPE_REASON_MANY}").replace(re.escape("{courts}"), _COURT_NAMES_PATTERN),
    re.escape(_SCOPE_HOLDINGS)
    .replace(re.escape("{courts}"), _COURT_NAMES_PATTERN)
    .replace(re.escape("{case_law_date}"), _DATE_PATTERN),
    re.escape(_SCOPE_CLOSING),
    *(re.escape(text) for text in (_OPENING, _CLOSING, _EMPTY_RESULT_OPENING, EXISTENCE_SCOPE, NOTHING_SURVIVES_NOTICE)),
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


@dataclass(frozen=True, slots=True)
class ClosingPart:
    """One labelled paragraph of an answer's close."""

    kind: Literal["refusal", "thin_support", "cut_short", "removals", "attachments", "reach", "statutes", "footer"]
    text: str = field(repr=False)
    counts: tuple[tuple[RemovalReason, int], ...] = ()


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
    attachments: ClosingPart | None = None,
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


def abstention_notice(
    corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str], *, overflow: OverflowCounts = _NO_OVERFLOW,
) -> str:
    """Render the abstention with the courts and any references skipped at the cap."""

    return "\n\n".join((_OPENING, *_search_paragraphs(corpus, out_of_corpus_courts, overflow), _CLOSING))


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
) -> str:
    """Render an empty existence result with the courts and references skipped at the cap."""

    return "\n\n".join((_EMPTY_RESULT_OPENING, *_search_paragraphs(corpus, out_of_corpus_courts, overflow), EXISTENCE_SCOPE))
