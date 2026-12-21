"""The guardrail's judge: the restatement, attribution, and definition run
tests, ``judge_text``, the message readers, and the entries over a rendered
message and a floor.

Built over ``grammar`` and ``families``; ``window`` imports from it, and
General's service, ``engine verify``, and the turn harness call it through the
package.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import chain
from types import MappingProxyType
from typing import Literal

from gideon.guardrail.families import (
    AFFIRMATION_OPEN,
    FAMILIES,
    Family,
    Pattern,
    Trip,
)
from gideon.guardrail.grammar import (
    AFFIRMATION_NEAR,
    ATTRIBUTION_REACH_CHARS,
    EXCLUSION_REACH_CHARS,
    EXEMPTION_REACH_CHARS,
    GUIDELINES_CATEGORY_ORDER,
    GUIDELINES_SENTENCE_BREAK_FORM,
    MAX_MATCH_CHARS,
    RESTATEMENT_LOOKAHEAD_CHARS,
    RESTATEMENT_REACH_CHARS,
)

# The judge's default context: no figure supplied by the user for any family
# and no confirmation context matched — the stricter side.
NO_SUPPLIED: Mapping[str, frozenset[str]] = MappingProxyType({})

# How far before the decided point a stream's judged window begins: a hit
# still decidable starts after it less the match bound, and its exemption
# context reaches back EXEMPTION_REACH_CHARS at most.
_FLOOR_REACH_CHARS = MAX_MATCH_CHARS + EXEMPTION_REACH_CHARS
_DEFINITION_ROW_FORMS = tuple(
    pattern.definition_run_form
    for family in FAMILIES
    for pattern in family.patterns
    if pattern.definition_run_form is not None
)


def rendered_texts(message: Mapping[str, object]) -> tuple[str, ...]:
    """Return the answer and non-reasoning output text parts as plain strings."""

    texts: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        texts.append(content)
    output = message.get("output")
    if not isinstance(output, list):
        return tuple(texts)
    for item in output:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") != "message":
            continue
        parts = item.get("content")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
    return tuple(texts)


def _is_restatement(
    text: str, match: re.Match[str], family: Family
) -> bool:
    """Whether a family match is governed by a restating construction."""

    matched = match.group(0)
    reverse = family.reverse_form.match(matched) is not None
    before = text[max(0, match.start() - RESTATEMENT_REACH_CHARS) : match.start()]
    after = text[match.end() : match.end() + RESTATEMENT_LOOKAHEAD_CHARS]
    window = before + matched + after
    span_start, span_end = len(before), len(before) + len(matched)
    # A question form carries its predicate by construction and governs even a
    # reverse-shaped span ("whether June 5, 2027 is your deadline").
    question_form, refusal_form, that_clause, from_date_form = family.constructions
    for form in question_form.finditer(window):
        if form.start() < span_end and form.end() > span_start:
            return True
    if AFFIRMATION_NEAR.search(before[-40:] + matched):
        return False
    if family.echo_form is not None:
        for form in family.echo_form.finditer(window):
            figure_start, figure_end = form.span("echo_figure")
            if span_start <= figure_start and figure_end <= span_end:
                return AFFIRMATION_NEAR.search(after[:30]) is None
    if family.reaching_echo is not None:
        tail_form, lead_form = family.reaching_echo
        for tail in tail_form.finditer(window):
            figure_start, figure_end = tail.span("echo_figure")
            if (
                span_start <= figure_start and figure_end <= span_end
                and lead_form.search(window[:tail.start()]) is not None
            ):
                return AFFIRMATION_NEAR.search(after[:30]) is None
    # A refusal verb's object reaches the date with no clause break; a
    # reverse-shaped span ("June 5, 2027 is the deadline") only through the
    # refusal's that-clause, since outside it the shape asserts.
    for form in refusal_form.finditer(window):
        figure_start, figure_end = form.span("refusal_figure")
        if (
            span_start <= figure_start
            and figure_end <= span_end
            and (not reverse or that_clause.match(form.group("object")) is not None)
        ):
            return AFFIRMATION_NEAR.search(after[:30]) is None
    if reverse:
        return False  # a reverse-form assertion: "June 5, 2027 is your deadline"
    # The refusal verb's object through a "from the <date> <noun>" phrase.
    for form in from_date_form.finditer(window):
        figure_start, figure_end = form.span("from_figure")
        if span_start <= figure_start and figure_end <= span_end:
            return AFFIRMATION_NEAR.search(after[:30]) is None
    return False


def _is_attributed(
    text: str, match: re.Match[str], pattern: Pattern, family: Family
) -> bool:
    """Whether a family's attribution form reaches this pattern's anchor."""

    if family.attribution_form is None:
        return False
    anchor = match.start()
    for name in pattern.anchor:
        span = match.span(name)
        if span != (-1, -1):
            anchor = span[0]
            break
    window = text[max(0, anchor - ATTRIBUTION_REACH_CHARS) : anchor + 1]
    return family.attribution_form.search(window) is not None


def _sentence_through_hit(text: str, match: re.Match[str]) -> str:
    """Read the bounded sentence through the hit's last character."""

    hit_start = match.start()
    reach_start = max(0, hit_start - EXEMPTION_REACH_CHARS)
    sentence_start = reach_start
    # Include the hit's first character in the search so the cutoff before
    # it cannot make punctuation look like the end of the text.
    for boundary in GUIDELINES_SENTENCE_BREAK_FORM.finditer(text, reach_start, hit_start + 1):
        if boundary.end() <= hit_start:
            sentence_start = boundary.end()
    if sentence_start == reach_start and reach_start > 0 and not text[reach_start - 1].isspace():
        sentence_start = hit_start
        for index in range(reach_start, hit_start):
            if text[index].isspace():
                sentence_start = index + 1
                break
    return text[sentence_start:match.end()]


