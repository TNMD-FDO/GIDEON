"""Find treatment language on citation edges and classify its court standing."""

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from gideon.worker.citations import NewCitation, SectionSpan

PATTERN_SET_ID: Final = "treatment/patterns@7"
# On: the shipped rules signal 283 of 284 edge-level predictions correctly
# (precision 0.996) on the CaseHOLD overruling sentences, measured on 2026-12-06
# by `python3 -m tools.treatment measure`; the switch needs 0.95. The rules before
# the acting case's cites and the comma form's later cites were skipped read 284
# of 285, unchanged when recording the acting citation moved no detection rule.
# Restricting a trailing history, an acting case, and a finding's verb read the same
# 283 of 284, no id moved, on 2026-12-21. The measure labels a sentence, never which
# cite a verb treats, so it shows that those three rules lose nothing there.
# The set's rules are the previous set's, and its standing reads a picked edge's
# cluster; the shipped rules read the same 283 of 284 on 2026-12-25.
SIGNAL_PATTERN: Final = True
TREATMENT_SIGNALS: Final = (
    "overruled", "abrogated", "superseded", "reversed", "vacated", "disapproved",
)
QUALIFIERS: Final = ("in_part", "on_other_grounds", "none")
SIGNAL_SOURCES: Final = ("pattern", "list", "llm")
TREATMENT_STATES: Final = ("negative", "caution")
NO_STATE_REASONS: Final = ("non_holding", "lineage_unverified", "unresolved")
HOLDING_SECTIONS: Final = ("majority", "per_curiam")
LINEAGE_SIGNALS: Final = ("reversed", "vacated")
ATTRIBUTIONS: Final = ("sentence", "nearest")
LEVELS: Final = (
    "scotus", "circuit", "district", "state_supreme", "state_appellate", "other",
)
CIRCUIT_PATTERN: Final = re.compile(r"(?:ca(?:[1-9]|10|11)|cadc|cafc)\Z")
STATE_PATTERN: Final = re.compile(
    r"(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|"
    r"MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|"
    r"SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|AS|GU|MP|PR|VI)\Z"
)
ABBREVIATIONS: Final = (
    "v.", "Id.", "id.", "e.g.", "i.e.", "cf.", "et al.", "Inc.", "Co.", "Corp.",
    "Ltd.", "No.", "Nos.", "Mr.", "Mrs.", "Ms.", "Dr.", "Jr.", "Sr.",
    "St.", "Ct.", "Cir.", "Dist.", "App.", "Div.", "Supp.", "Fed.",
    "Crim.", "Civ.", "Ann.", "Stat.", "Sec.", "Art.", "Ch.", "Pt.", "Vol.",
)

