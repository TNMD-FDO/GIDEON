"""Read whether a Legal answer's sentence leans on the sentence before it."""

import re
from typing import Final, Literal, get_args

# exempt: a version; the rule it versions is E59's.
LEAN_RULE: Final = 1
LeanShape = Literal["restatement", "list_item", "ordinal"]
LEAN_SHAPES: Final = get_args(LeanShape)

_LIST_MARKER = re.compile(r"(?:(?P<bullet>[-*+•])|(?P<number>[0-9]+)[.)]|\((?P<parenthesized>[0-9]+|[A-Za-z])\)) ")
_WORD_OPENER = re.compile(
    r"""[\s"'“‘(\[{*_]*"""
    r"(?:(?P<ordinal>(?P<first>first)|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)(?:ly)?,"
    r"|(?:in other words|that is|put differently|put another way|stated differently),|i\.e\.[, ])",
    re.IGNORECASE,
)


def _indented(leading: str) -> bool:
    """Check the indentation on the opener's own line."""

    start = max(leading.rfind("\n"), leading.rfind("\r")) + 1
    return leading.startswith(("  ", "\t", " \t"), start)


class LeanReader:
    """Read each sentence in order, keeping only the preceding sentence's structural facts."""

    def __init__(self) -> None:
        self._has_previous = False
        self._previous_was_item = False
        self._previous_line_in_list = False

    def read(self, text: str, *, opens_line: bool, opens_paragraph: bool) -> LeanShape | None:
        """Return the lean shape for a sentence whose source tags are opaque."""

        opener = text.lstrip()
        marker = _LIST_MARKER.match(opener) if opens_line else None
        words = _WORD_OPENER.match(opener) if marker is None else None
        ordinal = words is not None and words["ordinal"] is not None
        has_previous = self._has_previous
        after_item = self._previous_was_item
        after_list = self._previous_line_in_list
        self._has_previous = True
        self._previous_was_item = marker is not None or ordinal
        if opens_line:
            self._previous_line_in_list = marker is not None or (
                after_list and (not opens_paragraph or _indented(text[:len(text) - len(opener)]))
            )

        if not has_previous:
            return None
        if marker is not None:
            if marker["bullet"] is not None:
                first = not after_list
            else:
                label = marker["number"] or marker["parenthesized"]
                first = label.lower() == "a" or label.lstrip("0") == "1"
            return "list_item" if first or after_item else None
        if words is None:
            return None
        if ordinal:
            return "ordinal" if words["first"] is not None or after_item else None
        return "restatement"
