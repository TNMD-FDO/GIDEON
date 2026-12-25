"""Read the headings of Legal answer lines and their opening ordinals."""

import re
from dataclasses import dataclass
from typing import Final, Literal

# exempt: a version; the rule it versions is E83's.
HEADING_RULE: Final = 1
HeadingShape = Literal["marks", "bold"]

_MARKS = re.compile(r"#{1,6} ")
_ORDINAL = re.compile(r"[0-9]+[.)](?= )")


@dataclass(frozen=True, slots=True)
class Heading:
    """A heading's shape and its opening number's span in line offsets."""

    shape: HeadingShape
    number_span: tuple[int, int] | None


def read_heading(line: str) -> Heading | None:
    """Read a closed physical line whose source tags occupy opaque positions."""

    leading = line.lstrip(" \t")
    offset = len(line) - len(leading)
    text = leading.rstrip()
    if any(mark in text for mark in ("\0", "\r", "\n")):
        return None
    shape: HeadingShape
    if marks := _MARKS.match(text):
        opening = marks.end()
        if not text[opening:].strip():
            return None
        shape = "marks"
    elif text.startswith(("**", "__")):
        opening = 2
        body, closing, tail = text[opening:].partition(text[:opening])
        if not closing or tail or not body.strip() or body.endswith((".", "!", "?", "…")):
            return None
        shape = "bold"
    else:
        return None
    ordinal = _ORDINAL.match(text, opening)
    span = (offset + ordinal.start(), offset + ordinal.end()) if ordinal is not None else None
    return Heading(shape, span)


def can_close_heading(line: str) -> bool:
    """Read whether an open line can still close as a heading."""

    text = line.lstrip(" \t")
    if any(mark in text for mark in ("\0", "\r", "\n")):
        return False
    if _MARKS.match(text):
        return True
    if text.startswith(("**", "__")):
        _, _, tail = text[2:].partition(text[:2])
        return not tail.strip()
    return False
