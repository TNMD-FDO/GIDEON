"""Derive the latest later copy of a passage within one duplicate cluster.

A later copy belongs to a different document of the same court and docket,
with a strictly later exact decided date. Both dates must be exact. Prefer
the greatest date, then the lowest document id and chunk ordinal.

The evaluation's report_readings.py applies the same docket clause. Two
dockets match when both contain digits and either their digits are equal or
they share a docket number. Keep every digit in order and drop every other
character for the digits comparison. A docket number is a run of digits joined
by one or more ASCII hyphens, compared as written. A bare run of digits never
counts as a docket number.

Each row uses a direct match, with no reporter cite condition, date bound, or
chain of matches.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Final

DOCKET_NON_DIGITS: Final = r"[^0-9]"
DOCKET_NUMBER: Final = r"[0-9]+(?:-+[0-9]+)+"


@dataclass(frozen=True, slots=True)
class Member:
    """A chunk and the opinion facts used to select its later copy."""

    chunk_id: str
    doc_id: str
    ordinal: int
    court: str
    docket: str | None = field(repr=False)
    decided_date: date
    decided_date_is_approximate: bool
    precedential: str


@dataclass(frozen=True, slots=True)
class LaterCopy:
    """A cluster member's chunk id and the facts of its latest later copy."""

    chunk_id: str
    later_chunk_id: str
    later_precedential: str


def docket_digits(docket: str | None) -> str:
    """Keep the docket's digits in order."""

    return re.sub(DOCKET_NON_DIGITS, "", docket or "")


def docket_numbers(docket: str | None) -> frozenset[str]:
    """Read the distinct hyphenated docket numbers as written."""

    return frozenset(re.findall(DOCKET_NUMBER, docket or ""))


def same_docket(left: str | None, right: str | None) -> bool:
    """Whether two digit-bearing dockets match by digits or a shared number."""

    left_digits = docket_digits(left)
    right_digits = docket_digits(right)
    return bool(left_digits and right_digits) and (
        left_digits == right_digits or not docket_numbers(left).isdisjoint(docket_numbers(right))
    )


def _latest_first(member: Member) -> tuple[int, str, int]:
    return -member.decided_date.toordinal(), member.doc_id, member.ordinal


def later_copies(members: Iterable[Member]) -> tuple[LaterCopy, ...]:
    """Return one row per member with a directly matching later copy."""

    by_docket: dict[tuple[str, str], dict[str, Member]] = {}
    rows: list[LaterCopy] = []
    for member in sorted(members, key=_latest_first):
        if member.decided_date_is_approximate:
            continue
        digits = docket_digits(member.docket)
        if not digits:
            continue
        latest = None
        # Number keys contain a hyphen, so they cannot collide with digits keys.
        for value in (digits, *docket_numbers(member.docket)):
            copies = by_docket.setdefault((member.court, value), {})
            for doc_id, candidate in copies.items():
                if doc_id != member.doc_id:
                    if latest is None or _latest_first(candidate) < _latest_first(latest):
                        latest = candidate
                    break
            # Keep the best two distinct documents in order so each lookup can
            # exclude its own document without scanning the members of a docket.
            if len(copies) < 2:
                copies.setdefault(member.doc_id, member)
        if latest is not None and latest.decided_date > member.decided_date:
            rows.append(LaterCopy(member.chunk_id, latest.chunk_id, latest.precedential))
    return tuple(rows)