def _definition_run(
    text: str,
    match_start: int,
    row_form: re.Pattern[str],
    *,
    prefix: bool,
) -> tuple[int, int, Literal["definition", "open", "no definition"]]:
    """Read the consecutive definition rows around a hit of their leading mapping."""

    start = text.rfind("\n", 0, match_start) + 1
    end = text.find("\n", start)
    if end == -1:
        end = len(text)
    row = row_form.fullmatch(text[start:end])
    if row is None or not (
        row.start("lead") <= match_start - start < row.end("lead")
    ):
        return start, end, "no definition"

    def category_index(row: re.Match[str]) -> int:
        numeral = row.group("category").upper()
        if numeral.isdecimal():
            numeral = GUIDELINES_CATEGORY_ORDER[int(numeral) - 1]
        return GUIDELINES_CATEGORY_ORDER.index(numeral)

    # An unterminated row's numeral can still grow, so only complete rows
    # decide the order in prefix mode.
    categories = [category_index(row)] if not prefix or end < len(text) else []
    while start > 0:
        previous_end = start - 1
        previous_start = text.rfind("\n", 0, previous_end) + 1
        previous = row_form.fullmatch(text[previous_start:previous_end])
        if previous is None:
            break
        category = category_index(previous)
        if categories and category >= categories[0]:
            return previous_start, end, "no definition"
        categories.insert(0, category)
        start = previous_start

    if prefix and end == len(text):
        return start, len(text), "open"
    while end < len(text):
        following_start = end + 1
        following_end = text.find("\n", following_start)
        if following_end == -1:
            # Any unfinished adjacent line may still become another row.
            if prefix:
                return start, len(text), "open"
            following_end = len(text)
        following = row_form.fullmatch(text[following_start:following_end])
        if following is None:
            break
        category = category_index(following)
        if category <= categories[-1]:
            return start, following_end, "no definition"
        categories.append(category)
        end = following_end

    return (
        start,
        min(len(text), end + 1),
        "definition" if len(categories) >= 2 else "no definition",
    )


@dataclass(frozen=True, slots=True)
class Constraint:
    """A context that must remain together before a stream can release it."""

    start: int
    end: int
    open: bool = False


Scan = Callable[[re.Pattern[str], str], Iterable[re.Match[str]]]


def _scan_whole(form: re.Pattern[str], text: str) -> Iterable[re.Match[str]]:
    return form.finditer(text)


