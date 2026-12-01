"""Supply fixed turn notices and build abstention and empty-result text.

The service composes this product text from fixed sentences, the pinned
generation's lockfile labels, and the court file's names, never from the
message or a model's output.
"""

from collections.abc import Sequence
from typing import Final

_OPENING: Final = "Legal found nothing in GIDEON's corpus that supports an answer to this question."
_SEARCHED: Final = "Searched: case law as of {labels}."
_OUT_OF_CORPUS_COURT: Final = "The court you named, {court}, is outside GIDEON's corpus."
_CLOSING: Final = "Rephrasing may help. A question about a source GIDEON does not hold cannot be answered here."
_EMPTY_RESULT_OPENING: Final = "Legal found no holding on this in GIDEON's corpus."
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


def _search_paragraphs(lockfiles: Sequence[str], out_of_corpus_courts: Sequence[str]) -> tuple[str, ...]:
    if not lockfiles:
        raise ValueError("at least one lockfile is required")

    return (
        _SEARCHED.format(labels=", ".join(lockfiles)),
        *(_OUT_OF_CORPUS_COURT.format(court=court) for court in out_of_corpus_courts),
    )


def abstention_notice(lockfiles: Sequence[str], out_of_corpus_courts: Sequence[str]) -> str:
    """Render the notice with the searched lockfile labels and supplied court names."""

    return "\n\n".join((_OPENING, *_search_paragraphs(lockfiles, out_of_corpus_courts), _CLOSING))


def empty_result(lockfiles: Sequence[str], out_of_corpus_courts: Sequence[str]) -> str:
    """Render an empty existence result with the searched labels and supplied court names."""

    return "\n\n".join((_EMPTY_RESULT_OPENING, *_search_paragraphs(lockfiles, out_of_corpus_courts), EXISTENCE_SCOPE))
