"""Citation findings shared by the image adapter, turn, and worker, and the fold."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from gideon.extraction.contract import ExactObject

CiteForm = Literal["full", "short", "id", "supra", "reference"]
CiteKind = Literal["case", "law", "journal", "unknown"]
CITE_FORMS: Final[tuple[CiteForm, ...]] = ("full", "short", "id", "supra", "reference")
CITE_KINDS: Final[tuple[CiteKind, ...]] = ("case", "law", "journal", "unknown")
EDGE_PATTERN_ID: Final = "eyecite/edges@1"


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


@dataclass(frozen=True, slots=True)
class CaseCiteExtraction:
    """The turn's case cites and half-open citation name spans in start order."""

    cites: tuple[tuple["ExactObject", str | None], ...] = field(repr=False)
    name_spans: tuple[tuple[int, int], ...]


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
