"""Read the reporter's capitalized family names against the recorded caption."""

import html
import re
from typing import Final

# Move this rule with any change to the reading. A moved rule reaches filled rows
# through a migration nulling opinions.caption_family_names for its courts.
CAPTION_NAMES_RULE: Final = 1

# exempt: the CAP parties element and page locators in staged headmatter.
_PARTIES: Final = re.compile(r"<parties(?=[\s/>])[^>]*?(?:/\s*>|>(.*?)</parties\s*>)", re.S | re.I)
_PAGE_MARK: Final = re.compile(r"<page-number(?=[\s/>])[^>]*?(?:/\s*>|>.*?</page-number\s*>)", re.S | re.I)
_TAG: Final = re.compile(r"<[^>]+>")
# exempt: the two spellings in the parties line and the recorded caption's spelling.
_LINE_VERSUS: Final = re.compile(r" v(?:s)?\. ")
_NAME_VERSUS: Final = " v. "
# exempt: the separators of first-named parties.
_PARTY_SEPARATOR: Final = re.compile(r"[,;]")
# exempt: a run of dotted initials, its last period stripped with the word's edge.
_INITIALS: Final = re.compile(r"(?:[^\W\d_]\.)+[^\W\d_]")
# exempt: the longest cased prefix before the capitals, in letters.
_PREFIX_MAX: Final = 3
# exempt: generational suffixes and the punctuation at a word's edges.
_SUFFIXES: Final = frozenset({"jr", "sr", "ii", "iii", "iv"})
_EDGE: Final = ".,;:()[]'\"’“”*"


def _in_capitals(letters: str) -> bool:
    if letters.isupper():
        return True
    return any(
        letters[0].isupper() and letters[1:size].islower() and len(letters) - size >= 2 and letters[size:].isupper()
        for size in range(2, _PREFIX_MAX + 1)
    )


def _word_kind(word: str) -> str:
    letters = "".join(mark for mark in word if mark.isalpha())
    if len(letters) < 2 or word.casefold() in _SUFFIXES or word.casefold() == "the":
        return "neutral"
    if _INITIALS.fullmatch(word):
        return "neutral"
    # A compound is in capitals whole or part by part, since a prefix can open any part.
    parts = ["".join(mark for mark in part if mark.isalpha()) for part in word.split("-")]
    if _in_capitals(letters) or all(part and _in_capitals(part) for part in parts):
        return "capitals"
    return "cased" if word[:1].isupper() else "neutral"


def _side_reading(line: str, name: str) -> str | None:
    words = [word.strip(_EDGE) for word in _PARTY_SEPARATOR.split(line, maxsplit=1)[0].split()]
    kinds = [_word_kind(word) for word in words]
    if "capitals" not in kinds or "cased" not in kinds:
        return None
    start = kinds.index("capitals")
    end = start + 1
    while end < len(kinds) and kinds[end] == "capitals":
        end += 1
    wanted = [word.casefold() for word in words[start:end]]
    recorded = [word.strip(_EDGE) for word in name.split()]
    folded = [word.casefold() for word in recorded]
    for start in range(len(folded) - len(wanted) + 1):
        if folded[start:start + len(wanted)] == wanted:
            found = recorded[start:start + len(wanted)]
            # A name the caption also writes in capitals has no other casing to show.
            return " ".join(found) if all(_word_kind(word) != "capitals" for word in found) else None
    return None


def read_cluster(headmatter: object, case_name: object) -> tuple[str | None, str | None] | None:
    """Return the two sides' readings, or none when neither side gives one."""

    if not isinstance(headmatter, str) or not isinstance(case_name, str):
        return None
    found = _PARTIES.search(headmatter)
    if found is None or found[1] is None:
        return None
    try:
        line = " ".join(html.unescape(_TAG.sub(" ", _PAGE_MARK.sub(" ", found[1]))).split())
    except ValueError:
        return None
    # Keep the boundary spaces so a leading or trailing versus exposes an empty side.
    sides = _LINE_VERSUS.split(f" {line} ", maxsplit=1)
    names = f" {' '.join(case_name.split())} ".split(_NAME_VERSUS, maxsplit=1)
    if len(sides) != 2 or len(names) != 2 or not all(side.strip() for side in (*sides, *names)):
        return None
    first = _side_reading(sides[0], names[0])
    second = _side_reading(sides[1], names[1])
    return (first, second) if first is not None or second is not None else None
