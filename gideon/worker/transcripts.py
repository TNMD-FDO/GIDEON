"""Build time anchors over canonical transcript text."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from gideon.parse import transcript

from .documents import JSONValue


@dataclass(frozen=True, slots=True)
class TimeAnchor:
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


def _label(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def _range(span: transcript.Span) -> list[JSONValue]:
    return [span.start, span.end]


def _text_anchors(text: str, export: transcript.TextExport) -> tuple[TimeAnchor, ...]:
    anchors: list[TimeAnchor] = []
    previous = 0
    if export.notice is not None:
        assert 0 <= export.notice.start < export.notice.end <= len(text)
        previous = export.notice.end
    for segment in export.segments:
        span = segment.span
        assert previous <= span.start < span.end <= len(text)
        previous = span.end
        time = transcript.stamp(text, span.start)
        label = _label(segment.seconds)
        assert time is not None and _label(time.seconds) == label
        assert time.end + 1 == segment.words.start <= segment.words.end <= span.end
        attrs: dict[str, JSONValue] = {
            "scheme": "text",
            "rule": transcript.TRANSCRIPT_RULE,
            "start_ms": segment.seconds * 1000,
            "text": _range(segment.words),
        }
        if segment.under:
            end = segment.words.end
            for line in segment.under:
                assert end <= line.start < line.end <= span.end
                end = line.end
            attrs["under"] = [_range(line) for line in segment.under]
        if segment.note:
            attrs["note"] = True
        if export.notice is None:
            attrs["no_notice"] = True
        else:
            attrs["notice"] = _range(export.notice)
        anchors.append(TimeAnchor("tr_time", label, span.start, span.end, attrs))
    return tuple(anchors)


def _caption_anchors(text: str, captions: transcript.Captions) -> tuple[TimeAnchor, ...]:
    anchors: list[TimeAnchor] = []
    previous = 0
    for cue in captions.cues:
        span = cue.span
        assert previous <= span.start < cue.words.start < cue.words.end == span.end <= len(text)
        previous = span.end
        assert 0 <= cue.start_ms <= cue.end_ms
        attrs: dict[str, JSONValue] = {
            "scheme": "captions",
            "rule": transcript.TRANSCRIPT_RULE,
            "start_ms": cue.start_ms,
            "end_ms": cue.end_ms,
            "text": _range(cue.words),
            "no_notice": True,
        }
        anchors.append(TimeAnchor("tr_time", _label(cue.start_ms // 1000), span.start, span.end, attrs))
    return tuple(anchors)


def build_word(
    blocks: Sequence[transcript.WordBlock], ranges: Sequence[tuple[int, int]],
) -> tuple[TimeAnchor, ...]:
    """Map inclusive body block indices onto the composed text, including mark lines."""

    export = transcript.read_word_export(blocks)
    if export is None:
        return ()
    assert len(blocks) == len(ranges)
    body_end = 0
    for block, (start, end) in zip(blocks, ranges, strict=True):
        assert body_end <= start <= end and start + len(block.text) <= end
        body_end = end
    previous = 0
    notice = None
    if export.notice is not None:
        first, last = export.notice
        assert 0 <= first <= last < len(ranges)
        notice = transcript.Span(ranges[first][0], ranges[last][1])
        previous = notice.end
    anchors: list[TimeAnchor] = []
    for segment in export.segments:
        assert 0 <= segment.first <= segment.last < len(ranges)
        start = ranges[segment.first][0]
        end = ranges[segment.last][1]
        assert previous <= start < end <= body_end
        previous = end
        opening = blocks[segment.first].text
        time = transcript.stamp(opening)
        label = _label(segment.seconds)
        assert time is not None and _label(time.seconds) == label
        # A segment's words follow its mark column and a space; a note's follow one space.
        words = start + time.end + (1 if segment.note else 2)
        assert words <= start + len(opening)
        attrs: dict[str, JSONValue] = {
            "scheme": "word",
            "rule": transcript.TRANSCRIPT_RULE,
            "start_ms": segment.seconds * 1000,
            "text": [words, start + len(opening)],
        }
        if segment.last > segment.first:
            attrs["under"] = [list(ranges[index]) for index in range(segment.first + 1, segment.last + 1)]
        if segment.note:
            attrs["note"] = True
        if notice is None:
            attrs["no_notice"] = True
        else:
            attrs["notice"] = _range(notice)
        anchors.append(TimeAnchor("tr_time", label, start, end, attrs))
    return tuple(anchors)


def build_text(text: str) -> tuple[tuple[TimeAnchor, ...], tuple[tuple[str, int], ...]]:
    """Return time anchors and ready counts for a recognized text layout."""

    export = transcript.read_text_export(text)
    if export is not None:
        anchors = _text_anchors(text, export)
        notes = sum(segment.note for segment in export.segments)
        return anchors, (("tr_times", len(anchors)), ("tr_notes", notes))
    captions = transcript.read_captions(text)
    if captions is None:
        return (), ()
    anchors = _caption_anchors(text, captions)
    return anchors, (("tr_times", len(anchors)), ("tr_notes", 0), ("tr_skipped", captions.skipped))