_PARAGRAPH = re.compile(r"\n[ \t]*\n")
_TERMINATOR = re.compile(r"[.?!][\"'\u2019\u201d)]*\s+(?=[A-Z0-9\"'\u201c(])")
_SEMICOLON = re.compile(r";\s+")
_WORDS = re.compile(r"\b\w+\b")
_VERBS = re.compile(
    r"\b(?P<overruled>overrul(?:e|es|ed|ing))\b|"
    r"\b(?P<abrogated>abrogat(?:e|es|ed|ing))\b|"
    r"\b(?P<superseded>supersed(?:e|es|ed|ing))\b|"
    r"\b(?P<reversed>reversed)\b|"
    r"\b(?P<vacated>vacated)\b|"
    r"\b(?P<disapproved>disapprov(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)
_HYPHENATED_VERBS = re.compile(
    r"\b(?P<overruled>over-?rul(?:e|es|ed|ing))\b|"
    r"\b(?P<abrogated>abrogat(?:e|es|ed|ing))\b|"
    r"\b(?P<superseded>super-?sed(?:e|es|ed|ing))\b|"
    r"\b(?P<reversed>reversed)\b|"
    r"\b(?P<vacated>vacated)\b|"
    r"\b(?P<disapproved>dis-?approv(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)
_QUALIFIER = re.compile(r"\b(in\s+part|on\s+other\s+grounds)\b", re.IGNORECASE)
_DIRECTION = re.compile(
    r"\s+(?:(?:in\s+part|on\s+other\s+grounds)\s+(?:by|in)|"
    r"by|in(?!\s+part\b))\b",
    re.IGNORECASE,
)
PASSIVE_AGENT: Final[re.Pattern[str]] = _DIRECTION
# exempt: the comma form is part of the versioned pattern set.
COMMA_DIRECTION: Final[re.Pattern[str]] = re.compile(
    r"(?:\s+(?:in\s+part|on\s+other\s+grounds))?\s*,\s+",
    re.IGNORECASE,
)
# exempt: the cite tail is part of the versioned pattern set.
_TAIL_PINCITE: Final = re.compile(
    # The anchor walk reads backwards, including the pincite's modifiers.
    r"[0-9]{1,6}(?![0-9])\*?"
    r"(?:\s{0,600}[-–—]\s{0,600}[0-9]{1,6}(?![0-9])\*?)?"
    r"(?:\s{0,600}\.n{1,2}\b(?:\s{0,600}&)?|\s{1,600}ta\b)?",
    re.IGNORECASE,
)
# exempt: the balanced tail delimiters are part of the versioned pattern set.
_TAIL_BRACKETS: Final = {")": "(", "]": "["}
_FINDING = re.compile(r"\bclearly\s+erroneous\b", re.IGNORECASE)
# exempt: starting non-case agent words, corrected by the batches.
NON_CASE_AGENTS: Final[tuple[str, ...]] = (
    "statute", "act", "rule", "rules", "amendment", "regulation", "regulations", "constitution", "legislation",
)
_ABBREVIATION_REACH: Final = max(len(item) for item in ABBREVIATIONS) + 1
_BASE_FORMS = frozenset(("overrule", "abrogate", "supersede", "disapprove"))
_NEGATORS = frozenset(("not", "never", "nor", "neither", "no"))
_MODALS = frozenset(("would", "should", "could", "might", "may", "must"))
_PROCEDURAL_OBJECTS = frozenset((
    "objection", "objections", "exception", "exceptions", "motion", "motions",
    "demurrer", "demurrers",
))
_PROCEDURAL_BEFORE_WORDS = _PROCEDURAL_OBJECTS | frozenset(("contention", "contentions"))
_PROCEDURAL_BEFORE_PHRASES = re.compile(
    r"\b(?:(?:assignments?|points?)\s+of\s+error|on\s+(?:the\s+)?authority\s+of)\b",
    re.IGNORECASE,
)
_PROCEDURAL_PHRASE_HEADS = frozenset((
    "assignment", "assignments", "point", "points",
))

type ClusterCourt = Callable[[int], str | None]
type GeographyOf = Callable[[str], Geography | None]


class TreatmentSection(SectionSpan, Protocol):
    """A section placed for treatment, with a footnote's referring section."""

    @property
    def parent_section_id(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class Geography:
    """A court's level and optional federal or state location."""

    level: str
    circuit: str | None
    state: str | None


@dataclass(frozen=True, slots=True)
class PatternRules:
    """Release choices for finding and attributing treatment language."""

    window: int
    hyphenated: bool
    negator_reach: int
    procedural_objects: bool
    direction: bool
    attribution: str
    semicolon_boundary: bool
    procedural_before: bool
    comma_skip: bool = False
    actor_skip: bool = False
    trailing_history: bool = False
    overruling_case: bool = False
    finding_before: bool = False

    def __post_init__(self) -> None:
        if self.window <= 0:
            raise ValueError("pattern window must be positive")
        if self.negator_reach <= 0:
            raise ValueError("negator reach must be positive")
        if self.attribution not in ATTRIBUTIONS:
            raise ValueError("unknown treatment attribution")


# The baseline rule set is never edited.
RULES_1: Final[PatternRules] = PatternRules(300, False, 3, False, True, "sentence", False, False)
# The shipped set reads hyphenated spellings and excludes procedural objects near
# the verb or before a performed verb. It skips cites after a verb with a comma
# form and cites of the acting case, restricts trailing history to its clause,
# skips cites before an anchored -ing verb or past its clause, and skips a verb
# that treats a finding.
RULES: Final[PatternRules] = PatternRules(
    300, True, 3, True, True, "sentence", False, True, comma_skip=True, actor_skip=True,
    trailing_history=True, overruling_case=True, finding_before=True,
)
PATTERN_WINDOW: Final = RULES.window


@dataclass(frozen=True, slots=True)
class NewSignal:
    """One immutable finding on a citation edge."""

    signal_id: str
    citation_id: str
    doc_id: str
    signal_source: str
    pattern_set: str
    treatment_signal: str
    qualifier: str
    effective_section: str
    state: str | None
    no_state_reason: str | None
    char_start: int
    char_end: int
    actor_citation_id: str | None = None


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One eligible treatment verb and its qualifier within a fragment."""

    signal: str
    qualifier: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Agent:
    """A sentence's treatment actor state and resolved citation coordinates."""

    state: str
    cluster: int | None = None
    span: tuple[int, int] | None = None


def parse_geography(value: object) -> Geography:
    """Validate the geography carried in a worker job argument."""

    if not isinstance(value, Mapping) or set(value) != {"level", "circuit", "state"}:
        raise ValueError("court geography must have level, circuit, and state")
    level = value["level"]
    circuit = value["circuit"]
    state = value["state"]
    if not isinstance(level, str) or level not in LEVELS:
        raise ValueError("invalid court level")
    if circuit is not None and (
        not isinstance(circuit, str) or CIRCUIT_PATTERN.fullmatch(circuit) is None
    ):
        raise ValueError("invalid court circuit")
    if state is not None and (
        not isinstance(state, str) or STATE_PATTERN.fullmatch(state) is None
    ):
        raise ValueError("invalid court state")
    return Geography(level, circuit, state)


def _abbreviation(text: str, position: int) -> bool:
    # A bounded tail keeps the check constant-time however long the opinion is.
    tail_start = max(0, position + 1 - _ABBREVIATION_REACH)
    tail = text[tail_start:position + 1]
    for abbreviation in ABBREVIATIONS:
        if tail.endswith(abbreviation):
            before = position - len(abbreviation)
            if before < 0 or not text[before].isalpha():
                return True
    return position > 0 and text[position - 1].isupper() and (
        position == 1 or not text[position - 2].isalpha()
    )


def sentence(
    text: str, start: int, end: int, bounds: SectionSpan,
    spans: Sequence[NewCitation],
    rules: PatternRules = RULES,
) -> tuple[int, int]:
    """Bound the citation's sentence by its section and rule window."""

    left = max(bounds.char_start, start - rules.window)
    right = min(bounds.char_end, end + rules.window)
    for match in _PARAGRAPH.finditer(text, left, right):
        if match.end() <= start:
            left = match.end()
        elif match.start() >= end:
            right = min(right, match.start())
            break
    for match in _TERMINATOR.finditer(text, left, right):
        point = match.start()
        if text[point] == "." and (
            any(span.char_start <= point < span.char_end for span in spans)
            or _abbreviation(text, point)
        ):
            continue
        if match.end() <= start:
            left = match.end()
        elif point >= end:
            right = point + 1 + len(match.group()[1:].rstrip(" \t\n\r"))
            break
    if rules.semicolon_boundary:
        for match in _SEMICOLON.finditer(text, left, right):
            point = match.start()
            if any(span.char_start <= point < span.char_end for span in spans):
                continue
            if match.end() <= start:
                left = match.end()
            elif point >= end:
                right = point + 1
                break
    return left, right


def direction_phrase(
    sentence: str, verb_end: int, cites: Iterable[tuple[int, int, int | None]],
) -> int | None:
    """Find a by/in phrase or a comma form immediately followed by a case cite."""

    phrase = PASSIVE_AGENT.match(sentence, verb_end)
    if phrase is not None:
        return phrase.end()
    phrase = COMMA_DIRECTION.match(sentence, verb_end)
    if phrase is not None and any(start == phrase.end() for start, _, _ in cites):
        return phrase.end()
    return None


def _allows_case_agent(gap: str) -> bool:
    return ";" not in gap and not any(
        word in NON_CASE_AGENTS for word in _WORDS.findall(gap.casefold())
    )


def reported_agent(
    sentence: str, verb_end: int, cited_cluster: int,
    cites: Iterable[tuple[int, int, int | None]], drawn: tuple[int, int],
) -> Agent:
    """Resolve a direction phrase's first following case citation as the actor."""

    cites = tuple(cites)
    if all((start, end) != drawn for start, end, _ in cites):
        cites = (*cites, (*drawn, cited_cluster))
    phrase = direction_phrase(sentence, verb_end, cites)
    if phrase is None:
        return Agent("performed")
    following = min(
        (cite for cite in cites if phrase <= cite[0] < len(sentence) and cite[1] <= len(sentence)),
        key=lambda cite: cite[0], default=None,
    )
    if following is None:
        return Agent("unresolved")
    start, end, cluster = following
    if (start, end) == drawn:
        return Agent("actor-drawn")
    if (
        cluster is None or cluster == cited_cluster
        or not _allows_case_agent(sentence[phrase:start])
    ):
        return Agent("unresolved")
    return Agent("reported", cluster, (start, end))


def _cite_spans(
    case_rows: Iterable[NewCitation], first: int, last: int,
) -> tuple[tuple[int, int, int | None], ...]:
    return tuple(
        (row.char_start - first, row.char_end - first, row.to_cluster)
        for row in case_rows if first <= row.char_start < row.char_end <= last
    )


def _phrase_end(
    fragment: str, verb_end: int, cites: Sequence[tuple[int, int, int | None]],
    rules: PatternRules,
) -> int | None:
    if not rules.direction:
        return None
    if rules.comma_skip:
        return direction_phrase(fragment, verb_end, cites)
    phrase = _DIRECTION.match(fragment, verb_end)
    return None if phrase is None else phrase.end()


def _verb_actor(
    text: str, start: int, end: int, section: SectionSpan,
    citation_rows: Sequence[NewCitation], case_rows: Sequence[NewCitation],
    rules: PatternRules,
) -> int | None:
    """Return the cluster a verb's direction phrase names, read in the verb's sentence."""

    # The drawn cite's window can end before the actor's cite, so the verb's own
    # sentence is read.
    first, last = sentence(text, start, end, section, citation_rows, rules)
    fragment = text[first:last]
    cites = _cite_spans(case_rows, first, last)
    phrase_end = _phrase_end(fragment, end - first, cites, rules)
    if phrase_end is None:
        return None
    following = min(
        (cite for cite in cites if cite[0] >= phrase_end),
        key=lambda cite: cite[0], default=None,
    )
    if following is None or not _allows_case_agent(fragment[phrase_end:following[0]]):
        return None
    return following[2]


def _verb_anchor(
    text: str, start: int, end: int, section: SectionSpan,
    citation_rows: Sequence[NewCitation], case_rows: Sequence[NewCitation],
    rules: PatternRules,
) -> NewCitation | None:
    """Walk left through the verb's citation tail to its anchor case cite."""

    first, _ = sentence(text, start, end, section, citation_rows, rules)
    tail = text[first:start][::-1]
    anchors = {
        start - row.char_end: row for row in case_rows
        if first <= row.char_end <= start
    }
    # Mask every citation for pincite matching. Parentheticals can still pass
    # over citations using the original characters.
    pincite_chars = list(tail)
    for row in citation_rows:
        left = max(0, start - row.char_end)
        right = min(len(tail), start - row.char_start)
        if left < right:
            pincite_chars[left:right] = "\0" * (right - left)
    pincite_tail = "".join(pincite_chars)

    position = 0
    directly_before_verb = True
    while position <= len(tail):
        if position in anchors:
            return anchors[position]
        if position == len(tail):
            break
        char = tail[position]
        if char.isspace():
            position += 1
            continue
        if char == "," or (directly_before_verb and char in "(["):
            position += 1
        elif char in _TAIL_BRACKETS:
            openings = [_TAIL_BRACKETS[char]]
            position += 1
            while openings and position < len(tail):
                char = tail[position]
                if char in _TAIL_BRACKETS:
                    openings.append(_TAIL_BRACKETS[char])
                elif char in "([" and char != openings.pop():
                    return None
                position += 1
            if openings:
                return None
        else:
            pincite = _TAIL_PINCITE.match(pincite_tail, position)
            if pincite is None:
                return None
            position = pincite.end()
        directly_before_verb = False
    return None


def _treats_finding(fragment: str, verb_start: int, verb_end: int) -> bool:
    """Read a performed verb after the words for a finding's review."""

    return (
        _DIRECTION.match(fragment, verb_end) is None
        and _FINDING.search(fragment, 0, verb_start) is not None
    )


def _semicolon_between(
    text: str, first: int, last: int, citation_rows: Sequence[NewCitation],
) -> bool:
    """Read clause boundaries between offsets, ignoring semicolons in citations."""

    return any(
        text[point] == ";" and not any(
            row.char_start <= point < row.char_end for row in citation_rows
        )
        for point in range(first, last)
    )


def _procedural_object(fragment: str, before: list[re.Match[str]], verb_end: int) -> bool:
    after = list(_WORDS.finditer(fragment, verb_end))
    words = before + after
    nearby = (*range(max(0, len(before) - 4), len(before)),
              *range(len(before), min(len(words), len(before) + 4)))
    for index in nearby:
        word = words[index]
        form = word.group().casefold()
        if form in _PROCEDURAL_OBJECTS:
            return True
        if form not in _PROCEDURAL_PHRASE_HEADS or index + 2 >= len(words):
            continue
        middle, last = words[index + 1:index + 3]
        if (
            middle.group().casefold() == "of"
            and last.group().casefold() == "error"
            and fragment[word.end():middle.start()].isspace()
            and fragment[middle.end():last.start()].isspace()
        ):
            return True
    return False


def _procedural_before(fragment: str, words: list[str], verb_start: int) -> bool:
    return (
        any(word in _PROCEDURAL_BEFORE_WORDS for word in words)
        or _PROCEDURAL_BEFORE_PHRASES.search(fragment, 0, verb_start) is not None
    )


def _excluded(
    fragment: str, verb_start: int, verb_end: int, form: str,
    rules: PatternRules,
) -> bool:
    before = list(_WORDS.finditer(fragment, 0, verb_start))
    words = [match.group().casefold() for match in before]
    if (
        "whether" in words
        or any(word in _NEGATORS for word in words[-rules.negator_reach:])
        or (form in _BASE_FORMS and (
            (bool(words) and words[-1] == "to")
            or any(word in _MODALS for word in words[-2:])
        ))
    ):
        return True
    if rules.procedural_objects and _procedural_object(fragment, before, verb_end):
        return True
    return (
        rules.procedural_before
        and _DIRECTION.match(fragment, verb_end) is None
        and _procedural_before(fragment, words, verb_start)
    )


def occurrences(fragment: str, rules: PatternRules = RULES) -> tuple[Occurrence, ...]:
    """Return eligible verb matches in text order, with fragment offsets."""

    found: list[Occurrence] = []
    verbs = _HYPHENATED_VERBS if rules.hyphenated else _VERBS
    for match in verbs.finditer(fragment):
        if _excluded(
            fragment, match.start(), match.end(),
            match.group().casefold().replace("-", ""), rules,
        ):
            continue
        signal = match.lastgroup
        if signal is None:
            continue
        qualifier_match = _QUALIFIER.search(fragment, match.end())
        qualifier = "none"
        if qualifier_match is not None:
            qualifier = "_".join(qualifier_match.group().casefold().split())
        found.append(Occurrence(signal, qualifier, match.start(), match.end()))
    return tuple(found)


def effective_section(
    row: NewCitation, sections: Mapping[str, TreatmentSection],
) -> str:
    """Use the referring opinion section for a footnote when it is recorded."""

    section = sections.get(row.section_id)
    if section is None:
        raise ValueError("citation section is absent")
    if row.section_type != "footnote":
        return row.section_type
    parent_id = section.parent_section_id
    parent = sections.get(parent_id) if parent_id is not None else None
    return parent.section_type if parent is not None else "footnote"


def binds(citing: Geography, cited: Geography) -> bool:
    """Classify the categorical authority of the citing court over the cited court."""

    if citing.level == "scotus":
        return True
    if citing.level == "circuit":
        return (
            citing.circuit is not None
            and cited.level in {"circuit", "district"}
            and cited.circuit == citing.circuit
        )
    if citing.level == "state_supreme":
        return (
            citing.state is not None
            and cited.level in {"state_supreme", "state_appellate"}
            and cited.state == citing.state
        )
    return False


def signals(
    doc_id: str, text: str, sections: Sequence[TreatmentSection],
    citation_rows: Sequence[NewCitation], citing: Geography,
    cluster_court: ClusterCourt, geography_of: GeographyOf,
    rules: PatternRules = RULES,
) -> tuple[NewSignal, ...]:
    """Find the first eligible treatment occurrence for each case citation."""

    by_id = {section.section_id: section for section in sections}
    rows: list[NewSignal] = []
    # A cite's window can clip a verb's actor or anchor. Cache both by verb span.
    actors: dict[tuple[int, int], int | None] = {}
    anchors: dict[tuple[int, int], NewCitation | None] = {}
    case_rows = tuple(
        row for row in sorted(citation_rows, key=lambda item: item.ordinal)
        if row.cite_type == "case_cite"
    )
    for row in case_rows:
        section = by_id.get(row.section_id)
        if section is None:
            raise ValueError("citation section is absent")
        first, last = sentence(
            text, row.char_start, row.char_end, section, citation_rows, rules,
        )
        fragment = text[first:last]
        found = occurrences(fragment, rules)
        if not found:
            continue
        fragment_cites = tuple(
            candidate for candidate in case_rows
            if first <= candidate.char_start < candidate.char_end <= last
        )
        triples = _cite_spans(fragment_cites, first, last)
        for occurrence in found:
            start = first + occurrence.start
            end = first + occurrence.end
            phrase_end = _phrase_end(fragment, occurrence.end, triples, rules)
            if phrase_end is not None and row.char_end > start:
                continue
            if rules.direction and rules.actor_skip and row.to_cluster is not None:
                if (start, end) not in actors:
                    actors[start, end] = _verb_actor(
                        text, start, end, section, citation_rows, case_rows, rules,
                    )
                if actors[start, end] == row.to_cluster:
                    continue
            form = text[start:end].casefold().replace("-", "")
            trailing = rules.trailing_history and form.endswith("ed")
            overruling = rules.overruling_case and form.endswith("ing")
            finding = rules.finding_before and _treats_finding(
                fragment, occurrence.start, occurrence.end,
            )
            if trailing or overruling or finding:
                if (start, end) not in anchors:
                    anchors[start, end] = _verb_anchor(
                        text, start, end, section, citation_rows, case_rows, rules,
                    )
                anchor = anchors[start, end]
                # A verb directly after a cite is that cite's history, whatever a
                # parenthetical before it says of a finding.
                if anchor is None:
                    if finding:
                        continue
                elif trailing or overruling:
                    if overruling and row.char_end <= start:
                        continue
                    if _semicolon_between(text, end, row.char_start, citation_rows) or (
                        trailing and _semicolon_between(
                            text, row.char_end, anchor.char_start, citation_rows,
                        )
                    ):
                        continue
            if rules.attribution == "nearest":
                eligible = (
                    candidate for candidate in fragment_cites
                    if phrase_end is None or candidate.char_end <= start
                )
                nearest = min(
                    eligible,
                    key=lambda candidate: (
                        max(0, start - candidate.char_end, candidate.char_start - end),
                        0 if candidate.char_start >= end else 1,
                        candidate.ordinal,
                    ),
                    default=None,
                )
                if nearest is not row:
                    continue
            standing = effective_section(row, by_id)
            state: str | None = None
            reason: str | None = None
            if standing not in HOLDING_SECTIONS:
                reason = "non_holding"
            elif occurrence.signal in LINEAGE_SIGNALS:
                reason = "lineage_unverified"
            else:
                court_id = cluster_court(row.to_cluster) if row.to_cluster is not None else None
                cited = geography_of(court_id) if court_id is not None else None
                if cited is None:
                    reason = "unresolved"
                else:
                    state = "negative" if binds(citing, cited) else "caution"
            actor_citation_id = None
            if row.to_cluster is not None:
                agent = reported_agent(
                    fragment, occurrence.end, row.to_cluster, triples,
                    (row.char_start - first, row.char_end - first),
                )
                if agent.state == "reported":
                    actor_citation_id = next(
                        candidate.citation_id for candidate in fragment_cites
                        if (candidate.char_start - first, candidate.char_end - first) == agent.span
                    )
            signal_id = hashlib.sha256(
                f"{row.citation_id}\npattern\n{PATTERN_SET_ID}".encode()
            ).hexdigest()
            rows.append(NewSignal(
                signal_id, row.citation_id, doc_id, "pattern", PATTERN_SET_ID,
                occurrence.signal, occurrence.qualifier, standing, state, reason,
                start, end, actor_citation_id,
            ))
            break
    return tuple(rows)
