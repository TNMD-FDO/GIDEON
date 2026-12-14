"""Citation findings shared by the image adapter, turn, and worker, and the fold."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from gideon.extraction.contract import ExactObject

CiteForm = Literal["full", "short", "id", "supra", "reference"]
CiteKind = Literal["case", "law", "journal", "unknown"]
CITE_FORMS: Final[tuple[CiteForm, ...]] = ("full", "short", "id", "supra", "reference")
CITE_KINDS: Final[tuple[CiteKind, ...]] = ("case", "law", "journal", "unknown")
EDGE_PATTERN_ID: Final = "eyecite/edges@1"

_MAX_PARENTHETICAL_LENGTH: Final = 256
# The library's pin cite stops before a page range with an en dash, a footnote, or a
# page list, so the parenthetical's owner is read past the turn's pin grammar too.
_PIN_NOTE: Final = r"nn?\.\s*[0-9]+(?:\s*[-–—]\s*[0-9]+)?"
_PIN_PAGE: Final = rf"(?:(?:\*|¶{{1,2}}\s*)?[0-9]+(?:\s*[-–—]\s*\*?[0-9]+)?(?:\s*&?\s*{_PIN_NOTE})?|{_PIN_NOTE})"
_PIN_TAIL: Final = re.compile(
    rf"\s*(?:,\s*)?(?:slip\s+op\.\s*)?(?:at\s+)?{_PIN_PAGE}(?:\s*(?:,|&|and)\s*{_PIN_PAGE})*",
    re.IGNORECASE,
)
_CLOSING_YEAR: Final = re.compile(r"\b([0-9]{4})\s*\Z")
_CLOSING_DATE: Final = re.compile(r"(?<!\S)([a-zA-Z]+\.?)\s+([0-9]{1,2}),\s*([0-9]{4})\s*\Z")
_MONTHS: Final = {
    name: number
    for number, names in enumerate((
        ("jan.", "january"),
        ("feb.", "february"),
        ("mar.", "march"),
        ("apr.", "april"),
        ("may",),
        ("june",),
        ("july",),
        ("aug.", "august"),
        ("sept.", "september"),
        ("oct.", "october"),
        ("nov.", "november"),
        ("dec.", "december"),
    ), 1)
    for name in names
}


@dataclass(frozen=True, slots=True)
class FoldedText:
    """The folded text and the typed offsets of its character boundaries."""

    text: str
    _offsets: tuple[int, ...]

    def __repr__(self) -> str:
        return f"FoldedText(folded_length={len(self.text)}, typed_length={self._offsets[-1]})"

    def typed_span(self, start: int, end: int) -> tuple[int, int]:
        """Map a nonempty half-open span to the original text."""

        if not 0 <= start < end <= len(self.text):
            raise ValueError("span outside folded text")
        return self._offsets[start], self._offsets[end]


def fold_whitespace(text: str) -> FoldedText:
    """Replace each whitespace run with one ASCII space and record its offsets."""

    characters: list[str] = []
    offsets: list[int] = []
    for offset, character in enumerate(text):
        if character.isspace():
            if characters and characters[-1] == " ":
                continue
            character = " "
        characters.append(character)
        offsets.append(offset)
    offsets.append(len(text))
    return FoldedText("".join(characters), tuple(offsets))


def _parenthetical_after(text: str, end: int) -> str | None:
    # The folded text can have at most one space before the opening.
    start = end + 1 if text.startswith(" ", end) else end
    if not text.startswith("(", start):
        return None
    depth = 1
    limit = min(len(text), start + _MAX_PARENTHETICAL_LENGTH + 2)
    for index in range(start + 1, limit):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:index]
    return None


def own_parentheticals(
    text: str, cites: Sequence[tuple[int, int, str | None]],
) -> tuple[str | None, ...]:
    """Read each cite's own parenthetical from folded text.

    Spans are in start order, include pin cites, and carry the corrected reporter.
    """

    owned: list[str | None] = [None] * len(cites)
    group_start = 0
    for index, (_, end, _) in enumerate(cites):
        next_start = cites[index + 1][0] if index + 1 < len(cites) else len(text)
        # A pin stops before the next cite, whose volume would otherwise read as a page.
        if end <= next_start and (pin := _PIN_TAIL.match(text, end, next_start)) is not None:
            end = pin.end()
        if index + 1 < len(cites) and end <= next_start and not text[end:next_start].strip(" ,"):
            continue
        parenthetical = _parenthetical_after(text, end)
        owned[index] = parenthetical
        if parenthetical is not None and group_start < index:
            reporters = {reporter for _, _, reporter in cites[group_start:index + 1]}
            if None not in reporters and len(reporters) == index + 1 - group_start:
                owned[group_start:index] = [parenthetical] * (index - group_start)
        group_start = index + 1
    return tuple(owned)


def stated_year(parenthetical: str | None, library_year: int | None) -> int | None:
    """Keep the library's year when the parenthetical closes with it."""

    if parenthetical is None or library_year is None or len(parenthetical) > _MAX_PARENTHETICAL_LENGTH:
        return None
    match = _CLOSING_YEAR.search(parenthetical)
    return library_year if match and int(match[1]) == library_year else None


def stated_date(parenthetical: str | None, year: int | None) -> date | None:
    """Read a calendar date ending the parenthetical with the stated year."""

    if parenthetical is None or year is None or len(parenthetical) > _MAX_PARENTHETICAL_LENGTH:
        return None
    match = _CLOSING_DATE.search(parenthetical)
    if not match or int(match[3]) != year:
        return None
    month = _MONTHS.get(match[1].lower())
    if month is None:
        return None
    try:
        return date(year, month, int(match[2]))
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class CaseCiteFacts:
    """Facts stated by a full case cite."""

    court: str | None = field(default=None, repr=False)
    year: int | None = field(default=None, repr=False)
    full_date: date | None = field(default=None, repr=False)
    volume: str | None = field(default=None, repr=False)
    reporter: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class CaseCiteExtraction:
    """The turn's case cites, their stated facts, and half-open citation name spans."""

    cites: tuple[tuple["ExactObject", str | None], ...] = field(repr=False)
    name_spans: tuple[tuple[int, int], ...]
    case_cite_facts: Mapping["ExactObject", CaseCiteFacts] = field(default_factory=dict, repr=False, hash=False)


@dataclass(frozen=True, slots=True)
class FoundCitation:
    """One eyecite span and the full citation, if any, that resolves it."""

    start: int
    end: int
    form: CiteForm
    kind: CiteKind
    resource: int | None
    volume: str | None
    reporter: str | None
    page: str | None
    reporter_cite: str | None
    pincite: str | None
