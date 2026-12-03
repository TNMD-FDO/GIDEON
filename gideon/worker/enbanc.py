"""Read a cluster's metadata fields into closed words and name the rule that admits it en banc."""

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

ReaderName = Literal["judges_phrase", "other_dates_phrase", "headmatter_phrase", "judges_count", "argued_date"]
Word = Literal["sitting", "history", "full_court", "argued", "none"]
RuleName = Literal[
    "judges_phrase", "other_dates_phrase", "headmatter_phrase",
    "judges_count", "judges_count_argued", "judges_count_argued_no_history",
]


@dataclass(frozen=True, slots=True)
class Rule:
    """A reader's admitting word, the words it requires of other readers, and the words that veto it."""

    name: RuleName
    reader: ReaderName
    admits: Word
    requires: tuple[tuple[ReaderName, Word], ...] = ()
    vetoes: tuple[tuple[ReaderName, Word], ...] = ()


@dataclass(frozen=True, slots=True)
class Reading:
    """Each reader's word for one cluster; no field text."""

    judges_phrase: Word
    other_dates_phrase: Word
    headmatter_phrase: Word
    judges_count: Word
    argued_date: Word


# E56: the phrases, the split, the thresholds, the rules, and ENABLED, measured on a
# held-out half of the installed ca6 clusters. A rule is switched on for a court only
# when that court's measure found no false label among its predicted positives, so a
# court absent from ENABLED reads false. Move EN_BANC_RULE with any change to these
# values; a moved rule set reaches rows already read by a later migration setting
# opinions.en_banc to null for the courts it moves, so the next ingest re-reads them.
EN_BANC_RULE: Final = 2

# The phrase readers fold case, drop markup, and collapse whitespace. A field reads
# sitting when it says the court sat en banc, else history when it names en banc in
# a rehearing or hearing petition, grant, denial, or vacatur, else none. A sitting
# phrase wins: an en banc decision's head matter also carries its grant.
EN_BANC: Final = r"(?:en|in)[\s-]*banc\b"
SITTING_PATTERNS: Final = (
    rf"\bsitting,? {EN_BANC}",
    rf"\b(?:re)?argued,? {EN_BANC}",
    rf"\b(?:re)?heard,? {EN_BANC}",
    rf"\bsubmitted,? {EN_BANC}",
    rf"\boral argument,? {EN_BANC}",
    rf"\b{EN_BANC} panel\b",
    rf"\bparticipate in the {EN_BANC} (?:hearing|decision|consideration)\b",
    rf"\bjudges?,? {EN_BANC}",
    rf"\bbefore the court,? {EN_BANC}",
)
HISTORY_PATTERNS: Final = (
    rf"\b(?:re)?(?:hear|hearings?|harings?)\b(?: \S+){{0,4}}? {EN_BANC}",
    rf"\b{EN_BANC},? (?:review|consideration|reconsideration|poll)\b",
    rf"\breconsider {EN_BANC}",
)
# The date reader: other_dates names an argument or a submission, the court having
# heard the case, which an order granting or denying rehearing does not carry.
ARGUED_PATTERN: Final = r"\b(?:re)?argued\b|\bsubmitted\b"

# The count splits judges on these separators, strips the designation and role words
# and generational suffixes, and counts the pieces still holding a letter.
JUDGES_SEPARATORS: Final = (r"[,;&\r\n]", r"\band\b")
DESIGNATIONS: Final = (
    "sitting by designation", "the court", "per curiam", "before", "judges", "judge", "circuit",
    "chief", "senior", "district", "magistrate", "c.j.", "j.", "jj.", "en banc", "in banc",
)
SUFFIXES: Final = frozenset({"jr", "sr", "ii", "iii", "iv"})
FULL_COURT_THRESHOLDS: Final[Mapping[str, int]] = {"ca6": 10}

CANDIDATE_RULES: Final = (
    Rule("judges_phrase", "judges_phrase", "sitting"),
    Rule("other_dates_phrase", "other_dates_phrase", "sitting"),
    Rule("headmatter_phrase", "headmatter_phrase", "sitting"),
    Rule("judges_count", "judges_count", "full_court"),
    Rule("judges_count_argued", "judges_count", "full_court", requires=(("argued_date", "argued"),)),
    Rule(
        "judges_count_argued_no_history", "judges_count", "full_court",
        requires=(("argued_date", "argued"),),
        vetoes=(("other_dates_phrase", "history"), ("headmatter_phrase", "history")),
    ),
)
ENABLED: Final[Mapping[str, tuple[RuleName, ...]]] = {"ca6": ("headmatter_phrase",)}

_TAG = re.compile(r"<[^>]*>")
_SITTING = re.compile("|".join(SITTING_PATTERNS))
_HISTORY = re.compile("|".join(HISTORY_PATTERNS))
_ARGUED = re.compile(ARGUED_PATTERN)
_JUDGES_SPLIT = re.compile("|".join(JUDGES_SEPARATORS))
_DESIGNATION = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, DESIGNATIONS)) + r")(?!\w)")
_SUFFIX = re.compile(r"(?<!\w)(?:" + "|".join(sorted(SUFFIXES)) + r")\.?(?!\w)")
_RULES: Final = {candidate.name: candidate for candidate in CANDIDATE_RULES}


def _folded(value: str) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", value)).casefold().split())


def _phrase(value: str) -> Word:
    folded = _folded(value)
    if _SITTING.search(folded):
        return "sitting"
    if _HISTORY.search(folded):
        return "history"
    return "none"


def count_judges(judges: str) -> int:
    """Count the names in a judges field: split pieces still holding a letter once roles and suffixes go."""

    count = 0
    for piece in _JUDGES_SPLIT.split(judges.casefold()):
        names = _SUFFIX.sub("", _DESIGNATION.sub("", " ".join(piece.split())))
        count += any(character.isalpha() for character in names)
    return count


def read_cluster(court: str, judges: str, other_dates: str, headmatter: str) -> Reading:
    """Read a cluster's three metadata fields into each reader's word."""

    threshold = FULL_COURT_THRESHOLDS.get(court)
    return Reading(
        judges_phrase=_phrase(judges),
        other_dates_phrase=_phrase(other_dates),
        headmatter_phrase=_phrase(headmatter),
        judges_count="full_court" if threshold is not None and count_judges(judges) >= threshold else "none",
        argued_date="argued" if _ARGUED.search(_folded(other_dates)) else "none",
    )


def admits(rule: Rule, reading: Reading) -> bool:
    """Whether the rule's reader gives its word, every required word holds, and no veto does."""

    return (
        getattr(reading, rule.reader) == rule.admits
        and all(getattr(reading, reader) == word for reader, word in rule.requires)
        and not any(getattr(reading, reader) == word for reader, word in rule.vetoes)
    )


def rule(name: RuleName) -> Rule:
    """The candidate rule of that name."""

    return _RULES[name]


def admitting_rule(
    court: str, reading: Reading, enabled: Mapping[str, tuple[RuleName, ...]] = ENABLED,
) -> RuleName | None:
    """The first rule switched on for the court that admits the reading, or none."""

    return next((name for name in enabled.get(court, ()) if admits(rule(name), reading)), None)
