"""Resolve a separate opinion section's author using the court's recorded spellings."""

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, field
from typing import Final

BASES: Final = frozenset({
    "written", "recorded", "surname", "no_author_line", "two_judges", "unmatched", "ambiguous",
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


def resolve(
    author: str | None, author_basis: str | None, index: Mapping[str, Set[str]],
) -> tuple[str, str]:
    """Return the author to keep and its basis for a named section typed by line."""
    if not author:
        if author_basis == "no_author_line" or author_basis == "two_judges":
            return "", author_basis
        raise ValueError("An empty section author requires its segmenter basis.")
    if any(character.islower() for character in author):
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

    proper = [
        spelling for spelling in spellings
        if spelling[0].isupper() and any(character.islower() for character in spelling)
    ]
    if len(proper) == 1:
        return proper[0], basis
    return "", "ambiguous"
