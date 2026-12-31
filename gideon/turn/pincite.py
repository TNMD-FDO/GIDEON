"""Bind recorded reporter pages and read them for resolved citation mentions."""

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final
from unicodedata import normalize

from gideon.turn.citation import (
    BARE_MARKER,
    CanonicalSpan,
    CitationHit,
    MentionPincite,
    PageRow,
    Piece,
    PinciteBasis,
    PinciteCause,
    ResolvedTag,
    TextRun,
    is_vendor_reporter,
    remove_bare_markers,
    shown_cite,
)
from gideon.turn.quotes import (
    QuotationEntry,
    TagRun,
    opaque_sentence_text,
    quotation_run_index,
    tag_runs,
)
from gideon.turn.research import ParaphrasePinciteArm

PINCITE_RULE: Final = 3
# E98: starting number of consecutive words needed to place a paraphrase.
PARAPHRASE_RUN_WORDS: Final = 6
# E52: starting window in pages, read by the unbound count and the binding instrument.
PAGE_FIT_WINDOW: Final = 60

_NUMERIC_LABEL: Final = re.compile(r"[0-9]{1,6}")


def _first_page(tokens: Sequence[str]) -> int | None:
    if tokens and (page := tokens[-1]).isascii() and page.isdecimal():
        # A number beyond the integer conversion limit cannot fit the document's labels.
        try:
            return int(page)
        except ValueError:
            pass
    return None


def _binding_cause(hit: CitationHit) -> PinciteCause | None:
    cite = shown_cite(hit)
    if cite is None:
        return "no_reporter"
    facts = hit.page_facts
    if facts is None or facts.scheme_count == 0:
        return "no_anchor"
    first = _first_page(cite.split())
    lowest = facts.lowest_numeric_label
    if facts.scheme_count != 1 or first is None or lowest is None or not 0 <= lowest - first <= PAGE_FIT_WINDOW:
        return "unbound"
    for parallel in hit.reporter_cites + hit.own_cites:
        tokens = parallel.split()
        if is_vendor_reporter(tokens[1:-1]):
            continue
        other = _first_page(tokens)
        if other is not None and other != first and 0 <= lowest - other <= PAGE_FIT_WINDOW:
            return "unbound"
    return None


def _covered_pages(rows: Sequence[PageRow], ranges: Sequence[tuple[int, int]]) -> dict[int, str]:
    numeric = [(row, int(row.label)) for row in rows if _NUMERIC_LABEL.fullmatch(row.label)]
    pages: dict[int, str] = {}
    for start, end in ranges:
        covered = start
        for row, page in numeric:
            if row.char_start >= end:
                break
            if row.char_end <= start:
                continue
            if row.char_start > covered:
                break
            pages.setdefault(page, row.label)
            covered = max(covered, row.char_end)
        if start >= end or covered < end:
            return {}
    return pages


def _page_run_text(first: str, last: str) -> str:
    if first == last:
        return first
    if len(first) == len(last) and first[:-2] == last[:-2]:
        last = last[-2:]
    return f"{first}–{last}"


def _page_text(pages: Mapping[int, str]) -> str:
    ordered = sorted(pages)
    first = last = ordered[0]
    runs = []
    for page in ordered[1:]:
        if page != last + 1:
            runs.append(_page_run_text(pages[first], pages[last]))
            first = page
        last = page
    runs.append(_page_run_text(pages[first], pages[last]))
    return ", ".join(runs)


@dataclass(frozen=True, slots=True)
class _Word:
    text: str = field(repr=False)
    start: int = field(repr=False)
    end: int = field(repr=False)


