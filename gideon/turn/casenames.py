"""Read two-party case names from a message and match the record's names."""

import re
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Final

CASE_NAME_PATTERN_ID: Final = "case-name/parties@1"
CASE_NAME_MAX_CASES: Final = 5  # E95
CASE_NAME_MAX_NAMES: Final = 10  # E95

_SEPARATORS = frozenset({"v.", "v", "vs."})
_CONNECTIVES = frozenset({"of", "the", "and", "for", "ex", "rel", "&"})
_SUFFIXES = frozenset({
    "inc.", "corp.", "co.", "ltd.", "llc", "l.p.", "llp", "n.a.", "p.c.", "jr.", "sr.",
    "inc", "corp", "co", "ltd", "lp", "na", "pc", "jr", "sr",
})
# Dotted initials, words (including internal apostrophes and hyphens), then
# individual punctuation. Ordinary terminal periods delimit sentences.
_TOKEN = re.compile(r"(?:[^\W\d_]\.)+[^\W\d_]?(?![^\W_])|[^\W_]+(?:['’\-][^\W_]+)*\.?|[^\s]")
_INITIALS = re.compile(r"(?:[^\W\d_]\.)+[^\W\d_]?")
_NEXT_CHARACTER = re.compile(r"\s*(\S?)")
# Abbreviations that stand inside a name and never end a sentence.
_INNER_ABBREVIATIONS = frozenset({"st.", "rel."})
_RECORDED_SEPARATOR = re.compile(r"(?<=\s)(?:v\.?|vs\.?)(?=\s)")


@dataclass(frozen=True, slots=True)
class CaseNameForm:
    """One typed span and the verbatim text on each side of its separator."""

    start: int
    end: int
    left: str = field(repr=False)
    right: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CaseNameOccurrence:
    """The longer form first, followed by the shorter form where applicable."""

    forms: tuple[CaseNameForm, ...]


@dataclass(frozen=True, slots=True)
class CaseName:
    """Occurrences of one distinct name, in message order."""

    occurrences: tuple[CaseNameOccurrence, ...]


@dataclass(frozen=True, slots=True)
class _Token:
    text: str = field(repr=False)
    start: int
    end: int
    opening: bool
    separator: bool = False
    # A dotted suffix or initials before a capital may end the sentence, so a second side stops after it.
    may_end: bool = False

    @property
    def name_word(self) -> bool:
        return self.text[0].isupper() and not self.separator


def _tokens(message: str) -> list[_Token]:
    tokens: list[_Token] = []
    opening = True
    for match in _TOKEN.finditer(message):
        word = match[0]
        start, end = match.span()
        separator = (
            word in _SEPARATORS and start > 0 and end < len(message)
            and message[start - 1].isspace() and message[end].isspace()
        )
        dotted = word.endswith(".") and len(word) > 1 and not separator
        next_character = _NEXT_CHARACTER.match(message, end)
        followed_by_lower = next_character is not None and next_character[1].islower()
        # A period in an initial, a party suffix, or an inner abbreviation belongs to the word, and so
        # does one followed by a lower-case word, as in an abbreviated party's name.
        kept = word.lower() in _SUFFIXES or _INITIALS.fullmatch(word) is not None
        sentence_end = dotted and not kept and word.lower() not in _INNER_ABBREVIATIONS and not followed_by_lower
        # A lone initial is a party's middle initial, never a sentence's end.
        may_end = dotted and kept and not followed_by_lower and len(word) > 2
        if sentence_end:
            word = word[:-1]
            end -= 1
        possessive = word.lower().endswith(("'s", "’s"))
        if possessive:
            word = word[:-2]
            end -= 2
        tokens.append(_Token(word, start, end, opening, separator, may_end))
        if word[0].isalnum():
            opening = False
        if possessive:
            tokens.append(_Token(message[end:end + 2], end, end + 2, False))
        if sentence_end:
            tokens.append(_Token(".", match.end() - 1, match.end(), False))
        if sentence_end or may_end or word in {".", "?", "!"}:
            opening = True
    return tokens


