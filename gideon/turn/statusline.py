"""Render fixed status lines for the research turn's phases."""

from collections.abc import Sequence
from typing import Final

_PIECE_SEPARATOR: Final = " · "
_LIST_SEPARATOR: Final = ", "
_SEARCHED: Final = "Searched {labels}"
_LIMITED_TO: Final = "limited to {names}"
_OUTSIDE_CORPUS: Final = "{name} is outside the corpus"
_REFERENCE_NOT_FOUND: Final = "{count} reference not found"
_REFERENCES_NOT_FOUND: Final = "{count} references not found"
_REFERENCE_NOT_SEARCHED: Final = "{count} reference not searched"
_REFERENCES_NOT_SEARCHED: Final = "{count} references not searched"
_REFERENCE_LEFT_OUT: Final = "{count} reference left out for length"
_REFERENCES_LEFT_OUT: Final = "{count} references left out for length"
_FALLBACK: Final = "search plan failed, searched as written"
_PASSAGE: Final = "{count} passage"
_PASSAGES: Final = "{count} passages"
_CITED_CASE: Final = "{count} from cases cited earlier"
_CARRIED: Final = "{count} from the last answer"
_NO_PASSAGE: Final = "no passage met the bar"
_SCOPE_EMPTIED: Final = "not answered from other courts"
_BUDGET_EMPTIED: Final = "the passages found were too long to use"
_GENERATE: Final = "Writing the answer from {passages}"
_REWRITE_SENTENCE: Final = "Rewriting {count} sentence Legal could not confirm"
_REWRITE_SENTENCES: Final = "Rewriting {count} sentences Legal could not confirm"


def _counted(count: int, singular: str, plural: str) -> str:
    if count < 0:
        raise ValueError("negative status line count")
    return (singular if count == 1 else plural).format(count=count)


def retrieve(
    *, lockfiles: Sequence[str], named_courts: Sequence[str], out_of_corpus_courts: Sequence[str],
    out_of_corpus_object_count: int, fallback: bool, passage_count: int, cited_case_count: int, carried_count: int,
    budget_emptied: bool, scope_emptied: bool, not_searched_count: int, unseated_count: int,
) -> str:
    """Render the searched snapshots, filters, misses, and selected passage count."""

    if not lockfiles:
        raise ValueError("at least one lockfile label is required")
    if any(not name.strip() for name in (*lockfiles, *named_courts, *out_of_corpus_courts)):
        raise ValueError("empty status line name")
    if unseated_count < 0 or carried_count < 0 or cited_case_count < 0:
        raise ValueError("negative status line count")
    if cited_case_count and not passage_count:
        raise ValueError("cited-case passages require a positive passage count")
    if carried_count and not passage_count:
        raise ValueError("carried passages require a positive passage count")
    if scope_emptied and passage_count:
        raise ValueError("scope-emptied status line requires zero passages")
    if scope_emptied and not out_of_corpus_courts:
        raise ValueError("scope-emptied status line requires an out-of-corpus court")

    pieces = [_SEARCHED.format(labels=_LIST_SEPARATOR.join(lockfiles))]
    if named_courts:
        pieces.append(_LIMITED_TO.format(names=_LIST_SEPARATOR.join(dict.fromkeys(named_courts))))
    pieces.extend(_OUTSIDE_CORPUS.format(name=name) for name in dict.fromkeys(out_of_corpus_courts))
    if out_of_corpus_object_count:
        pieces.append(_counted(out_of_corpus_object_count, _REFERENCE_NOT_FOUND, _REFERENCES_NOT_FOUND))
    if not_searched_count:
        pieces.append(_counted(not_searched_count, _REFERENCE_NOT_SEARCHED, _REFERENCES_NOT_SEARCHED))
    if passage_count and unseated_count:
        pieces.append(_counted(unseated_count, _REFERENCE_LEFT_OUT, _REFERENCES_LEFT_OUT))
    if fallback:
        pieces.append(_FALLBACK)
    if passage_count:
        pieces.append(_counted(passage_count, _PASSAGE, _PASSAGES))
        if cited_case_count:
            pieces.append(_CITED_CASE.format(count=cited_case_count))
        if carried_count:
            pieces.append(_CARRIED.format(count=carried_count))
    elif scope_emptied:
        pieces.append(_SCOPE_EMPTIED)
    else:
        pieces.append(_BUDGET_EMPTIED if budget_emptied else _NO_PASSAGE)
    return _PIECE_SEPARATOR.join(pieces)


def generate(count: int) -> str:
    """Render the answer generation line from the number of selected passages."""

    return _GENERATE.format(passages=_counted(count, _PASSAGE, _PASSAGES))


def repair(count: int) -> str:
    """Render the repair line from the number of sentences sent for rewriting."""

    return _counted(count, _REWRITE_SENTENCE, _REWRITE_SENTENCES)
