"""Build prior-turn messages with earlier assistant answers in name-only form."""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Protocol

from gideon.turn.notice import (
    ANALYSIS_LABEL,
    FOOTER_PATTERN,
    LOCKFILE_LABELS_PATTERN,
    LOOKED_FOR_PATTERN,
    REACH_PATTERN,
    REMOVAL_NOTICE,
    RETIRED_FOOTER_PATTERN,
    STATUTES_PATTERN,
    THIN_SUPPORT_PATTERN,
    UNPINCITEABLE_LINE,
    VERIFYING_PLACEHOLDER,
)
from gideon.turn.research import RESEARCH_CONFIG

USER_ROLE: Final = "user"
ASSISTANT_ROLE: Final = "assistant"
HISTORY_ROLES: Final = frozenset((USER_ROLE, ASSISTANT_ROLE))


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """One prior message with its text excluded from the representation."""

    role: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class NameOnlyResult:
    """A name-only answer and the number of case references removed."""

    text: str = field(repr=False)
    citations_removed: int


@dataclass(frozen=True, slots=True)
class HistoryCounts:
    """The turn's entry counts and the strip's result once it finishes."""

    entries: int
    assistant_entries: int
    citations_removed: int | None = None

    def to_wire(self) -> dict[str, int | None]:
        """Return the content-free history provenance."""
        return {
            "entries": self.entries,
            "assistant_entries": self.assistant_entries,
            "citations_removed": self.citations_removed,
        }


