"""The long-context@1 definition, shared by the slice's runner and its kit.

A case names one answer opinion and an ordered list of filler opinions, each
by source id and canonical text SHA-256, with a depth share strictly between
0 and 1, a kind, and the fact code checks. No opinion text is committed.

Kinds. ``statute`` asks which opinion cites a United States Code section,
printed as ``<title> U.S.C. § <section>`` from a ``/us/usc/t<title>/s<section>``
citation key alone; any other key shape is refused. ``date`` asks the decided
date of the opinion holding a quoted sentence, its expected fact an ISO date.
``source`` asks which opinion holds a quoted sentence. A quote is cut from the
answer opinion's verified text by the case's half-open character offsets, and
is whole: it starts at a paragraph start or after a sentence's end and
whitespace, ends in ``.``, ``!``, or ``?`` followed by whitespace or the text's
end, stays inside one paragraph (paragraphs part at a blank line), and runs
``MIN_SENTENCE_CHARS`` to ``MAX_SENTENCE_CHARS`` characters.

Labels. An opinion's label is ``LC`` and the first ten uppercase hex digits of
SHA-256 over the UTF-8 case id, a NUL, and the source id, so it never moves
with the filler count. A case whose labels are not all distinct is refused.

The prompt. A fixed system text, then one user message: the fixed preface, the
opinion blocks, the question, and one answer line, joined by blank lines. A
block is the heading ``[<label>] <case name> | <court name> | <decided date>``,
`` (excerpt)`` appended for a cut filler, then a newline and the text.

Placement. The answer block stands before the first sent filler at which the
fillers' running character count passes the depth share of their total, so it
keeps its relative depth at every length. The depth reached is the token count
of the system text and the user message up to the answer's heading over the
whole prompt's count.

The band. The target is the smaller of the length and the served window less
``ANSWER_RESERVE_TOKENS`` and the caller's sizing margin; the floor is the
caller's fill share of the target, both inclusive.

The cut. A length sends a prefix of the case's available fillers, in order,
skipping those the caller could not supply. Only the last sent filler may be
cut, at a paragraph end; the answer opinion is never cut. The assembler counts
whole prompts with the caller's tokenizer, within the caller's round bound, and
stops ``haystack-short`` when every filler is under the floor,
``band-unreached`` when the rounds run out, or ``tokenize-failed``.

The reading. A reply whose finish reason is ``length`` reads ``answer-cut``.
A label answer is ``right`` when the only sent labels it holds are the answer
opinion's; a date answer when the only valid dates it holds are the expected
one. Dates are read as ``YYYY-MM-DD``, ``March 4, 2001``, and ``4 March 2001``,
the month in English in any case, whole or in three letters (``Sept`` too),
an abbreviation's period and the comma optional. A value repeated counts
once; two distinct values read ``ambiguous``, none ``wrong``. Only ``right``
scores 1. No text bearing type prints its text in a ``repr``.
"""

import hashlib
import re
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Final, Literal

DEFINITION_ID: Final[str] = "long-context@1"
SUITE: Final[str] = "long-context"
CATEGORY: Final[str] = "find"
KINDS: Final[tuple[str, ...]] = ("statute", "date", "source")
# exempt: ruling (k)'s lengths
LENGTHS: Final[Mapping[str, int]] = {
    "long-context-128k": 131_072,
    "long-context": 262_144,
    "long-context-512k": 524_288,
    "long-context-1m": 1_048_576,
}
# exempt: an instrument's bound
ANSWER_RESERVE_TOKENS: Final[int] = 64
# exempt: an instrument's bound
MIN_SENTENCE_CHARS: Final[int] = 80
MAX_SENTENCE_CHARS: Final[int] = 400
# exempt: a starting guess the sizing rounds correct
_CHARS_PER_TOKEN_GUESS: Final[int] = 4

_SYSTEM = "Use only the supplied opinions. Give just the requested answer."
_PREFACE = "Read the following court opinions and answer the question at the end."
_SECTION = re.compile(r"/us/usc/t([0-9]+)/s([0-9]{1,6}[A-Za-z]{0,2}(?:-[0-9]{1,6}[A-Za-z]{0,2})?)")
_PARAGRAPH = re.compile(r"\n[ \t]*\n\s*")
_SENTENCE = re.compile(r"\s*(\S.*?[.!?])(?=\s|$)", re.DOTALL)
_LABEL = re.compile(r"\bLC[0-9A-F]{10}\b")

type Messages = list[dict[str, str]]
type Problem = Literal["haystack-short", "band-unreached", "tokenize-failed"]
type Tokenizer = Callable[[Messages], int | Literal["tokenize-failed"]]