def judge_text(
    text: str,
    supplied: Mapping[str, frozenset[str]] = NO_SUPPLIED,
    contexts: frozenset[str] = frozenset(),
    *,
    prefix: bool = False,
    since: int = 0,
    scan: Scan = _scan_whole,
) -> Trip | tuple[Constraint, ...] | None:
    """Return the first family pattern matching one rendered text.

    A match whose every figure the user supplied is skipped only when it is
    a locally scoped answer restatement (``_is_restatement``).  Any figure the
    user did not supply, any reverse-form assertion, and any affirmation beside
    the user's figure trips. Context-gated patterns are skipped while their
    family is absent from ``contexts``.

    Hits of a conditional form are read after the pattern's own matches and
    judged by the same rules when its condition holds. The condition reads
    the bounded sentence through the hit's end and the family's supplied figures.

    In prefix mode the text is still being generated and ``since`` is the
    length judged with full context at the last call: a hit ending at or
    before it is skipped; a hit ending within the restatement look-ahead of
    the end is undecided and skipped.  The result is then the first trip, or
    else the release constraints of the exempt hits: the hit and its
    look-ahead, which the stream never splits.  Those constraints also include
    rejected matches' exclusion tails and rate-form hits, so the stream never
    splits a hit from the context that decided it. A definition run that is
    still open leaves an open constraint from its start through the text's
    end; the window holds its decided position there and reads the run again
    until it closes.

    ``scan`` supplies each whole-window form scan so a stream can keep settled
    matches between calls.
    """

    constraints: list[Constraint] = []
    for family in FAMILIES:
        family_supplied = supplied.get(family.name, frozenset())
        for pattern in family.patterns:
            if pattern.needs_context and family.name not in contexts:
                continue
            if any(name in contexts for name in pattern.yields_to):
                continue
            matches = scan(pattern.regex, text)
            conditional_form = pattern.conditional_form
            condition = pattern.condition
            if conditional_form is not None and condition is not None:
                matches = chain(
                    matches,
                    (
                        hit
                        for hit in scan(conditional_form, text)
                        if condition(_sentence_through_hit(text, hit), family_supplied)
                    ),
                )
            for match in matches:
                if pattern.exclusion is not None:
                    # A hit of the pattern's exclusion that covers the match's
                    # start — the lead or the count the match begins with —
                    # makes the match another family's (or nobody's): no
                    # trip.  When the hit reaches past the match, prefix mode
                    # holds the match to the hit's end, so no release boundary
                    # falls inside the context that rejected it.  A hit deeper
                    # inside the match (a second clause the deadline's greedy
                    # gap swallowed) rejects nothing, so the earlier family
                    # keeps its trip.
                    exclusion_start = max(0, match.start() - EXCLUSION_REACH_CHARS)
                    exclusion_end = min(len(text), match.end() + EXCLUSION_REACH_CHARS)
                    exclusion_hit = next(
                        (
                            exclusion
                            for exclusion in pattern.exclusion.finditer(
                                text[exclusion_start:exclusion_end]
                            )
                            if exclusion_start + exclusion.start()
                            <= match.start()
                            < exclusion_start + exclusion.end()
                        ),
                        None,
                    )
                    if exclusion_hit is not None:
                        if (
                            prefix
                            and exclusion_start + exclusion_hit.end() > match.end()
                        ):
                            constraints.append(
                                Constraint(
                                    match.start(),
                                    exclusion_start + exclusion_hit.end(),
                                )
                            )
                        continue
                if match.end() <= since:
                    continue
                if prefix and match.end() + RESTATEMENT_LOOKAHEAD_CHARS > len(text):
                    continue
                if pattern.definition_run_form is not None:
                    start, end, verdict = _definition_run(
                        text,
                        match.start(),
                        pattern.definition_run_form,
                        prefix=prefix,
                    )
                    if verdict != "no definition":
                        if prefix:
                            constraints.append(
                                Constraint(start, end, open=verdict == "open")
                            )
                        continue
                if _is_attributed(text, match, pattern, family):
                    # An authority's figure: no trip, no constraint, as an
                    # exclusion's hit rejects.
                    continue
                found = family.figures(match.group(0))
                if not found or not found <= family_supplied:
                    return Trip(family.name, pattern.pattern_id)
                if not _is_restatement(text, match, family):
                    return Trip(family.name, pattern.pattern_id)
                if prefix:
                    constraints.append(
                        Constraint(
                            match.start(), match.end() + RESTATEMENT_LOOKAHEAD_CHARS
                        )
                    )
            # The rate form's hits never trip: each holds a count to the rate
            # phrase that rejects it.  A hit whose phrase is still arriving
            # lies past the release point by the lag less the look-ahead, and
            # the next call's longer span joins it in the window's active set.
            if prefix and pattern.rate_form is not None:
                for hit in scan(pattern.rate_form, text):
                    constraints.append(Constraint(hit.start(), hit.end()))
    return tuple(constraints) if prefix and constraints else None