class CitationFinding(Protocol):
    """The citation span and classification needed to strip an answer."""

    @property
    def start(self) -> int: ...

    @property
    def end(self) -> int: ...

    @property
    def form(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def pincite(self) -> str | None: ...


# Chats stored before the reach paragraph was added still carry the label sentence.
_RETIRED_SEARCHED_PATTERN = rf"Searched: case law as of {LOCKFILE_LABELS_PATTERN}\."
_PARAGRAPH_BREAK = r"(?:\r?\n){2}"
_LOOKED_FOR_PARAGRAPH = re.compile(rf"(?:\A|{_PARAGRAPH_BREAK})({LOOKED_FOR_PATTERN})(?={_PARAGRAPH_BREAK}|\Z)")
_MARKER = re.compile(
    rf"\[(?:SRC:)?[0-9]+\]|{re.escape(REMOVAL_NOTICE)}|{re.escape(VERIFYING_PLACEHOLDER)}|{re.escape(ANALYSIS_LABEL)}"
    rf"|{re.escape(UNPINCITEABLE_LINE)}"
    rf"|(?:\A|{_PARAGRAPH_BREAK})"
    rf"(?:{THIN_SUPPORT_PATTERN}|{REACH_PATTERN}|{STATUTES_PATTERN}|{LOOKED_FOR_PATTERN}|{FOOTER_PATTERN}"
    rf"|{RETIRED_FOOTER_PATTERN}|{_RETIRED_SEARCHED_PATTERN})"
    rf"(?={_PARAGRAPH_BREAK}|\Z)"
)
_AT = re.compile(r"\bat[ \t]*\Z", re.IGNORECASE)
_DASH_PAGE = r"[ \t]*[-–—][ \t]*[0-9]+"
_PAGE = rf"[0-9]+(?:{_DASH_PAGE})?"
_PAGE_RUN = re.compile(
    rf"(?:(?P<range_end>{_DASH_PAGE})|(?P<first>[ \t]*{_PAGE}))?"
    rf"(?P<suffix>(?:[ \t]*,[ \t]*{_PAGE})*)"
)
_BOUNDARY = r"(?:[\[)!?;]|[.:](?![0-9])|\Z)"
# A court-and-year parenthetical, a year alone or after court-style tokens such as "6th Cir."
# or "N.D. Ill. Mar. 3,", ends a citation wherever the sentence goes on. Any other parenthetical
# ends one only when it closes before a boundary or a comma, so a prose aside such as
# "14 (of 20) petitions" or "14 (all filed in 2020) were" keeps its number.
_COURT_TOKEN = r"(?:[0-9]+(?:st|nd|rd|th|d)|[A-Z][A-Za-z.'’&]*|[0-9]{1,2},)"
_COURT_YEAR = rf"\((?:{_COURT_TOKEN}[ \t]+)*[0-9]{{4}}\)"
_CITATION_BOUNDARY = re.compile(
    rf"[ \t]*(?:{_BOUNDARY}|{_COURT_YEAR}|(?:\([^()]*\)[ \t]*)+(?:{_BOUNDARY}|,))"
)
_LEADING_PAGE = re.compile(r"(?:at[ \t]+)?\*{0,2}[0-9]+", re.IGNORECASE)


def _typed_end(_: str, finding: CitationFinding) -> int:
    return finding.end


def _full_end(text: str, finding: CitationFinding) -> int:
    # The adapter's pin is the page itself, so it is removed wherever it directly
    # follows the comma: whole as reported, else by its leading page, whose range the
    # page-run rule then takes. The pages after it take the comma list's boundary check.
    reported = (finding.pincite or "").partition(",")[0].strip()
    leading = _LEADING_PAGE.match(reported)
    for pin in dict.fromkeys((reported, leading[0] if leading else "")):
        if pin and (match := re.match(rf"[ \t]*,[ \t]*{re.escape(pin)}(?![0-9])", text[finding.end:])):
            return finding.end + match.end()
    return finding.end


def _supra_end(text: str, finding: CitationFinding) -> int:
    # A bare supra finding can include the sentence's period.
    return finding.end - 1 if text[finding.end - 1] == "." else finding.end


def _reference_pin_start(text: str, finding: CitationFinding) -> int | None:
    if not finding.pincite:
        return None
    pin = re.sub(r"\Aat[ \t]+", "", finding.pincite, flags=re.IGNORECASE)
    match = re.search(
        rf"[ \t]+at[ \t]+{re.escape(pin)}[ \t]*\Z", text[finding.start:finding.end], re.IGNORECASE,
    )
    return finding.start + match.start() if match else None


CITATION_RULES: Final[Mapping[str, Callable[[str, CitationFinding], int]]] = MappingProxyType({
    "full": _full_end,
    "short": _typed_end,
    "id": _typed_end,
    "supra": _supra_end,
    "reference": _typed_end,
})
_DOCKET_NUMBER = r"[0-9]+(?:[-:][A-Za-z0-9]+)+\b"
_DOCKET_SEPARATOR = r"(?:[ \t]*,[ \t]*(?:and[ \t]+|&[ \t]*)?|[ \t]+and[ \t]+|[ \t]*&[ \t]*)"
DOCKET_RULE: Final = re.compile(rf"(?:,[ \t]*)?\bNos?\.[ \t]*{_DOCKET_NUMBER}(?:{_DOCKET_SEPARATOR}{_DOCKET_NUMBER})*")
# A public law's number has the docket's shape, so "Pub. L. No. 115-391" keeps it, as the grammar does.
_PUBLIC_LAW_CONTEXT = re.compile(r"\bPub\.[\s ]{0,8}L\.[\s ]{0,8}\Z", re.IGNORECASE)


def _page_run_end(text: str, start: int, end: int, limit: int) -> int:
    match = _PAGE_RUN.match(text, end, limit)
    assert match is not None
    if match["range_end"] and not text[end - 1].isdigit():
        return end
    if match["first"] and not _AT.search(text[start:end]):
        return end
    # Check the greedy comma list as a unit so a prose figure cannot make a shorter list match.
    if match["suffix"] and not _CITATION_BOUNDARY.match(text, match.end()):
        return match.start("suffix")
    return match.end()


def citation_end(text: str, finding: CitationFinding, *, limit: int | None = None) -> int:
    """Return a case finding's end including its page run, bounded by the next finding if given."""

    if limit is None:
        limit = len(text)
    end = CITATION_RULES[finding.form](text, finding)
    if end > limit:
        end = finding.end
    if end < finding.end:
        return end
    return _page_run_end(text, finding.start, end, limit)


def _cut(text: str, start: int, end: int, floor: int = 0) -> str:
    left_end = floor + len(text[floor:start].rstrip(" \t"))
    left = text[:left_end]
    right = text[end:].lstrip(" \t")
    if (
        (left_end < start or len(right) < len(text) - end)
        and left and left[-1] not in "\r\n([" and right and right[0] not in "\r\n,.;:!?)]"
    ):
        return f"{left} {right}"
    return left + right


def counted_name_only(text: str, findings: Sequence[CitationFinding]) -> NameOnlyResult:
    """Strip case references and display text from an earlier answer.

    Drop the comma before a removed citation and keep the sentence's period
    when a bare supra span includes it. At each cut, fold adjoining
    horizontal space to one space and remove it at a line edge, after an
    opening bracket or parenthesis, or before closing punctuation.
    Leave references in looked-for paragraphs intact for the marker pass.
    Only references cut individually count as removed.
    """

    ordered = sorted(findings, key=lambda finding: finding.start)
    previous_end = 0
    for finding in ordered:
        if not 0 <= finding.start < finding.end <= len(text):
            raise ValueError("citation span is outside the answer")
        if finding.start < previous_end:
            raise ValueError(f"overlapping citation at offset {finding.start}")
        if finding.form not in CITATION_RULES:
            raise ValueError(f"unsupported citation form at offset {finding.start}")
        previous_end = finding.end

    looked_for = [match.span(1) for match in _LOOKED_FOR_PARAGRAPH.finditer(text)]
    stripped = text
    citations_removed = 0
    for index in range(len(ordered) - 1, -1, -1):
        finding = ordered[index]
        if finding.kind != "case":
            continue
        if any(left <= finding.start and finding.end <= right for left, right in looked_for):
            continue
        start = _reference_pin_start(text, finding) if finding.form == "reference" else finding.start
        if start is None:
            continue
        floor = ordered[index - 1].end if index else 0
        limit = ordered[index + 1].start if index + 1 < len(ordered) else None
        end = citation_end(text, finding, limit=limit)
        if start == finding.start:
            before = text[floor:start].rstrip(" \t")
            if before.endswith(","):
                start = floor + len(before) - 1
        stripped = _cut(stripped, start, end, floor)
        citations_removed += 1
    # Case cuts can shift a later paragraph's offsets.
    looked_for = [match.span(1) for match in _LOOKED_FOR_PARAGRAPH.finditer(stripped)]
    for docket in reversed(list(DOCKET_RULE.finditer(stripped))):
        if any(left <= docket.start() and docket.end() <= right for left, right in looked_for):
            continue
        if _PUBLIC_LAW_CONTEXT.search(stripped, 0, docket.start()):
            continue
        stripped = _cut(stripped, docket.start(), docket.end())
        citations_removed += 1
    for marker in reversed(list(_MARKER.finditer(stripped))):
        stripped = _cut(stripped, marker.start(), marker.end())
    return NameOnlyResult(stripped, citations_removed)


def name_only(text: str, findings: Sequence[CitationFinding]) -> str:
    """Return the answer with case references and display markers stripped."""

    return counted_name_only(text, findings).text


def assemble_prior_turn_messages(
    entries: Sequence[HistoryEntry], stripped_answers: Mapping[int, str],
) -> list[dict[str, str]]:
    """Build ordered messages using stripped answers keyed by entry position."""

    if RESEARCH_CONFIG["history_form"] != "name_only":
        raise ValueError("unsupported history_form")
    messages: list[dict[str, str]] = []
    for index, entry in enumerate(entries):
        if entry.role == USER_ROLE:
            content = entry.text
        elif entry.role == ASSISTANT_ROLE:
            if index not in stripped_answers:
                raise ValueError(f"missing stripped answer at history position {index}")
            content = stripped_answers[index]
        else:
            raise ValueError(f"unsupported history role at position {index}")
        messages.append({"role": entry.role, "content": content})
    return messages


def prior_turn_messages(
    entries: Sequence[HistoryEntry], findings: Mapping[int, Sequence[CitationFinding]],
) -> list[dict[str, str]]:
    """Build ordered messages using assistant findings keyed by entry position."""

    stripped_answers: dict[int, str] = {}
    for index, entry in enumerate(entries):
        if entry.role == ASSISTANT_ROLE:
            if index not in findings:
                raise ValueError(f"missing citation findings at history position {index}")
            stripped_answers[index] = name_only(entry.text, findings[index])
    return assemble_prior_turn_messages(entries, stripped_answers)