def _name_parts(tokens: list[_Token]) -> list[bool]:
    """Mark name words and any intervening connectors, numbers or suffix commas."""
    parts = [token.name_word for token in tokens]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.text == ",":
            parts[index] = (
                index > 0 and index + 1 < len(tokens) and tokens[index - 1].name_word
                and tokens[index + 1].name_word and tokens[index + 1].text.lower() in _SUFFIXES
            )
        elif token.text.removesuffix(".") in _CONNECTIVES or token.text.isdigit():
            start = index
            while index + 1 < len(tokens) and (
                tokens[index + 1].text.removesuffix(".") in _CONNECTIVES or tokens[index + 1].text.isdigit()
            ):
                index += 1
            if start > 0 and index + 1 < len(tokens) and tokens[start - 1].name_word and tokens[index + 1].name_word:
                parts[start:index + 1] = [True] * (index + 1 - start)
        index += 1
    return parts


@dataclass(slots=True)
class _Sides:
    start: int
    separator: int
    end: int  # exclusive token index
    ambiguous: bool = False


def _sides(tokens: list[_Token]) -> list[_Sides]:
    parts = _name_parts(tokens)
    sides: list[_Sides] = []
    for index, token in enumerate(tokens):
        if not token.separator:
            continue
        start, end = index, index + 1
        while start > 0 and parts[start - 1]:
            start -= 1
        while end < len(tokens) and parts[end]:
            end += 1
            if tokens[end - 1].may_end:
                break
        sides.append(_Sides(start, index, end))

    # Punctuation already splits the runs. Where two separators still share
    # a run, an 'and' must divide it or both names are ambiguous.
    for previous, current in pairwise(sides):
        if previous.end <= current.start:
            continue
        divider = next((i for i in range(current.start, previous.end) if tokens[i].text == "and"), None)
        if divider is None:
            previous.ambiguous = current.ambiguous = True
        else:
            previous.end = divider
            current.start = divider + 1
            while previous.end > previous.separator + 1 and not tokens[previous.end - 1].name_word:
                previous.end -= 1
            while current.start < current.separator and not tokens[current.start].name_word:
                current.start += 1
    return sides


def read_names(message: str) -> tuple[CaseName, ...]:
    """Read up to the distinct-name bound, keeping every accepted occurrence."""
    tokens = _tokens(message)
    names: dict[str, list[CaseNameOccurrence]] = {}
    for sides in _sides(tokens):
        start, separator, end = sides.start, sides.separator, sides.end
        if sides.ambiguous or start >= separator or end <= separator + 1:
            continue
        first, last = tokens[start], tokens[end - 1]
        key = " ".join(message[first.start:last.end].casefold().split())
        if key not in names and len(names) == CASE_NAME_MAX_NAMES:
            continue
        left_end = tokens[separator - 1].end
        right = message[tokens[separator + 1].start:last.end]
        forms = [CaseNameForm(first.start, last.end, message[first.start:left_end], right)]
        if first.opening and start + 1 < separator:
            # The shorter form starts at the next name word, past any connective or suffix comma.
            shorter = start + 1
            while not tokens[shorter].name_word:
                shorter += 1
            offset = tokens[shorter].start
            forms.append(CaseNameForm(offset, last.end, message[offset:left_end], right))
        names.setdefault(key, []).append(CaseNameOccurrence(tuple(forms)))
    return tuple(CaseName(tuple(occurrences)) for occurrences in names.values())


def _words(text: str) -> list[str]:
    return "".join(char if char.isalnum() else " " for char in text.lower()).split()


def _ordered(typed: str, recorded: str) -> bool:
    words = _words(typed)
    remaining = iter(_words(recorded))
    return bool(words) and all(word in remaining for word in words)


def matches(form: CaseNameForm, recorded_name: str) -> bool:
    """Match each typed side's ordered words against its recorded side."""
    separator = _RECORDED_SEPARATOR.search(recorded_name)
    return separator is not None and (
        _ordered(form.left, recorded_name[:separator.start()])
        and _ordered(form.right, recorded_name[separator.end():])
    )