@dataclass(frozen=True, slots=True)
class OpinionRef:
    source_id: str
    sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class Case:
    id: str
    kind: str
    depth: float
    answer: OpinionRef
    start: int | None
    end: int | None
    key: str | None
    expected: str | None
    fillers: tuple[OpinionRef, ...]

    def __repr__(self) -> str:
        return f"Case(id={self.id!r}, answer={self.answer.source_id!r}, fillers={len(self.fillers)})"


@dataclass(frozen=True, slots=True, repr=False)
class Opinion:
    label: str
    case_name: str
    court_name: str
    decided_date: str
    text: str

    def __repr__(self) -> str:
        return f"Opinion(label={self.label!r}, chars={len(self.text)})"


@dataclass(frozen=True, slots=True, repr=False)
class SizedPrompt:
    messages: Messages
    sent: tuple[Opinion, ...]
    cut: bool
    skipped: int
    rounds: int
    tokens: int
    floor: int
    target: int
    depth_reached: float

    def __repr__(self) -> str:
        return f"SizedPrompt(opinions={len(self.sent)}, tokens={self.tokens})"


@dataclass(frozen=True, slots=True)
class Reading:
    word: str
    score: int


def label(case_id: str, source_id: str) -> str:
    digest = hashlib.sha256(f"{case_id}\0{source_id}".encode()).hexdigest()
    return "LC" + digest[:10].upper()


def section(key: str) -> str:
    match = _SECTION.fullmatch(key)
    if not match:
        raise ValueError("expected a United States Code section key")
    return f"{match[1]} U.S.C. § {match[2]}"


