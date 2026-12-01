"""Bind recorded reporter pages and read them for resolved citation mentions."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Final

from gideon.turn.citation import (
    CitationHit,
    MentionPincite,
    PageRow,
    Piece,
    PinciteBasis,
    PinciteCause,
    ResolvedTag,
    is_vendor_reporter,
    shown_cite,
)
from gideon.turn.quotes import QuotationEntry, quotation_run_index, tag_runs

PINCITE_RULE: Final = 1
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
    for parallel in hit.reporter_cites:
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


def _read_pincite(
    hit: CitationHit, cause: PinciteCause | None, ranges: Sequence[tuple[int, int]],
) -> MentionPincite:
    basis: PinciteBasis = "quotation" if ranges else "passage"
    if cause is not None:
        return MentionPincite("unpinciteable", cause, basis, None)
    assert hit.page_facts is not None
    if not ranges and hit.span is not None:
        ranges = ((hit.span.char_start, hit.span.char_end),)
    pages = _covered_pages(hit.page_facts.rows, ranges)
    if not pages:
        return MentionPincite("unpinciteable", "uncovered", basis, None)
    return MentionPincite("pinned" if len(pages) == 1 else "ranged", None, basis, _page_text(pages))


def read_pincites(
    pieces: Sequence[Piece], entries: Sequence[QuotationEntry], hits: Mapping[int, CitationHit],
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
    pincites = []
    for index, run in enumerate(runs):
        for tag in run.tags:
            if not isinstance(tag, ResolvedTag):
                continue
            number = tag.hit.number
            hit = hits[number]
            if number not in bindings:
                bindings[number] = _binding_cause(hit)
            pincites.append(_read_pincite(hit, bindings[number], matched.get((index, number), ())))
    return tuple(pincites)