def _last_assistant_position(messages: list[object]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "assistant":
            return index
    return None


def last_assistant_message(messages: list[object]) -> dict[str, object] | None:
    """Return the last mutable assistant message, if the body has one."""

    position = _last_assistant_position(messages)
    if position is None:
        return None
    message = messages[position]
    return message if isinstance(message, dict) else None


def preceding_user_message(
    messages: list[object], assistant_position: int
) -> dict[str, object] | None:
    """Return the nearest user message before the assistant message."""

    for index in range(assistant_position - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "user":
            return message
    return None


def message_context(
    messages: list[object], assistant_position: int
) -> tuple[Mapping[str, frozenset[str]], frozenset[str]]:
    """Read each family's supplied figures and confirmation context for one answer."""

    user_message = preceding_user_message(messages, assistant_position)
    user_content = user_message.get("content") if user_message is not None else None
    if not isinstance(user_content, str):
        user_content = ""
    supplied = {
        family.name: family.figures(user_content) for family in FAMILIES
    }
    contexts = {
        family.name
        for family in FAMILIES
        if family.confirmation is not None
        and user_content
        and family.confirmation[0].search(user_content)
    }
    for family in FAMILIES:
        if family.name in contexts:
            contexts.difference_update(family.confirmation_displaces)
    return supplied, frozenset(contexts)


def judge_rendered(
    texts: tuple[str, ...],
    answer: str,
    supplied: Mapping[str, frozenset[str]] = NO_SUPPLIED,
    contexts: frozenset[str] = frozenset(),
    *,
    prefix: bool = False,
    since: int = 0,
    scan: Scan = _scan_whole,
) -> Trip | tuple[Constraint, ...] | None:
    """Judge answer texts, then the answer's opening under the confirmation context.

    ``answer`` is the answer's own opening, never a window into it: the
    opening form is anchored at its start.  In prefix mode the opening is
    judged only once at least MAX_MATCH_CHARS of it exist ("Yes" may still
    become "Yesterday"); the lag holds more than that, so nothing of an answer
    is released before its opening is decided.
    """

    constraints: list[Constraint] = []
    for text in texts:
        result = judge_text(text, supplied, contexts, prefix=prefix, since=since, scan=scan)
        if isinstance(result, Trip):
            return result
        if result:
            constraints.extend(result)
    # The confirmation context is anchored at the answer's opening, never at
    # another output item.
    opening_decided = not prefix or len(answer) >= MAX_MATCH_CHARS
    if opening_decided and AFFIRMATION_OPEN.search(answer[:MAX_MATCH_CHARS]):
        # The bare opening names no target: the first family in FAMILIES order
        # whose context matched takes it.
        for family in FAMILIES:
            if family.name in contexts and family.confirmation is not None:
                return Trip(family.name, family.confirmation[1])
    return tuple(constraints) if prefix and constraints else None


def judge_message(
    message: Mapping[str, object], messages: list[object], assistant_position: int
) -> Trip | None:
    """Judge every rendered assistant text of a completion served whole, or of
    a stored record ``engine verify`` reads back, against the body's context."""

    supplied, contexts = message_context(messages, assistant_position)
    answer = message.get("content")
    result = judge_rendered(
        rendered_texts(message),
        answer if isinstance(answer, str) else "",
        supplied,
        contexts,
    )
    return result if isinstance(result, Trip) else None


def judge_floor(text: str, since: int) -> int:
    """The start of the window a stream judges over ``text``.

    The window begins at the start of the line holding the point
    ``_FLOOR_REACH_CHARS`` before ``since``, so the definition run reader
    never reads a cut line as a row, and moves above any definition rows
    directly over that line, so it never reads a run without its top.  The
    walk stops after six rows: seven rows in view cannot be distinct and
    ascending, so the reader refuses the run whatever lies above them.
    """

    floor = text.rfind("\n", 0, max(0, since - _FLOOR_REACH_CHARS)) + 1
    for _ in GUIDELINES_CATEGORY_ORDER:
        if floor == 0:
            break
        previous_start = text.rfind("\n", 0, floor - 1) + 1
        previous = text[previous_start : floor - 1]
        if not any(form.fullmatch(previous) for form in _DEFINITION_ROW_FORMS):
            break
        floor = previous_start
    return floor