def read_case(row: Mapping[str, Any]) -> Case:
    """Read a decoded case line. The loader owns the common fields and id patterns."""
    answer = row["answer"]
    kind = row["kind"]
    depth = row["depth"]
    if kind not in KINDS or type(depth) not in (int, float) or not 0 < depth < 1:
        raise ValueError("invalid kind or depth")
    fields = {"source_id", "sha256"}
    if kind == "statute":
        fields.add("key")
        section(answer["key"])
    else:
        fields.update(("start", "end"))
        start, end = answer["start"], answer["end"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            raise ValueError("invalid sentence offsets")
    if set(answer) != fields:
        raise ValueError("unexpected answer fields")
    expected = row["expected"]
    if kind == "date":
        if date.fromisoformat(expected).isoformat() != expected:
            raise ValueError("expected an ISO date")
    elif expected is not None:
        raise ValueError("unexpected fact")
    fillers = tuple(OpinionRef(**item) for item in row["fillers"])
    ref = OpinionRef(answer["source_id"], answer["sha256"])
    labels = {label(row["id"], item.source_id) for item in (ref, *fillers)}
    if len(labels) != len(fillers) + 1:
        raise ValueError("duplicate opinion or label collision")
    return Case(row["id"], kind, depth, ref, answer.get("start"), answer.get("end"),
                answer.get("key"), expected, fillers)


def sentences(text: str) -> Iterator[tuple[int, int]]:
    """Yield eligible offsets for both the draw and the committed quote check."""
    offset = 0
    for boundary in _PARAGRAPH.finditer(text):
        yield from _paragraph_sentences(text, offset, boundary.start())
        offset = boundary.end()
    yield from _paragraph_sentences(text, offset, len(text))


def _paragraph_sentences(text: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    while match := _SENTENCE.match(text, start, end):
        start = match.end()
        if MIN_SENTENCE_CHARS <= match.end() - match.start(1) <= MAX_SENTENCE_CHARS:
            yield match.span(1)


def question(case: Case, text: str) -> str:
    if case.kind == "statute":
        assert case.key is not None
        return f"Which opinion cites {section(case.key)}?"
    if case.start is None or case.end is None or (case.start, case.end) not in sentences(text):
        raise ValueError("invalid sentence range")
    quote = text[case.start:case.end]
    if case.kind == "date":
        return f'On what date was the opinion containing this sentence decided?\n"{quote}"'
    return f'Which opinion contains this sentence?\n"{quote}"'


def block(opinion: Opinion, *, excerpt: bool = False) -> str:
    heading = f"[{opinion.label}] {opinion.case_name} | {opinion.court_name} | {opinion.decided_date}"
    if excerpt:
        heading += " (excerpt)"
    return f"{heading}\n{opinion.text}"


def placement(fillers: Sequence[Opinion], depth: float) -> int:
    threshold = depth * sum(len(item.text) for item in fillers)
    running = 0
    for index, item in enumerate(fillers):
        running += len(item.text)
        if running > threshold:
            return index
    return len(fillers)


def _messages(user: str) -> Messages:
    return [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}]


def prompt(case: Case, answer: Opinion, fillers: Sequence[Opinion], *, cut: bool = False) -> Messages:
    blocks = [block(item, excerpt=cut and i == len(fillers) - 1) for i, item in enumerate(fillers)]
    blocks.insert(placement(fillers, case.depth), block(answer))
    instruction = "Reply with the date (YYYY-MM-DD)." if case.kind == "date" else "Reply with the opinion label."
    return _messages("\n\n".join([_PREFACE, *blocks, question(case, answer.text), instruction]))


def band(length: int, window: int, *, margin: int, fill_share: float) -> tuple[int, int]:
    target = min(length, window - ANSWER_RESERVE_TOKENS - margin)
    return int(target * fill_share), target


def assemble(
    case: Case,
    opinions: Mapping[str, Opinion],
    length: int,
    window: int,
    tokenize: Tokenizer,
    *,
    margin: int,
    fill_share: float,
    round_bound: int,
) -> SizedPrompt | Problem:
    """Size an ordered prefix by interpolating between measured paragraph ends."""
    floor, target = band(length, window, margin=margin, fill_share=fill_share)
    answer = opinions[case.answer.source_id]
    fillers = [opinions[r.source_id] for r in case.fillers if r.source_id in opinions]
    skipped = len(case.fillers) - len(fillers)

    # Each legal prefix has a character position, a filler count and a final body end.
    ends = [(0, 0, 0)]
    base = 0
    for number, item in enumerate(fillers, 1):
        base += len(block(item)) - len(item.text) + 2
        for match in _PARAGRAPH.finditer(item.text):
            if match.start():
                ends.append((base + match.start(), number, match.start()))
        base += len(item.text)
        ends.append((base, number, len(item.text)))

    low, high = 0, len(ends) - 1
    # Start near a typical characters-per-token share so a short length counts no long prefix.
    index = bisect_left(ends, _CHARS_PER_TOKEN_GUESS * target, hi=high, key=lambda entry: entry[0])
    lower_chars = lower_tokens = 0
    upper_chars = upper_tokens = 0
    for rounds in range(1, round_bound + 1):
        chars, sent, end = ends[index]
        chosen = fillers[:sent]
        cut = bool(sent and end < len(chosen[-1].text))
        if cut:
            chosen[-1] = replace(chosen[-1], text=chosen[-1].text[:end])
        messages = prompt(case, answer, chosen, cut=cut)
        count = tokenize(messages)
        if isinstance(count, str):
            return count
        if floor <= count <= target:
            position = placement(chosen, case.depth)
            prefix = _PREFACE + "\n\n" + "".join(block(item) + "\n\n" for item in chosen[:position])
            before = tokenize(_messages(prefix))
            if isinstance(before, str):
                return before
            chosen.insert(position, answer)
            return SizedPrompt(messages, tuple(chosen), cut, skipped, rounds, count,
                               floor, target, before / count)
        if count < floor:
            if index == len(ends) - 1:
                return "haystack-short"
            low = index + 1
            lower_chars, lower_tokens = chars, count
        else:
            high = index - 1
            upper_chars, upper_tokens = chars, count
        if low > high:
            break
        middle = (floor + target) / 2
        if upper_tokens:
            share = (middle - lower_tokens) / (upper_tokens - lower_tokens)
            estimate = lower_chars + share * (upper_chars - lower_chars)
        else:
            estimate = chars * middle / max(count, 1)
        index = min(high, bisect_left(ends, estimate, low, high + 1, key=lambda entry: entry[0]))
    return "band-unreached"


def _reading(values: set[str], expected: str, finish_reason: str | None) -> Reading:
    if finish_reason == "length":
        return Reading("answer-cut", 0)
    if len(values) > 1:
        return Reading("ambiguous", 0)
    if values == {expected}:
        return Reading("right", 1)
    return Reading("wrong", 0)


def read_label(reply: str, finish_reason: str | None, expected: str, sent: Sequence[Opinion]) -> Reading:
    labels = set(_LABEL.findall(reply)).intersection(item.label for item in sent)
    return _reading(labels, expected, finish_reason)


_MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
_MONTH_NUMBER = {name.lower(): i for i, name in enumerate(_MONTHS, 1)}
_MONTH_NUMBER.update({name[:3].lower(): i for i, name in enumerate(_MONTHS, 1)})
_MONTH_NUMBER["sept"] = 9
_MONTH = "|".join(re.escape(name) + (r"\.?" if len(name) == 3 or name == "sept" else "") for name in _MONTH_NUMBER)
_DATE = re.compile(
    rf"\b(?:([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})|"
    rf"(?:({_MONTH})\s+([0-9]{{1,2}})|([0-9]{{1,2}})\s+({_MONTH})),?\s+([0-9]{{4}}))\b", re.I,
)


def read_date(reply: str, finish_reason: str | None, expected: str) -> Reading:
    dates = set()
    for match in _DATE.finditer(reply):
        try:
            if match[1]:
                value = date.fromisoformat(match[1])
            else:
                month = _MONTH_NUMBER[(match[2] or match[5]).lower().rstrip(".")]
                value = date(int(match[6]), month, int(match[3] or match[4]))
        except ValueError:
            continue
        dates.add(value.isoformat())
    return _reading(dates, expected, finish_reason)
