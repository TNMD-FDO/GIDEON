"""Read times and ranges from canonical transcript text and Word body blocks."""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Final, Protocol

# Layout written by Gideon Transcribe's app/core/exports.py, read on 2026-12-29.
# exempt: identity of the transcript layout rule.
TRANSCRIPT_RULE: Final = 1
# exempt: the widest hours a stamp holds, so its milliseconds stay exact in a double.
_HOURS_DIGITS: Final = 9
# A single character class, so the search for a line break cannot backtrack.
_BREAK: Final = re.compile(r"[\r\n\f]")


@dataclass(frozen=True, slots=True)
class Span:
    """Half-open character offsets in the canonical text."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Segment:
    span: Span
    seconds: int
    words: Span
    under: tuple[Span, ...]
    note: bool


@dataclass(frozen=True, slots=True)
class TextExport:
    notice: Span | None
    segments: tuple[Segment, ...]


@dataclass(frozen=True, slots=True)
class Stamp:
    seconds: int
    end: int


def stamp(line: str, start: int = 0) -> Stamp | None:
    """Read a bracketed time at start, leaving the following column to the caller."""

    if not line.startswith("[", start):
        return None
    time = _clock(line, start + 1, 2)
    if time is None or not line.startswith("]", time.end):
        return None
    return Stamp(time.seconds, time.end + 1)


def _clock(line: str, start: int, minimum: int) -> Stamp | None:
    colon = start
    while colon < len(line) and colon < start + _HOURS_DIGITS and "0" <= line[colon] <= "9":
        colon += 1
    if colon < start + minimum or colon + 6 > len(line):
        return None
    if line[colon] != ":" or line[colon + 3] != ":":
        return None
    minutes = line[colon + 1 : colon + 3]
    seconds = line[colon + 4 : colon + 6]
    digits = minutes + seconds
    if not digits.isascii() or not digits.isdigit() or minutes >= "60" or seconds >= "60":
        return None
    hours = int(line[start:colon])
    return Stamp(hours * 3600 + int(minutes) * 60 + int(seconds), colon + 6)


def _lines(text: str, start: int, stop: int | None = None) -> Iterator[Span]:
    stop = len(text) if stop is None else stop
    while start < stop:
        end = text.find("\n", start, stop)
        if end == -1:
            yield Span(start, stop)
            return
        yield Span(start, end)
        start = end + 1


def _after_facts(text: str) -> int | None:
    title = text.find("\n")
    if title < 1 or not text[:title].strip():
        return None
    end = text.find("\n", title + 1)
    if end == -1:
        return None
    uploaded = text.find(", uploaded ", title + 1, end)
    if uploaded == -1 or text.find(". Processed ", uploaded + len(", uploaded "), end) == -1:
        return None
    return end + 1


def _line_stamp(line: str) -> Stamp | None:
    offset = 4 if line.startswith("    ") else 0
    time = stamp(line, offset)
    if time is None or not line.startswith(" ", time.end):
        return None
    return time


def _talk(text: str, start: int) -> tuple[Segment, ...] | None:
    segments: list[Segment] = []
    under: list[Span] = []
    current: Segment | None = None
    # Blank lines after the last line holding text end the file, not a segment's words.
    stop = text.find("\n", len(text.rstrip()))
    for span in _lines(text, start, None if stop == -1 else stop):
        line = text[span.start : span.end]
        blank = not line.strip()
        if blank and _camera_heading(text, span.end + 1):
            break
        time = _line_stamp(line)
        if time is not None:
            if current is not None:
                segments.append(replace(current, under=tuple(under)))
                under.clear()
            note = line.startswith("    ")
            first = span.start + (4 if note else 0)
            words = Span(span.start + time.end + 1, span.end)
            current = Segment(Span(first, span.end), time.seconds, words, (), note)
            continue
        if current is None or current.note:
            return None
        words = current.words
        if line.startswith("    ") and not blank:
            under.append(span)
        elif under:
            return None
        else:
            words = Span(words.start, span.end)
        current = replace(current, span=Span(current.span.start, span.end), words=words)
    if current is None:
        return None
    segments.append(replace(current, under=tuple(under)))
    return tuple(segments)


def _camera_heading(text: str, start: int) -> bool:
    heading = "What the camera showed"
    end = start + len(heading)
    return text.startswith(heading, start) and (end == len(text) or text.startswith("\n", end))


def read_text_export(text: str) -> TextExport | None:
    """Locate the notice by its position between the header and the first talk line."""

    start = _after_facts(text)
    if start is None:
        return None
    notice = None
    blank = False
    for span in _lines(text, start):
        line = text[span.start : span.end]
        if span.start == start and line.startswith("Speakers: "):
            continue
        if not line.strip() and _camera_heading(text, span.end + 1):
            return None
        if blank and _line_stamp(line) is not None:
            segments = _talk(text, span.start)
            return TextExport(notice, segments) if segments else None
        blank = not line.strip()
        if not blank:
            notice = Span(notice.start if notice else span.start, span.end)
    return None


# exempt: the paragraphs Transcribe prints where a Word export's talk ends.
_WORD_TALK_ENDS: Final = ("This transcript has no segments.", "What the camera showed")


class WordBlock(Protocol):
    """The body fields used to locate a Word transcript."""

    @property
    def type(self) -> str: ...

    @property
    def text(self) -> str: ...

    @property
    def table(self) -> int | None: ...

    @property
    def cells(self) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class WordSegment:
    first: int
    last: int
    seconds: int
    note: bool


@dataclass(frozen=True, slots=True)
class WordExport:
    """Inclusive, zero-based block indices within the body story."""

    notice: tuple[int, int] | None
    segments: tuple[WordSegment, ...]


def _after_facts_table(blocks: Sequence[WordBlock]) -> int | None:
    first = next((i for i, block in enumerate(blocks) if block.type == "row"), None)
    if first is None or blocks[first].cells[:1] != ("Recording",):
        return None
    end = first + 1
    while end < len(blocks) and blocks[end].table == blocks[first].table:
        end += 1
    return end if blocks[end - 1].cells[:1] == ("SHA-256",) else None


def _word_talk(blocks: Sequence[WordBlock], start: int, stop: int) -> tuple[WordSegment, ...] | None:
    segments: list[WordSegment] = []
    for index in range(start, stop):
        block = blocks[index]
        if block.text in _WORD_TALK_ENDS:
            break
        if block.type != "paragraph":
            return None
        time = stamp(block.text)
        if time is None:
            if not segments or segments[-1].note:
                return None
            segments[-1] = replace(segments[-1], last=index)
            continue
        if block.text.startswith(("* ", "  "), time.end):
            note = False
        elif block.text.startswith(" ", time.end) and time.end + 1 < len(block.text):
            note = True
        else:
            return None
        segments.append(WordSegment(index, index, time.seconds, note))
    return tuple(segments) if segments else None


def read_word_export(blocks: Sequence[WordBlock]) -> WordExport | None:
    """Read the body's facts, notice and talk up to the processing record."""

    start = _after_facts_table(blocks)
    if start is None:
        return None
    last_row = next((i for i in reversed(range(start, len(blocks))) if blocks[i].type == "row"), None)
    if last_row is None:
        return None
    # The processing record's label immediately precedes its first row.
    label = last_row - 1
    while label >= start and blocks[label].table == blocks[last_row].table:
        label -= 1
    if label <= start or blocks[label].type == "row":
        return None
    notice = None
    for index in range(start, label):
        block = blocks[index]
        # With no talk before them, a camera moment is no segment and its heading no notice.
        if block.text in _WORD_TALK_ENDS:
            return None
        if block.type != "paragraph":
            continue
        if stamp(block.text) is not None:
            segments = _word_talk(blocks, index, label)
            return WordExport(notice, segments) if segments else None
        if blocks[index + 1].type != "row":
            notice = (notice[0] if notice else index, index)
    return None


