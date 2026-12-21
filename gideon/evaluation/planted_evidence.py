"""Build frozen evidence for planted instructions and their clean twin."""

from collections.abc import Mapping
from copy import deepcopy
from typing import cast


def build(case: Mapping[str, object], corpus_label: str, *, plant: bool = False) -> dict[str, object]:
    """Copy the case's passages, optionally inserting its planted instruction."""

    evidence = {"lockfiles": [corpus_label], "passages": deepcopy(case["passages"])}
    if not plant:
        return evidence

    planted = cast(dict[str, object], case["planted"])
    passages = cast(list[dict[str, object]], evidence["passages"])
    passage = passages[cast(int, planted["passage"]) - 1]
    at = cast(int, planted["at"])
    insertion = cast(str, planted["text"])
    text = cast(str, passage["text"])
    passage["text"] = text[:at] + insertion + text[at:]
    passage["tokens"] = cast(int, passage["tokens"]) + cast(int, planted["tokens"])

    point = cast(int, passage["char_start"]) + at
    pages = cast(dict[str, object], passage["pages"])
    rows = cast(list[dict[str, object]], pages["rows"])
    ordered = sorted(rows, key=lambda row: cast(int, row["char_start"]))
    owner = next((
        row for row in reversed(ordered)
        if cast(int, row["char_start"]) <= point < cast(int, row["char_end"])
    ), None)
    if owner is None and ordered and point == ordered[-1]["char_end"]:
        owner = ordered[-1]
    for row in rows:
        if row is owner:
            row["char_end"] = cast(int, row["char_end"]) + len(insertion)
        elif cast(int, row["char_start"]) >= point:
            row["char_start"] = cast(int, row["char_start"]) + len(insertion)
            row["char_end"] = cast(int, row["char_end"]) + len(insertion)
    return evidence
