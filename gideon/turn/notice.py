"""Build Legal's fixed notices and the text that closes a searched answer.

The service composes this product text from fixed sentences, the pinned
generation's lockfile labels, and the court file's names, never from the
message or a model's output.
"""

import re
from collections.abc import Sequence
from datetime import date
from typing import Final, Literal, Protocol

_OPENING: Final = "Legal found nothing in GIDEON's corpus that supports an answer to this question."
_SEARCHED: Final = "Searched: {courts}, case law as of {case_law_date}."
_BOUND: Final = "This answer is built from the top-ranked passages and is not a complete list."
_EVERY_INSTANCE: Final = "A case missing from this answer is not evidence that no such case exists."
_THIN_SUPPORT: Final = (
    "Support for this answer is thin: Legal found few passages that met its bar. Treat it as a starting point."
)
_FOOTER: Final = (
    "Quotes and pincites verified against GIDEON's corpus text ({labels}). "
    "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
    "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
    "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
)
_OUT_OF_CORPUS_COURT: Final = "The court you named, {court}, is outside GIDEON's corpus."
_CLOSING: Final = "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here."
_EMPTY_RESULT_OPENING: Final = "Legal found no holding on this in GIDEON's corpus."
SEARCH_UNAVAILABLE: Final = "Legal's search is unavailable right now. Try again later."
EXISTENCE_SCOPE: Final = "Not finding a holding here is not evidence that none exists."
VERIFYING_PLACEHOLDER: Final = "[verifying…]"
REMOVAL_NOTICE: Final = "[A sentence has been removed. Legal could not confirm it against the passages it found.]"
# Follows a full-form citation showing a reporter cite with no computed page.
UNPINCITEABLE_LINE: Final = "(pincite unavailable — no page data for this text)"
NOTHING_SURVIVES_NOTICE: Final = (
    "Legal found passages on this question but could not give an answer it could match to them. "
    "The passages are included with this reply. Asking again or rewording the question may help."
)
# exempt: fixed frontend label text.
ANALYSIS_LABEL: Final = "[analysis]"

_MONTHS: Final = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)

_LOCKFILE_LABEL_PATTERN = r"corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}"
LOCKFILE_LABELS_PATTERN: Final = rf"{_LOCKFILE_LABEL_PATTERN}(?:, {_LOCKFILE_LABEL_PATTERN})*"
_DATE_PATTERN = rf"(?:{'|'.join(_MONTHS)}) (?:[1-9]|[12][0-9]|3[01]), [0-9]{{4}}"
_SEARCHED_PATTERN = (
    re.escape(_SEARCHED)
    .replace(re.escape("{courts}"), r"[^\r\n]+?")
    .replace(re.escape("{case_law_date}"), _DATE_PATTERN)
)
_CLOSING_SENTENCE_PATTERN = rf"(?:{re.escape(EXISTENCE_SCOPE)}|{re.escape(_EVERY_INSTANCE)})"
_BOUND_PATTERN = rf"{re.escape(_BOUND)}(?: {_CLOSING_SENTENCE_PATTERN})?"
REACH_PATTERN: Final = rf"(?:{_SEARCHED_PATTERN}(?: {_BOUND_PATTERN})?|{_BOUND_PATTERN})"
THIN_SUPPORT_PATTERN: Final = re.escape(_THIN_SUPPORT)
FOOTER_PATTERN: Final = re.escape(_FOOTER).replace(re.escape("{labels}"), LOCKFILE_LABELS_PATTERN)


class _SearchedCorpus(Protocol):
    @property
    def court_names(self) -> tuple[str, ...]: ...

    @property
    def case_law_date(self) -> str: ...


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
    if len(court_names) <= 2:
        courts = " and ".join(court_names)
    else:
        courts = ", ".join(court_names[:-1]) + f", and {court_names[-1]}"
    return _SEARCHED.format(courts=courts, case_law_date=render_case_law_date(case_law_date))


def closing_block(
    corpus: _SearchedCorpus, lockfiles: Sequence[str], *, checked_text: bool, support_level: str,
    closing_sentence: Literal["scope", "every_instance"] | None = None,
) -> str:
    """Build the closing paragraphs for the search and any displayed checked text."""

    searched = searched_sentence(corpus.court_names, corpus.case_law_date) if corpus.court_names else ""
    if not checked_text:
        return searched

    reach = [searched, _BOUND] if searched else [_BOUND]
    if closing_sentence == "scope":
        reach.append(EXISTENCE_SCOPE)
    elif closing_sentence == "every_instance":
        reach.append(_EVERY_INSTANCE)

    paragraphs = [_THIN_SUPPORT] if support_level == "thin" else []
    paragraphs.extend((" ".join(reach), _FOOTER.format(labels=", ".join(lockfiles))))
    return "\n\n".join(paragraphs)


def _search_paragraphs(corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str]) -> tuple[str, ...]:
    searched = (searched_sentence(corpus.court_names, corpus.case_law_date),) if corpus.court_names else ()
    return (
        *searched,
        *(_OUT_OF_CORPUS_COURT.format(court=court) for court in out_of_corpus_courts),
    )


def abstention_notice(corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str]) -> str:
    """Render the abstention with any searched and out-of-corpus courts."""

    return "\n\n".join((_OPENING, *_search_paragraphs(corpus, out_of_corpus_courts), _CLOSING))


def empty_result(corpus: _SearchedCorpus, out_of_corpus_courts: Sequence[str]) -> str:
    """Render an empty existence result with any searched and out-of-corpus courts."""

    return "\n\n".join((_EMPTY_RESULT_OPENING, *_search_paragraphs(corpus, out_of_corpus_courts), EXISTENCE_SCOPE))
