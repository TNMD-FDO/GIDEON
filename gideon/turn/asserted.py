"""Read whole pins and group a matter passage's asserted case citations for display."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from gideon.turn import events

# The record's states and forms and the reader's possible conclusions.
State = Literal["read", "unread", "listing"]
CiteForm = Literal["full", "short", "id", "supra", "reference"]

# exempt: a display bound on the text read beyond the stored citation.
PIN_WINDOW: Final = 128
# exempt: a versioned wording rule for whole pins.
ASSERTED_PIN_RULE: Final = "asserted-pin@1"

# Only page and note numbers may leave the document as a pin.
_RANGE: Final = r"[0-9]+(?:\s*[-–]\s*[0-9]+)?"
_PAGE: Final = rf"{_RANGE}(?:\s*(?:&\s*)?nn?\.\s*{_RANGE})?"
_PIN: Final = re.compile(rf"{_PAGE}(?:\s*,\s*{_PAGE})*")
# A number followed by a capitalized word after a full citation's pin opens a parallel citation.
_PARALLEL: Final = r"\s*,\s*[0-9]+\s+[A-Z]"
_FULL_PIN: Final = re.compile(rf"{_PAGE}(?:\s*,\s*{_PAGE}(?![0-9]|\s+[A-Z]))*")
_AT: Final = re.compile(r"\s+at\s+")
_COMMA: Final = re.compile(r"\s*,\s*")


@dataclass(frozen=True, slots=True)
class AssertedRow:
    ordinal: int
    form: CiteForm
    coordinate: str | None = field(repr=False)
    pin: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class AssertedPassage:
    state: State
    rows: tuple[AssertedRow, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class HeldCase:
    doc_id: str
    citation: str = field(repr=False)


def read_pin(form: CiteForm, row: str, after: str, *, document_end: bool) -> str | None:
    """Follow a pin across the finder's end, never across a cut in the text."""

    if form == "full":
        text = after
        marker = _COMMA.match(text)
    else:
        text = row + after
        marker = _AT.search(text)
        if marker is None or marker.start() > len(row):
            return None
    if marker is None:
        return None
    pin = (_FULL_PIN if form == "full" else _PIN).match(text, marker.end())
    if pin is None:
        return None
    # A range, note or list the grammar could not finish invalidates the entire pin.
    rest = text[pin.end():].lstrip()
    if not rest:
        if not document_end:
            return None
    # A page-and-line reference is read whole or not at all, and this rule reads no line.
    elif (
        rest[0] not in ".;:()[]!?\"'”’" and not (form == "full" and re.match(_PARALLEL, rest))
        or re.match(r":\s*[0-9]", rest)
    ):
        return None
    return " ".join(pin.group().split())


def build_asserted(
    passage: AssertedPassage, document: str, matches: Mapping[str, Sequence[HeldCase]], *,
    not_held: str, several_held: str, no_coordinate: str, unread: str,
) -> events.AssertedCitationsPayload | None:
    """Group mentions by first appearance, keeping an ambiguous match unlinked."""

    if passage.state == "listing":
        return None
    entries: list[events.AssertedEntryPayload] = []
    result: events.AssertedCitationsPayload = {
        "state": passage.state, "document": document,
        "line": unread if passage.state == "unread" else None, "entries": entries,
    }
    if passage.state == "unread":
        return result

    groups: dict[str | None, list[events.AssertedMentionPayload]] = {}
    for row in sorted(passage.rows, key=lambda item: item.ordinal):
        groups.setdefault(row.coordinate, []).append({"form": row.form, "pin": row.pin})

    for coordinate, mentions in groups.items():
        held = None
        reading: events.AssertedReading
        line: str | None
        if coordinate is None:
            reading, line = "unknown", no_coordinate
        elif coordinate not in matches:
            raise ValueError("missing asserted citation match")
        else:
            cases = matches[coordinate]
            if len(cases) == 1:
                held = cases[0]
                reading, line = "held", None
            elif cases:
                reading, line = "unknown", several_held
            else:
                reading, line = "not_held", not_held
        entries.append({
            "reading": reading, "coordinate": coordinate,
            "citation": held.citation if held else None, "opinion": held.doc_id if held else None,
            "line": line, "mentions": mentions,
        })
    return result