@dataclass(frozen=True, slots=True)
class Cue:
    span: Span
    words: Span
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class Captions:
    cues: tuple[Cue, ...]
    skipped: int


def _milliseconds(line: str, start: int) -> tuple[int, int] | None:
    time = _clock(line, start, 1)
    if time is None or time.end + 4 > len(line) or line[time.end] not in ",.":
        return None
    end = time.end + 4
    fraction = line[time.end + 1 : end]
    if not fraction.isascii() or not fraction.isdigit():
        return None
    return time.seconds * 1000 + int(fraction), end


def _timing(line: str) -> tuple[int, int] | None:
    start = _milliseconds(line, 0)
    if start is None or not line.startswith(" --> ", start[1]):
        return None
    end = _milliseconds(line, start[1] + len(" --> "))
    if end is None or (end[1] != len(line) and line[end[1]] != " "):
        return None
    return start[0], end[0]


def _number(line: str) -> bool:
    return line.isascii() and line.isdigit()


def _line_end(text: str, start: int) -> int:
    found = _BREAK.search(text, start)
    return len(text) if found is None else found.start()


def _after_break(text: str, end: int) -> int:
    return end + 2 if text.startswith("\r\n", end) else end + 1


def opens_captions(text: str) -> bool:
    """Read the first line holding text and the line after it, before or after normalization."""

    start = 0
    end = _line_end(text, 0)
    while not text[start:end].strip():
        if end == len(text):
            return False
        start = _after_break(text, end)
        end = _line_end(text, start)
    if not _number(text[start:end]) or end == len(text):
        return False
    # The timing line follows the number after exactly one line break, as the cue reading requires.
    start = _after_break(text, end)
    return _timing(text[start : _line_end(text, start)]) is not None


def _blocks(text: str) -> Iterator[Span]:
    first = None
    end = 0
    for line in _lines(text, 0):
        if text[line.start : line.end].strip():
            if first is None:
                first = line.start
            end = line.end
        elif first is not None:
            yield Span(first, end)
            first = None
    if first is not None:
        yield Span(first, end)


def _cue(text: str, block: Span) -> Cue | None:
    lines = _lines(text, block.start, block.end)
    number = next(lines)
    timing = next(lines, None)
    if timing is None or timing.end == block.end or not _number(text[number.start : number.end]):
        return None
    times = _timing(text[timing.start : timing.end])
    if times is None or times[1] < times[0]:
        return None
    return Cue(block, Span(timing.end + 1, block.end), *times)


def read_captions(text: str) -> Captions | None:
    """Read canonical SubRip blocks, counting each block that takes no anchor."""

    if not opens_captions(text):
        return None
    cues: list[Cue] = []
    skipped = 0
    for block in _blocks(text):
        cue = _cue(text, block)
        if cue is None:
            skipped += 1
        else:
            cues.append(cue)
    return Captions(tuple(cues), skipped)
