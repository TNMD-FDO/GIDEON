"""Resolve a separate opinion section's author using the court's recorded spellings."""

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Final

BASES: Final = frozenset({
    "written", "recorded", "surname", "no_author_line", "two_judges", "no_recorded_author", "unmatched", "ambiguous",
})


@dataclass(frozen=True, slots=True)
class SectionAuthorRow:
    """One section's resolved author and the basis for the result."""

    section_id: str
    author: str = field(repr=False)
    basis: str


def build_index(authors: Iterable[str]) -> dict[str, set[str]]:
    """Group the court's nonblank recorded spellings by their case-folded value."""
    index: dict[str, set[str]] = {}
    for author in authors:
        if author.strip():
            index.setdefault(author.casefold(), set()).add(author)
    return index


def is_cased(name: str) -> bool:
    """Check for a leading capital, a lowercase letter, and no adjacent capitals."""
    return (
        bool(name)
        and name[0].isupper()
        and any(character.islower() for character in name)
        and not any(left.isupper() and right.isupper() for left, right in pairwise(name))
    )


def resolve(
    author: str | None, author_basis: str | None, index: Mapping[str, Set[str]],
) -> tuple[str, str]:
    """Return the author to keep and its basis for a named section typed by row or line."""
    if not author:
        if author_basis in ("no_author_line", "two_judges", "no_recorded_author"):
            return "", author_basis
        raise ValueError("An empty section author requires a basis for the missing name.")
    if is_cased(author):
        return author, "written"

    spellings = index.get(author.casefold())
    basis = "recorded"
    if spellings is None:
        words = author.rsplit(maxsplit=1)
        if len(words) == 2:
            spellings = index.get(words[-1].casefold())
            basis = "surname"
    if not spellings:
        return "", "unmatched"

    cased = [spelling for spelling in spellings if is_cased(spelling)]
    if len(cased) == 1:
        return cased[0], basis
    return "", "ambiguous"