def _words(text: str) -> list[_Word]:
    """Keep the uncut code-point bounds of each normalized word."""
    cut = remove_bare_markers(TextRun(text, tuple(match.span() for match in BARE_MARKER.finditer(text))))
    offsets: Sequence[int] = range(len(text))
    if cut.removed:
        kept: list[int] = []
        cursor = 0
        for segment in cut.segments:
            if isinstance(segment, int):
                cursor += segment
            else:
                kept.extend(range(cursor, cursor + len(segment)))
                cursor += len(segment)
        offsets = kept

    normalized = normalize("NFC", cut.text)
    starts = ends = offsets
    # Composition can shorten a word. Align the two texts by their common decomposition.
    if normalized != cut.text:
        origins = [offsets[i] for i, char in enumerate(cut.text) for _ in normalize("NFD", char)]
        first: list[int] = []
        last: list[int] = []
        cursor = 0
        for char in normalized:
            first.append(origins[cursor])
            cursor += len(normalize("NFD", char))
            last.append(origins[cursor - 1])
        starts, ends = first, last
    return [
        _Word(match.group().casefold(), starts[match.start()], ends[match.end() - 1] + 1)
        for match in re.finditer(r"[^\W_]+", normalized)
    ]


def _mention_texts(pieces: Sequence[Piece], runs: Sequence[TagRun]) -> Iterator[list[_Word]]:
    """Carry the previous mention across a wordless separator."""
    sentence = opaque_sentence_text(pieces)
    previous: list[_Word] = []
    start = 0
    for run in runs:
        previous = _words(sentence[start:run.start]) or previous
        yield previous
        start = run.start


def _runs(words: Sequence[_Word]) -> Iterator[tuple[str, ...]]:
    for i in range(len(words) - PARAPHRASE_RUN_WORDS + 1):
        yield tuple(word.text for word in words[i:i + PARAPHRASE_RUN_WORDS])


def _places(mention: Sequence[_Word], span: CanonicalSpan) -> list[tuple[int, int]]:
    """Merge all matching runs in passage order, including repeated occurrences."""
    runs = set(_runs(mention))
    if not runs:
        return []
    words = _words(span.text)
    places: list[tuple[int, int]] = []
    for i, run in enumerate(_runs(words)):
        if run in runs:
            start = span.char_start + words[i].start
            end = span.char_start + words[i + PARAPHRASE_RUN_WORDS - 1].end
            if places and start <= places[-1][1]:
                start = places.pop()[0]
            places.append((start, end))
    return places


def _read_pincite(
    hit: CitationHit, cause: PinciteCause | None, ranges: Sequence[tuple[int, int]],
    places: Sequence[tuple[int, int]],
) -> MentionPincite:
    basis: PinciteBasis = "quotation" if ranges else "passage"
    if cause is not None:
        return MentionPincite("unpinciteable", cause, basis, None)
    assert hit.page_facts is not None
    if not ranges and hit.span is not None:
        ranges = ((hit.span.char_start, hit.span.char_end),)
    pages = _covered_pages(hit.page_facts.rows, ranges)
    if places and basis == "passage":
        narrowed = _covered_pages(hit.page_facts.rows, places)
        if narrowed and narrowed.keys() != pages.keys():
            pages = narrowed
            basis = "span"
    if not pages:
        return MentionPincite("unpinciteable", "uncovered", basis, None)
    return MentionPincite("pinned" if len(pages) == 1 else "ranged", None, basis, _page_text(pages))


def read_pincites(
    pieces: Sequence[Piece], entries: Sequence[QuotationEntry], hits: Mapping[int, CitationHit],
    *, paraphrase_pincite: ParaphrasePinciteArm = "off",
) -> tuple[MentionPincite, ...]:
    """Read a pincite for each resolved tag in sentence order."""

    runs = tuple(tag_runs(pieces))
    if not runs:
        return ()
    starts = [run.start for run in runs]
    matched: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for entry in entries:
        if entry.verdict == "passed" and entry.hit_number is not None:
            index = quotation_run_index(starts, entry.end)
            matched[index, entry.hit_number].extend(entry.matched_ranges)

    bindings: dict[int, PinciteCause | None] = {}
    texts = _mention_texts(pieces, runs) if paraphrase_pincite == "on" else None
    pincites = []
    for index, run in enumerate(runs):
        mention = next(texts) if texts is not None else []
        for tag in run.tags:
            if not isinstance(tag, ResolvedTag):
                continue
            number = tag.hit.number
            hit = hits[number]
            if number not in bindings:
                bindings[number] = _binding_cause(hit)
            ranges = matched.get((index, number), ())
            places = _places(mention, hit.span) if mention and not ranges and bindings[number] is None and hit.span else ()
            pincites.append(_read_pincite(hit, bindings[number], ranges, places))
    return tuple(pincites)
