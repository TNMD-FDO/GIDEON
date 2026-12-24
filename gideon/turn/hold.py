"""Check Legal answer sentences and release by paragraph or sentence once a source claim passes."""

import re
from collections import ChainMap, Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from itertools import accumulate, chain
from types import MappingProxyType
from typing import Final, Literal, get_args

from gideon.extraction.grammar import extract
from gideon.turn import details, freeform, links
from gideon.turn.citation import (
    CitationHit,
    CitationRenderer,
    CitationUse,
    FailedTag,
    GateReport,
    Piece,
    PlacedCitation,
    RenderedSentence,
    ResolvedTag,
    TagFailureReason,
    TagReader,
    TagTally,
    TextPiece,
)
from gideon.turn.events import SentenceShown
from gideon.turn.kinds import (
    KIND_RULE,
    Classification,
    DetailType,
    FigureDetail,
    SentenceKind,
    classify_sentence,
    read_sentence_details,
)
from gideon.turn.lean import LEAN_RULE, LEAN_SHAPES, LeanReader, LeanShape
from gideon.turn.notice import (
    LEANED_ON_REMOVED,
    NOTHING_SURVIVES_NOTICE,
    REMOVAL_NOTICE,
    VERIFYING_PLACEHOLDER,
    RemovalReason,
    removal_reason,
)
from gideon.turn.pincite import read_pincites
from gideon.turn.quotes import (
    QuotationEntry,
    QuoteFailureReason,
    TagRun,
    folded_prose,
    folded_quotation_pieces,
    opaque_sentence_text,
    pending_quotation,
    quotation_ranges,
    quotation_run_index,
    read_quotation_state,
    read_quotations,
    tag_runs,
)
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    ANALYSIS_REPAIR_ARMS,
    RELEASE_UNIT,
    RESEARCH_CONFIG,
    AnalysisRepairArm,
    ReleaseUnit,
    valid_analysis_repair,
    valid_release_unit,
)

SENTENCE_RULE: Final = 4
# exempt: bounds the row's held-sentence entries.
HOLD_ENTRY_LIMIT: Final = 128

_ABBREVIATIONS: Final = frozenset({
    "al", "app", "art", "cf", "cir", "co", "corp", "dept", "dr", "e.g", "etc", "fig", "hon", "i.e", "id",
    "inc", "jr", "l.ed", "mr", "mrs", "ms", "no", "nos", "prof", "s.ct", "sec", "sr", "st", "supp", "u.s",
    "v", "vs",
})
# A month's abbreviation keeps the day that follows it, so a date reads as one detail; before any
# other word its period may still end the sentence.
_MONTHS: Final = frozenset({"jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"})
# A day or a year after the month, unless a code's or reporter's abbreviation follows it, as one
# follows a citation's title or volume number.
_MONTH_CONTINUES: Final = re.compile(
    r"\s*((?:[0-9]{1,2}(?:st|nd|rd|th)?|[0-9]{4}))(?!\w)(?!\s+(?:[A-Z]\.|Fed\.|USC\b|CFR\b|USSG\b))"
)
_LINE_PARTS: Final = re.compile(r"[^\r\n]+|\r\n?|\n")
_TERMINAL: Final = re.compile(r"""(?P<mark>[.!?…]+)["'’”)\]}]*""")
_LIST_MARKER: Final = re.compile(r"^\s*[0-9]+\.(?=\s)")
_OPENING_MARKS: Final = "\"'“‘([{*_"
# exempt: a display word length that no check reads.
_QUOTATION_ABBREVIATION_WORD_LENGTH: Final = 5

type _Atom = str | ResolvedTag | FailedTag
type HeldEnd = Literal["repaired", "removed"]
# exempt: the two dispositions for a failed check.
type CheckEnd = Literal["repair", "remove"]
type _ReleaseState = Literal["shown", "waiting", "held", "removed"]
type _FinalState = Literal["shown"] | HeldEnd


@dataclass(frozen=True, slots=True)
class Position:
    """One-based paragraph and sentence coordinates in the answer."""

    paragraph: int
    sentence: int


@dataclass(frozen=True, slots=True)
class FigureReading:
    """A figure's type, typed offsets, following tag run, and support verdict."""

    figure_type: details.FigureType
    span: details.Span
    tag_run: TagRun = field(repr=False)
    verdict: Literal["passage_or_record", "user", "unmatched"] | None


@dataclass(frozen=True, slots=True)
class DetailReading:
    """A sentence's judged figures and counts for the two measures."""

    figures: tuple[FigureReading, ...] = ()
    names_read: int = 0
    names_unmatched: int = 0
    number_words_read: int = 0
    number_words_passages_lack: int = 0
    number_words_all_sources_lack: int = 0


@dataclass(frozen=True, slots=True)
class Sentence:
    """One sentence in the model's own text with its tags, quotations, and detail reading."""

    position: Position
    pieces: tuple[Piece, ...]
    quotations: tuple[QuotationEntry, ...] = ()
    details: DetailReading = DetailReading()

    @property
    def text(self) -> str:
        """Return the model's own sentence, including any tags as typed."""

        return "".join(piece.text for piece in self.pieces)


def _preceding_word(line: str, mark: int) -> str:
    start = mark
    while start and (line[start - 1].isalpha() or line[start - 1] == "."):
        start -= 1
    return line[start:mark].lstrip(".").casefold()


def _abbreviated(line: str, mark: int) -> bool:
    word = _preceding_word(line, mark)
    if word in _MONTHS:
        day = _MONTH_CONTINUES.match(line, mark + 1)
        # A number that opens a citation the extraction grammar reads is its title, never the month's day.
        return day is not None and not any(obj.start == day.start(1) - mark - 1 for obj in extract(line[mark + 1:]))
    return len(word) == 1 or word in _ABBREVIATIONS


def _opening(line: str, start: int) -> bool:
    # Case and digits give a conservative cue after any opening quotes or markup.
    while start < len(line) and line[start] in _OPENING_MARKS:
        start += 1
    return start < len(line) and (line[start].isupper() or line[start].isdigit())


def _whole_quotation(words: str) -> bool:
    """Read a quotation for a complete sentence or an interior sentence break."""

    words = words.strip()
    if "\n" in words or "\r" in words:
        return True
    for match in _TERMINAL.finditer(words):
        mark, end = match.span()
        period = match["mark"] == "."
        if period and _abbreviated(words, mark):
            continue
        if end == len(words):
            return _opening(words, 0)

        opening = end
        while opening < len(words) and words[opening].isspace():
            opening += 1
        if opening == end or not _opening(words, opening):
            continue
        if period:
            start = mark
            while start and words[start - 1].isalpha():
                start -= 1
            if 0 < mark - start <= _QUOTATION_ABBREVIATION_WORD_LENGTH and words[start].isupper():
                continue
        return True
    return False


def _opaque_atoms(atoms: Sequence[_Atom]) -> str:
    # Tags occupy one position each, regardless of the punctuation or whitespace they contain.
    return "".join(atom if isinstance(atom, str) else "\0" for atom in atoms)


def _boundaries(atoms: list[_Atom]) -> Iterator[int]:
    line = _opaque_atoms(atoms)
    list_marker = _LIST_MARKER.match(line)
    pairs = ((start, end) for start, end, closed in quotation_ranges(line) if closed)
    pair = next(pairs, None)
    for match in _TERMINAL.finditer(line):
        end = match.end()
        while pair is not None and end >= pair[1]:
            pair = next(pairs, None)
        if pair is not None and pair[0] < end:
            continue
        if list_marker and end == list_marker.end():
            continue
        if match["mark"] == "." and _abbreviated(line, match.start()):
            continue
        position = end
        while position < len(line):
            atom = atoms[position]
            if not isinstance(atom, str):
                end = position + 1
            elif not atom.isspace():
                break
            position += 1
        if position > end and _opening(line, position):
            yield end
    yield len(atoms)


def _pieces(atoms: list[_Atom]) -> tuple[Piece, ...]:
    pieces: list[Piece] = []
    plain: list[str] = []
    for atom in atoms:
        if isinstance(atom, str):
            plain.append(atom)
        else:
            if plain:
                pieces.append(TextPiece("".join(plain)))
                plain.clear()
            pieces.append(atom)
    if plain:
        pieces.append(TextPiece("".join(plain)))
    return tuple(pieces)


def _sentence_pieces(atoms: list[_Atom]) -> Iterator[tuple[Piece, ...]]:
    start = 0
    for end in _boundaries(atoms):
        yield _pieces(atoms[start:end])
        start = end


class _LineReader:
    def __init__(self) -> None:
        self._atoms: list[_Atom] = []
        self._after_cr = False
        self._held: list[list[_Atom]] = []
        self._pending: int | None = None

    def _close(self) -> list[_Atom]:
        atoms, self._atoms = self._atoms, []
        self._after_cr = False
        return atoms

    def _hold_or_yield(self, atoms: list[_Atom]) -> Iterator[list[_Atom]]:
        if sum(len(atom if isinstance(atom, str) else atom.text) for atom in atoms) <= freeform.READ_CHAR_LIMIT:
            self._pending = pending_quotation(_opaque_atoms(atoms))
            if self._pending is not None:
                self._held.append(atoms)
                return
        yield atoms

    def _settle(self, line: list[_Atom]) -> Iterator[list[_Atom]]:
        """Settle a physical line, replaying from the next logical line when necessary."""

        if not self._held:
            yield from self._hold_or_yield(line)
            return

        held, self._held = self._held, []
        pending, self._pending = self._pending, None
        atoms = [*chain.from_iterable(held), *line]
        text = _opaque_atoms(atoms)
        line_start = len(atoms) - len(line)
        tag = text.find("\0", line_start)
        length = sum(len(atom if isinstance(atom, str) else atom.text) for atom in atoms)
        offset = 0
        # Replay yields one logical line at a time. The remaining held lines had
        # no tags, so an opening still pending at their last end never settled
        # at an intervening end. Read each remaining suffix once to keep replay
        # work bounded.
        for index, first in enumerate(held):
            if index:
                pending = pending_quotation(_opaque_atoms(first))
            if pending is not None and length <= freeform.READ_CHAR_LIMIT:
                if tag != -1:
                    if (index == 0 or pending_quotation(text[offset:line_start]) == pending) and any(
                        start == pending and closed and line_start - offset < end <= tag - offset
                        for start, end, closed in quotation_ranges(text[offset:])
                    ):
                        # The joined line can itself end in a new pending quotation.
                        yield from self._hold_or_yield(atoms[offset:])
                        return
                elif pending_quotation(text[offset:]) == pending:
                    self._held = [*held[index:], line]
                    self._pending = pending
                    return
            offset += len(first)
            length -= sum(len(atom if isinstance(atom, str) else atom.text) for atom in first)
            yield first
        yield from self._hold_or_yield(line)

    def feed(self, pieces: Iterable[Piece], *, finish: bool = False) -> Iterator[list[_Atom]]:
        for piece in pieces:
            if isinstance(piece, TextPiece):
                for part in _LINE_PARTS.findall(piece.text):
                    if self._after_cr:
                        if part == "\n":
                            self._atoms.append(part)
                            yield from self._settle(self._close())
                            continue
                        yield from self._settle(self._close())
                    self._atoms.extend(part)
                    if part.endswith("\n"):
                        yield from self._settle(self._close())
                    self._after_cr = part == "\r"
            else:
                if self._after_cr:
                    yield from self._settle(self._close())
                self._atoms.append(piece)
        if finish:
            if self._atoms:
                yield from self._settle(self._close())
            # Only the first held logical line can have a tag. At the end there
            # can be no further join, so replay the held lines in their order.
            held, self._held = self._held, []
            self._pending = None
            yield from held

    def provisional(self, pieces: Iterable[Piece]) -> tuple[list[_Atom], int, bool]:
        """Read through the next line end, retaining the number of atoms already received."""

        reader = copy(self)
        reader._atoms = self._atoms.copy()
        reader._held = self._held.copy()
        closed = next(reader.feed(pieces), None)
        received = len(self._atoms) if self._pending is None else self._pending
        return (reader.atoms if closed is None else closed.copy()), received, closed is not None

    @property
    def atoms(self) -> list[_Atom]:
        """The received atoms of the held lines and the open physical line."""

        return [*chain.from_iterable(self._held), *self._atoms] if self._held else self._atoms


def _blank_line(atoms: list[_Atom]) -> bool:
    return all(isinstance(atom, str) and atom.isspace() for atom in atoms)


@dataclass(frozen=True, slots=True)
class CheckFailure:
    """One gate failure reason and the hit numbers it concerns."""

    reason: str
    hit_numbers: tuple[int, ...]
    ordinal: int | None = None


@dataclass(frozen=True, slots=True)
class Evidence:
    """The final-set hits and the citation evidence and finder for the turn."""

    hits: Mapping[int, CitationHit]
    citation_evidence: freeform.CitationEvidence = field(repr=False)
    finder: freeform.Finder = field(repr=False)


type _RewriteCondition = Callable[[Sentence, Sequence[CheckFailure], Sequence[Sentence], Evidence], bool]


@dataclass(frozen=True, slots=True)
class Check:
    """One required sentence check, with its evidence input and failure vocabulary."""

    id: str
    run: Callable[[Sentence, Evidence, Classification, freeform.SentenceReading], tuple[CheckFailure, ...]]
    end: CheckEnd
    reasons: tuple[str, ...] = ()
    tally: Callable[[Sentence, Evidence, freeform.SentenceReading], Mapping[str, int]] | None = None
    tally_words: tuple[str, ...] = ()
    rewrite_condition: _RewriteCondition | None = None


def _quoted_link(finding: links.LinkFinding, text: str, quote: QuotationEntry, evidence: Evidence) -> bool:
    """Admit a whole link form that occurs verbatim in a passed quotation's matched passage text."""

    start, end = finding.span
    if (
        quote.verdict != "passed" or not (quote.start <= start and end <= quote.end)
        or any(start < right and left < end for left, right in quote.alteration_spans)
    ):
        return False
    typed = text[start:end]
    if finding.reason != "address" and not links.whole_angle_autolink(typed):
        return False
    assert quote.hit_number is not None
    span = evidence.hits[quote.hit_number].span
    assert span is not None
    # The passage's own form must be the same whole form: a quotation ending inside a longer
    # address has the passage's characters and a different destination. The passage's forms are
    # read apart, so an address inside its angle autolink is still an address.
    return any(
        span.text[left:right] == typed
        and any(span.char_start + left >= low and span.char_start + right <= high for low, high in quote.matched_ranges)
        for left, right in (passage.span for passage in links.read_forms(span.text))
    )


type _LinkVerdict = Literal["quoted", "user_held", "held"]


def _link_readings(sentence: Sentence, evidence: Evidence) -> Iterator[tuple[links.LinkFinding, _LinkVerdict]]:
    """Read the typed sentence with each tag opaque, then the text the reader is shown.

    Removing resolved tags, the whitespace before them, and bare markers can join text into a form
    neither side held, so a form the shown text holds that the typed reading did not is held.
    """

    text = opaque_sentence_text(sentence.pieces)
    addresses = evidence.citation_evidence.user_details.addresses
    typed_forms: Counter[str] = Counter()
    for finding in links.read_links(text):
        start, end = finding.span
        typed_forms[text[start:end]] += 1
        if any(_quoted_link(finding, text, quote, evidence) for quote in sentence.quotations):
            yield finding, "quoted"
        elif finding.reason == "address" and finding.address in addresses:
            yield finding, "user_held"
        else:
            yield finding, "held"
    shown = CitationRenderer().render(sentence.pieces).text
    for finding in links.read_links(shown):
        start, end = finding.span
        if typed_forms[shown[start:end]] > 0:
            typed_forms[shown[start:end]] -= 1
        else:
            yield finding, "held"


def _web_link(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    reasons = dict.fromkeys(finding.reason for finding, verdict in _link_readings(sentence, evidence) if verdict == "held")
    return tuple(CheckFailure(reason, ()) for reason in reasons)


def _link_tally(sentence: Sentence, evidence: Evidence, reading: freeform.SentenceReading) -> Mapping[str, int]:
    counts: Counter[str] = Counter(verdict for _, verdict in _link_readings(sentence, evidence))
    return {**counts, "read": sum(counts.values())}


def _tag_resolution(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    """Collect failures already resolved against the evidence by the reader."""

    reasons: dict[str, list[int]] = {}
    for piece in sentence.pieces:
        if isinstance(piece, FailedTag):
            reason = piece.entry.reason
            assert reason is not None
            numbers = reasons.setdefault(reason, [])
            if piece.entry.number is not None:
                numbers.append(piece.entry.number)
    return tuple(CheckFailure(reason, tuple(numbers)) for reason, numbers in reasons.items())


def _user_fact(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    if classification.kind == "user_fact":
        return tuple(CheckFailure(reason, ()) for reason in classification.unmatched_types)
    return ()


def _analysis_rule(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    if classification.kind == "analysis":
        return tuple(CheckFailure(reason, ()) for reason in classification.unmatched_types)
    return ()


def _quote_verbatim(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    return tuple(
        CheckFailure(entry.reason, entry.tag_numbers, entry.ordinal)
        for entry in sentence.quotations if entry.reason is not None
    )


def _quote_tally(sentence: Sentence, evidence: Evidence, reading: freeform.SentenceReading) -> Mapping[str, int]:
    counts: Counter[str] = Counter(entry.reason or entry.verdict for entry in sentence.quotations)
    return {**counts, "read": len(sentence.quotations)}


def _quote_rewrite(
    held: Sentence, failures: Sequence[CheckFailure], rewrites: Sequence[Sentence], evidence: Evidence,
) -> bool:
    quoted: set[str] = set()
    for sentence in rewrites:
        entries = sentence.quotations
        if any(entry.verdict != "passed" for entry in entries):
            return False
        if not entries and any(quotation_ranges(sentence.text)):
            # An untagged quotation in a rewrite has no passage that verifies it.
            return False
        for entry in entries:
            quoted.update(folded_quotation_pieces(sentence.pieces, entry))
    if not quoted:
        return False

    prose = tuple(folded_prose(sentence.pieces for sentence in rewrites))
    failed = {failure.ordinal for failure in failures}
    for entry in held.quotations:
        if entry.ordinal not in failed:
            continue
        pieces = folded_quotation_pieces(held.pieces, entry)
        if not pieces:
            # A quotation without words cannot be checked against the rewrite's prose.
            return False
        if not all(
            any(piece in verified for verified in quoted) or all(piece not in plain for plain in prose)
            for piece in pieces
        ):
            return False
    return True


def _free_citation(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    reasons = dict.fromkeys(
        finding.reason for finding in reading.findings
        # The kind rule reads an untagged sentence's whole exact object; a cut one is this check's.
        if not finding.passes and (
            finding.reason != "exact_object" or classification.kind == "source_claim" or finding.cut
        )
    )
    return tuple(CheckFailure(reason, ()) for reason in reasons)


def _nested_citation(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    if classification.kind == "source_claim" and reading.nested_captions:
        return (CheckFailure("nested_case", ()),)
    return ()


def _nested_tally(sentence: Sentence, evidence: Evidence, reading: freeform.SentenceReading) -> Mapping[str, int]:
    return {"names": reading.lone_names, "name_sentences": int(reading.lone_names > 0)}


def _read_details(
    sentence: Sentence, reading: freeform.SentenceReading, citations: freeform.CitationEvidence,
    case_names: Sequence[str], quote_open: bool,
) -> DetailReading:
    runs = tuple(tag_runs(sentence.pieces))
    if not runs:
        return DetailReading()
    starts = [run.start for run in runs]
    run_hits = tuple(tuple(tag.hit.number for tag in run.tags if isinstance(tag, ResolvedTag)) for run in runs)
    text = opaque_sentence_text(sentence.pieces)
    evidence = citations.detail_evidence
    excluded = list(reading.shielded_spans)
    for quote in sentence.quotations:
        if quote.verdict == "unjudged":
            continue
        # Failed quotations have no alteration spans, so their whole range is excluded.
        start = quote.start
        for left, right in quote.alteration_spans:
            if start < left:
                excluded.append((start, left))
            start = right
        excluded.append((start, quote.end))
    candidates, _, _ = read_sentence_details(
        text, False, case_names, shielded_spans=excluded, claim_quotations=False,
    )
    figures = []
    for figure in candidates:
        if not isinstance(figure, FigureDetail):
            continue
        index = quotation_run_index(starts, figure.end)
        hits = run_hits[index]
        verdict: Literal["passage_or_record", "user", "unmatched"] | None = None
        if hits:
            if any(
                details.holds_figure(figure.values, evidence.passages.get(number, frozenset()))
                or ((record := evidence.records.get(number)) is not None and details.holds_figure(figure.values, record.values))
                for number in hits
            ):
                verdict = "passage_or_record"
            elif details.holds_figure(figure.values, evidence.user_values):
                verdict = "user"
            else:
                verdict = "unmatched"
        figures.append(FigureReading(figure.figure_type, (figure.start, figure.end), runs[index], verdict))

    # Names skip quoted words even when the quotation started in an earlier sentence.
    quote_spans = read_quotation_state(text, quote_open).spans if quote_open else (
        (start, end) for start, end, _ in quotation_ranges(text)
    )
    claimed = (
        *reading.nested_captions,
        *((candidate.start, candidate.end) for candidate in candidates if not isinstance(candidate, FigureDetail)),
    )
    names_read = names_unmatched = 0
    for start, end in details.read_names(text, (*reading.shielded_spans, *claimed, *quote_spans)):
        names_read += 1
        hits = run_hits[quotation_run_index(starts, end)]
        if hits and not details.holds_name(text[start:end], chain(
            (passage.text for number in hits if (passage := citations.passages.get(number)) is not None),
            (name for number in hits if (record := evidence.records.get(number)) is not None for name in record.names),
            citations.user_details.messages,
        )):
            names_unmatched += 1

    words_read = passages_lack = all_sources_lack = 0
    for (_, end), value in details.read_number_words(text, (*excluded, *claimed, *(figure.span for figure in figures))):
        words_read += 1
        hits = run_hits[quotation_run_index(starts, end)]
        if hits and not any(details.holds_figure((value,), evidence.passages.get(number, frozenset())) for number in hits):
            passages_lack += 1
            if not details.holds_figure((value,), evidence.user_values) and not any(
                details.holds_figure((value,), record.values)
                for number in hits if (record := evidence.records.get(number)) is not None
            ):
                all_sources_lack += 1
    return DetailReading(tuple(figures), names_read, names_unmatched, words_read, passages_lack, all_sources_lack)


def _details_check(
    sentence: Sentence, evidence: Evidence, classification: Classification, reading: freeform.SentenceReading,
) -> tuple[CheckFailure, ...]:
    reasons = dict.fromkeys(figure.figure_type for figure in sentence.details.figures if figure.verdict == "unmatched")
    return tuple(CheckFailure(reason, ()) for reason in reasons)


def _detail_tally(sentence: Sentence, evidence: Evidence, reading: freeform.SentenceReading) -> Mapping[str, int]:
    detail = sentence.details
    verdicts = Counter(figure.verdict for figure in detail.figures)
    unmatched = Counter(figure.figure_type for figure in detail.figures if figure.verdict == "unmatched")
    return {
        "read": len(detail.figures), "matched": verdicts["passage_or_record"] + verdicts["user"],
        "user_held": verdicts["user"],
        **{f"unmatched_{kind}": count for kind, count in unmatched.items()},
        **{f"sentences_{kind}": 1 for kind in unmatched},
        "names_read": detail.names_read, "names_unmatched": detail.names_unmatched,
        "sentences_unmatched_name": int(detail.names_unmatched > 0),
        "number_words_read": detail.number_words_read, "number_words_passages_lack": detail.number_words_passages_lack,
        "number_words_all_sources_lack": detail.number_words_all_sources_lack,
    }


CHECKS: Final = (
    Check(
        "web_link", _web_link, "repair", get_args(links.LinkReason),
        tally=_link_tally, tally_words=("read", "quoted", "user_held", "held"),
    ),
    Check("tag_resolution", _tag_resolution, "repair", get_args(TagFailureReason)),
    Check("user_fact", _user_fact, "repair", get_args(DetailType)),
    Check("analysis_rule", _analysis_rule, "remove", get_args(DetailType)),
    Check(
        "quote_verbatim", _quote_verbatim, "repair", get_args(QuoteFailureReason),
        tally=_quote_tally, tally_words=("read", "passed", "unjudged", *get_args(QuoteFailureReason)),
        rewrite_condition=_quote_rewrite,
    ),
    Check("free_citation", _free_citation, "repair", get_args(freeform.FreeCitationReason)),
    Check(
        "nested_citation", _nested_citation, "repair", get_args(freeform.NestedCitationReason),
        tally=_nested_tally, tally_words=("names", "name_sentences"),
    ),
    Check(
        "details", _details_check, "repair", get_args(details.FigureType), tally=_detail_tally,
        tally_words=("read", "matched", "user_held", *(f"unmatched_{kind}" for kind in get_args(details.FigureType)),
                     *(f"sentences_{kind}" for kind in get_args(details.FigureType)),
                     "names_read", "names_unmatched", "sentences_unmatched_name",
                     "number_words_read", "number_words_passages_lack", "number_words_all_sources_lack"),
    ),
)


@dataclass(frozen=True, slots=True)
class CheckedSentence:
    """A sentence's citation reading, classification, check failures, quotation boundary, and lean."""

    sentence: Sentence
    failures: Mapping[str, tuple[CheckFailure, ...]]
    kind: SentenceKind
    matched_spans: tuple[tuple[int, int], ...] = field(repr=False)
    failure_end: CheckEnd | None
    quote_start: bool
    quote_end: bool
    quote_mark: str | None = field(repr=False)
    reading: freeform.SentenceReading
    tallies: Mapping[str, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({}))
    line: int = 0
    lean: LeanShape | None = None


type _LineReading = tuple[CheckedSentence, _ReleaseState]


class LineReadDisagreement(ValueError):
    """A closing line read disagrees with a sentence already released."""


def _quotations_settled(line: str, end: int, pairs: Sequence[tuple[int, int, bool]]) -> bool:
    # A final mark may be read differently once its following character arrives.
    if line.endswith(('"', "“", "”")):
        return False
    for start, stop, closed in pairs:
        if start >= end:
            break
        if not closed or stop > end:
            return False
        if line[start] == '"' and not any(char in '\0"“”' for char in line[stop:]):
            return False
    return True


def _months_settled(line: str, start: int, end: int) -> bool:
    # A month's period may be reclassified when more of the line is available.
    return not any(_preceding_word(line, mark) in _MONTHS for mark in range(start, end) if line[mark] == ".")


def _settled_cut(atoms: list[_Atom], received: int, closed: bool) -> tuple[tuple[Piece, ...], ...]:
    """Cut candidates wholly in the received atoms, with a stable break or a complete line."""

    if sum(len(atom if isinstance(atom, str) else atom.text) for atom in atoms) > freeform.READ_CHAR_LIMIT:
        return ()
    line = _opaque_atoms(atoms)
    pairs = tuple(quotation_ranges(line))
    candidates: list[tuple[Piece, ...]] = []
    start = 0
    for end in _boundaries(atoms):
        if end > received:
            break
        if not closed and (
            end == len(atoms) or not _quotations_settled(line, end, pairs) or not _months_settled(line, start, end)
        ):
            break
        candidates.append(_pieces(atoms[start:end]))
        start = end
    return tuple(candidates)


def _citation_break_settled(checked: CheckedSentence, following: CheckedSentence | None) -> bool:
    reading = checked.reading
    length = len(checked.sentence.text)
    if reading.cut_citation or any(finding.end >= length for finding in reading.findings) or any(
        end >= length for _, end in reading.nested_captions
    ):
        return False
    if following is None:
        return True
    opening = _leading_space(following.sentence.text)
    return not (
        any(finding.start <= opening for finding in following.reading.findings)
        or any(start <= opening for start, _ in following.reading.nested_captions)
    )


def _case_names(evidence: Evidence) -> tuple[str, ...]:
    return tuple(hit.case_name for hit in evidence.hits.values() if hit.case_name is not None)


def _classify_line(
    atoms: list[_Atom], paragraph: int, first_sentence: int, evidence: Evidence, quote_open: bool,
    *, analysis_repair: bool = False,
) -> Iterator[CheckedSentence]:
    sentences = [
        Sentence(Position(paragraph, number), pieces, read_quotations(pieces, evidence.hits))
        for number, pieces in enumerate(_sentence_pieces(atoms), first_sentence)
    ]
    readings = freeform.read_line(
        tuple(sentence.pieces for sentence in sentences), evidence.finder, evidence.citation_evidence,
        quotations=tuple(sentence.quotations for sentence in sentences),
    )
    case_names = _case_names(evidence)
    for sentence, reading in zip(sentences, readings, strict=True):
        classification = classify_sentence(
            sentence.pieces, quote_open, evidence.citation_evidence.user_details, case_names, reading=reading,
        )
        if classification.kind == "source_claim":
            sentence = replace(
                sentence, details=_read_details(sentence, reading, evidence.citation_evidence, case_names, quote_open),
            )
        yield _check_sentence(
            sentence, evidence, quote_open, classification, reading, analysis_repair=analysis_repair,
        )
        quote_open = classification.quote_open


def _check_sentence(
    sentence: Sentence, evidence: Evidence, quote_start: bool, classification: Classification,
    reading: freeform.SentenceReading, *, analysis_repair: bool = False,
) -> CheckedSentence:
    failures: dict[str, tuple[CheckFailure, ...]] = {}
    failure_end: CheckEnd | None = None
    for check in CHECKS:
        if failed := check.run(sentence, evidence, classification, reading):
            failures[check.id] = failed
            end = "repair" if analysis_repair and check.id == "analysis_rule" else check.end
            if failure_end is None or end == "repair":
                failure_end = end
    tallies = {
        check.id: MappingProxyType(dict(check.tally(sentence, evidence, reading)))
        for check in CHECKS if check.tally is not None
    }
    return CheckedSentence(
        sentence, MappingProxyType(failures), classification.kind, classification.matched_spans, failure_end,
        quote_start, classification.quote_open, classification.quote_mark, reading, MappingProxyType(tallies),
    )


def _rewrite_lines(pieces: Sequence[Piece]) -> Iterator[tuple[list[_Atom], bool]]:
    """Keep blank lines with the next sentence-bearing line of a rewrite."""

    leading: list[_Atom] = []
    for atoms in _LineReader().feed(pieces, finish=True):
        if _blank_line(atoms):
            leading.extend(atoms)
            continue
        yield leading + atoms, bool(leading)
        leading = []


def _classify_rewrite(
    pieces: Sequence[Piece], evidence: Evidence, quote_open: bool, *, analysis_repair: bool = False,
) -> Iterator[CheckedSentence]:
    paragraph, number = 1, 1
    for atoms, after_blank in _rewrite_lines(pieces):
        # Only an interior blank line starts a new paragraph in the stripped splice.
        if after_blank and number > 1:
            paragraph, number = paragraph + 1, 1
            quote_open = False
        for checked in _classify_line(atoms, paragraph, number, evidence, quote_open, analysis_repair=analysis_repair):
            yield checked
            quote_open = checked.quote_end
            number += 1


@dataclass(frozen=True, slots=True)
class _Paragraph:
    sentences: tuple[CheckedSentence, ...]
    tail: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class HoldEntry:
    """One content-free record of why a sentence was held and how it ended."""

    position: Position
    check: str
    reason: str
    tag_numbers: tuple[int, ...]
    chunk_ids: tuple[str, ...]
    end: HeldEnd | None
    ordinal: int | None = None


@dataclass(frozen=True, slots=True)
class CheckCounts:
    """Totals for held, repaired, and removed sentences."""

    held: int
    repaired: int
    removed: int


@dataclass(frozen=True, slots=True)
class LeanCounts:
    """Counts by shape for sentences read as leaning and removed for it."""

    read: Mapping[LeanShape, int] = field(default_factory=lambda: dict.fromkeys(LEAN_SHAPES, 0))
    removed: Mapping[LeanShape, int] = field(default_factory=lambda: dict.fromkeys(LEAN_SHAPES, 0))

    def __post_init__(self) -> None:
        object.__setattr__(self, "read", MappingProxyType(dict(self.read)))
        object.__setattr__(self, "removed", MappingProxyType(dict(self.removed)))


@dataclass(frozen=True, slots=True)
class HoldReport:
    """A frozen snapshot of the hold and citation counts."""

    sentence_rule: int
    kind_rule: int
    freeform_rule: int
    link_rule: int = field(default=links.LINK_RULE, kw_only=True)
    detail_rule: int = field(default=details.DETAIL_RULE, kw_only=True)
    equivalence_list: int = field(default=details.EQUIVALENCE_LIST, kw_only=True)
    lean_rule: int = field(default=LEAN_RULE, kw_only=True)
    lean: LeanCounts = field(default=LeanCounts(), kw_only=True)
    release_unit: ReleaseUnit
    analysis_repair: AnalysisRepairArm = field(default=ANALYSIS_REPAIR_ARMS[0], kw_only=True)
    paragraphs_released: int
    sentences_checked: int
    source_claims: int
    source_claims_shown: int
    kinds: Mapping[SentenceKind, int]
    checks: Mapping[str, CheckCounts]
    entries: tuple[HoldEntry, ...]
    entries_truncated: bool
    citations: GateReport
    sentences: CheckCounts = CheckCounts(0, 0, 0)
    tallies: Mapping[str, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({}))


class _Progress:
    def __init__(
        self, release_unit: ReleaseUnit, hits: Mapping[int, CitationHit], *, analysis_repair: AnalysisRepairArm,
    ) -> None:
        self.release_unit = release_unit
        self.analysis_repair = analysis_repair
        self.renderer = CitationRenderer()
        self.tags = TagTally({number: hit.chunk_id for number, hit in hits.items()})
        self.paragraphs = 0
        self.sentences = 0
        self.claims = 0
        self.claims_shown = 0
        self.kinds: Counter[SentenceKind] = Counter()
        self.held: Counter[str] = Counter()
        self.repaired: Counter[str] = Counter()
        self.removed: Counter[str] = Counter()
        self.lean_read: Counter[LeanShape] = Counter()
        self.lean_removed: Counter[LeanShape] = Counter()
        self.held_sentences = self.repaired_sentences = self.removed_sentences = 0
        self.tallies: dict[str, Counter[str]] = {check.id: Counter() for check in CHECKS if check.tally is not None}
        self.entries: list[HoldEntry] = []
        self.entries_truncated = False

    def add(
        self, checked: CheckedSentence, *, shown: Sequence[CitationUse], end: HeldEnd | None,
        kinds: Iterable[SentenceKind], removed_for_lean: bool,
    ) -> None:
        sentence = checked.sentence
        self.sentences += 1
        self.claims += checked.kind == "source_claim"
        self.claims_shown += bool(shown)
        self.kinds.update(kinds)
        if checked.lean is not None:
            self.lean_read[checked.lean] += 1
            self.lean_removed[checked.lean] += removed_for_lean
        # A repaired sentence's original tags were never shown; its rewrite's risk counts on the renderer.
        self.tags.add(sentence.pieces, shown=() if end == "repaired" else shown)
        for check, counts in checked.tallies.items():
            self.tallies[check].update(counts)
        if not checked.failures:
            return
        self.held_sentences += checked.failure_end == "repair"
        self.repaired_sentences += end == "repaired"
        self.removed_sentences += end == "removed"
        numbers = tuple(
            piece.entry.number for piece in sentence.pieces
            if not isinstance(piece, TextPiece) and piece.entry.number is not None
        )
        chunks = tuple(piece.hit.chunk_id for piece in sentence.pieces if isinstance(piece, ResolvedTag))
        resolved = {piece.hit.number: piece.hit.chunk_id for piece in sentence.pieces if isinstance(piece, ResolvedTag)}
        for check, failures in checked.failures.items():
            if checked.failure_end == "repair":
                self.held[check] += 1
            if end == "repaired":
                self.repaired[check] += 1
            elif end == "removed":
                self.removed[check] += 1
            # Immediate removals record the first reason in sentence order.
            for failure in failures[:1] if checked.failure_end == "remove" else failures:
                if len(self.entries) == HOLD_ENTRY_LIMIT:
                    self.entries_truncated = True
                    break
                entry_numbers, entry_chunks = numbers, chunks
                if failure.ordinal is not None:
                    entry_numbers = failure.hit_numbers
                    entry_chunks = tuple(resolved[number] for number in entry_numbers if number in resolved)
                self.entries.append(HoldEntry(
                    sentence.position, check, failure.reason, entry_numbers, entry_chunks, end, failure.ordinal,
                ))

    def snapshot(self) -> HoldReport:
        return HoldReport(
            SENTENCE_RULE, KIND_RULE, freeform.FREEFORM_RULE,
            self.release_unit, self.paragraphs, self.sentences, self.claims, self.claims_shown,
            MappingProxyType({kind: self.kinds[kind] for kind in get_args(SentenceKind)}),
            MappingProxyType({
                check.id: CheckCounts(self.held[check.id], self.repaired[check.id], self.removed[check.id])
                for check in CHECKS
            }),
            tuple(self.entries), self.entries_truncated, self.renderer.report(self.tags),
            analysis_repair=self.analysis_repair,
            lean=LeanCounts(
                read={shape: self.lean_read[shape] for shape in LEAN_SHAPES},
                removed={shape: self.lean_removed[shape] for shape in LEAN_SHAPES},
            ),
            sentences=CheckCounts(self.held_sentences, self.repaired_sentences, self.removed_sentences),
            tallies=MappingProxyType({
                check.id: MappingProxyType({word: self.tallies[check.id][word] for word in check.tally_words})
                for check in CHECKS if check.tally is not None
            }),
        )


@dataclass(frozen=True, slots=True)
class QuotationSpan:
    """A displayed quotation's extent and whether it holds a whole sentence."""

    start: int
    end: int
    whole: bool


@dataclass(frozen=True, slots=True)
class SentenceSpan:
    """A displayed sentence and its pieces in the surrounding text's offsets."""

    start: int
    end: int
    kind: SentenceKind
    shown: SentenceShown
    details: tuple[tuple[int, int], ...] = ()
    citations: tuple[PlacedCitation, ...] = ()
    quotations: tuple[QuotationSpan, ...] = ()
    reason: RemovalReason | None = None


@dataclass(frozen=True, slots=True)
class Release:
    """One text release and its delivery snapshot."""

    text: str = field(repr=False)
    report: HoldReport
    sentences: tuple[SentenceSpan, ...] = ()


@dataclass(frozen=True, slots=True)
class HoldResult:
    """The final text, its end word, its report, any new releases, and any refusal."""

    text: str = field(repr=False)
    end: Literal["complete", "unverified", "tripped"]
    report: HoldReport
    releases: tuple[Release, ...] = ()
    sentences: tuple[SentenceSpan, ...] = ()
    refusal: str | None = field(default=None, repr=False)


type _Ends = Mapping[Position, tuple[Piece, ...] | None]


@dataclass(frozen=True, slots=True)
class _Rewrite:
    pieces: tuple[Piece, ...] = field(repr=False)
    sentences: tuple[CheckedSentence, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Rendered:
    text: str = field(repr=False)
    sentences: tuple[SentenceSpan, ...] = ()


def has_shown_content(display: _Rendered | Release | HoldResult) -> bool:
    """Whether the display has non-space text or a placed citation."""

    return bool(display.text.strip()) or any(span.citations for span in display.sentences)


def _leading_space(text: str) -> int:
    return len(text) - len(text.lstrip())


def _offset_spans(spans: Iterable[SentenceSpan], offset: int) -> Iterator[SentenceSpan]:
    for span in spans:
        yield replace(
            span, start=span.start + offset, end=span.end + offset,
            details=tuple((start + offset, end + offset) for start, end in span.details),
            citations=tuple(replace(cite, offset=cite.offset + offset) for cite in span.citations),
            quotations=tuple(
                replace(quote, start=quote.start + offset, end=quote.end + offset) for quote in span.quotations
            ),
        )


def _joined(parts: Iterable[_Rendered]) -> _Rendered:
    texts: list[str] = []
    sentences: list[SentenceSpan] = []
    offset = 0
    for part in parts:
        texts.append(part.text)
        sentences.extend(_offset_spans(part.sentences, offset))
        offset += len(part.text)
    return _Rendered("".join(texts), tuple(sentences))


def _sentence_display(
    rendered: RenderedSentence, kind: SentenceKind, shown: SentenceShown, matched: tuple[tuple[int, int], ...],
    quotations: tuple[QuotationSpan, ...], *, reason: RemovalReason | None = None,
) -> _Rendered:
    text = rendered.text
    start, end = _leading_space(text), len(text.rstrip())
    if rendered.placed:
        start = min(start, rendered.placed[0].offset)
        end = max(end, rendered.placed[-1].offset)
    details = tuple(sorted(matched)) if kind == "user_fact" and shown == "sentence" else ()
    spans = (
        (SentenceSpan(start, end, kind, shown, details, citations=rendered.placed, quotations=quotations, reason=reason),)
        if start < end or rendered.placed else ()
    )
    return _Rendered(text, spans)


def _notice_for(checked: CheckedSentence, state: _ReleaseState, held_notice: str) -> str | None:
    if state == "shown":
        return None
    notice = REMOVAL_NOTICE if state == "removed" else held_notice
    if checked.quote_mark is None:
        return notice
    return checked.quote_mark + notice if checked.quote_end else notice + checked.quote_mark


def _replace_sentence(sentence: Sentence, replacement: str) -> str:
    text = sentence.text
    leading = text[:_leading_space(text)]
    trailing = text[len(text.rstrip()):]
    return leading + replacement + trailing


def _spliced_pieces(sentence: Sentence, rewrite: Sequence[Piece]) -> tuple[Piece, ...]:
    # The rewrite's model text as it is shown: stripped, inside the original sentence's surrounding space.
    pieces = list(rewrite)
    if pieces and isinstance(pieces[0], TextPiece):
        pieces[0] = TextPiece(pieces[0].text.lstrip())
    if pieces and isinstance(pieces[-1], TextPiece):
        pieces[-1] = TextPiece(pieces[-1].text.rstrip())
    text = sentence.text
    leading, trailing = text[:_leading_space(text)], text[len(text.rstrip()):]
    return (TextPiece(leading), *pieces, TextPiece(trailing))


def _screened_text(pieces: Iterable[Piece]) -> str:
    """Return the done event's clean text per `docs/turn-events.md`, "Clean text and `before`"."""

    return CitationRenderer().render(pieces).text


def _screened_rewrite(sentences: Iterable[tuple[Piece, ...]]) -> str:
    """Clean each rewrite sentence and trim the joined text to its outer shown pieces."""

    replacement = _joined(
        _sentence_display(CitationRenderer().render(pieces), "analysis", "sentence", (), ())
        for pieces in sentences
    )
    if not replacement.sentences:
        return ""
    return replacement.text[replacement.sentences[0].start:replacement.sentences[-1].end]


def _spliced_text(
    paragraphs: Iterable[_Paragraph], replacement: Callable[[CheckedSentence], str | None], *, screened: bool,
    states: Mapping[Position, _ReleaseState | _FinalState], ends: list[int] | None = None,
) -> str:
    parts: list[str] = []
    for paragraph in paragraphs:
        for checked in paragraph.sentences:
            sentence = checked.sentence
            splice = replacement(checked)
            if splice is not None:
                parts.append(_replace_sentence(sentence, splice))
            elif screened and states[sentence.position] == "shown":
                parts.append(_screened_text(sentence.pieces))
            else:
                parts.append(sentence.text)
        parts.append(paragraph.tail)
    if ends is not None:
        ends.extend(accumulate(map(len, parts)))
    return "".join(parts)


def _render_sentence(
    sentence: Sentence, evidence: Evidence, renderer: CitationRenderer,
) -> tuple[RenderedSentence, tuple[QuotationSpan, ...]]:
    entries = read_quotations(sentence.pieces, evidence.hits)
    pincites = read_pincites(sentence.pieces, entries, evidence.hits)
    rendered = renderer.render(sentence.pieces, pincites=pincites)
    quotations = []
    for entry in entries:
        if entry.verdict == "passed":
            start, end = rendered.offsets[entry.start], rendered.offsets[entry.end]
            quotations.append(QuotationSpan(start, end, _whole_quotation(rendered.text[start + 1:end - 1])))
    return rendered, tuple(quotations)


def _render_rewrite(
    original: Sentence, rewrite: _Rewrite, evidence: Evidence, renderer: CitationRenderer,
) -> tuple[_Rendered, tuple[CitationUse, ...]]:
    parts: list[_Rendered] = []
    citations: list[CitationUse] = []
    for checked in rewrite.sentences:
        rendered, quotations = _render_sentence(checked.sentence, evidence, renderer)
        citations.extend(rendered.citations)
        matched = () if rendered.bare_markers_removed else checked.matched_spans
        parts.append(_sentence_display(rendered, checked.kind, "sentence", matched, quotations))
    replacement = _joined(parts)
    spans = replacement.sentences
    if not spans:
        return _Rendered(_replace_sentence(original, "")), tuple(citations)
    # The outer shown pieces bound the strip. A leading citation carries its leading space.
    first = spans[0]
    start, end = first.start, spans[-1].end
    if first.citations and first.citations[0].offset == start:
        citation, *rest = first.citations
        spans = (replace(first, citations=(replace(citation, before=""), *rest)), *spans[1:])
    text = _replace_sentence(original, replacement.text[start:end])
    offset = _leading_space(original.text) - start
    return _Rendered(text, tuple(_offset_spans(spans, offset))), tuple(citations)


@dataclass(frozen=True, slots=True)
class OpenScreen:
    """How text is judged while more is still coming.

    The lag is the text a release needs after it, and the context is the furthest a match's verdict reads forward.
    The judge records nothing. It returns the ranges of a form that no release may split, or None when the form
    would be refused.
    """

    lag: int
    context: int
    judge: Callable[[str, int], tuple[tuple[int, int], ...] | None]


@dataclass(frozen=True, slots=True)
class _Projection:
    text: str = field(repr=False)
    ends: Mapping[Position, int]
    # Where the sentences whose display state is settled end and text with no state begins.
    settled: int


class ParagraphHold[RefusalToken]:
    """Release checked paragraphs or sentences and resolve held sentences at the end of an answer attempt."""

    def __init__(
        self, hits: Iterable[CitationHit], config: Mapping[str, object] = RESEARCH_CONFIG,
        *, citation_evidence: freeform.CitationEvidence, finder: freeform.Finder,
        screen: Callable[[str, int], RefusalToken | None] | None = None,
        open_screen: OpenScreen | None = None,
    ) -> None:
        release_unit = config.get(RELEASE_UNIT)
        if not valid_release_unit(release_unit):
            raise ValueError("unsupported release_unit")
        if release_unit == "sentence" and open_screen is None:
            raise ValueError("sentence release requires the open screen")
        if config.get("analysis_marker") != "on":
            raise ValueError("unsupported analysis_marker")
        if config.get("nested_citations") != "strict":
            raise ValueError("unsupported nested_citations")
        analysis_repair = config.get(ANALYSIS_REPAIR)
        if not valid_analysis_repair(analysis_repair):
            raise ValueError("unsupported analysis_repair")
        self._analysis_repair = analysis_repair == ANALYSIS_REPAIR_ARMS[1]
        self._evidence = Evidence(
            MappingProxyType({hit.number: hit for hit in hits}), citation_evidence, finder,
        )
        self._delivery = _Progress(release_unit, self._evidence.hits, analysis_repair=analysis_repair)
        self._lines = _LineReader()
        self._lean_reader = LeanReader()
        self._leading = ""
        self._quote_open = False
        self._draft: list[CheckedSentence] = []
        self._paragraphs: list[_Paragraph] = []
        self._release_states: dict[Position, _ReleaseState] = {}
        self._early: dict[Position, _LineReading] = {}
        self._early_waiting: Position | None = None
        self._held: dict[Position, CheckedSentence] = {}
        self._checked_rewrites: dict[Position, _Rewrite] = {}
        self._lines_read = 0
        self._shown: dict[Position, tuple[RenderedSentence, tuple[QuotationSpan, ...]]] = {}
        self._screen = screen
        self._open_screen = open_screen if release_unit == "sentence" else None
        self._displayed = ""
        self._displayed_removed = ""
        self._judged = 0
        self._judged_removed = 0
        self._refusal: RefusalToken | None = None
        self._released = Position(1, 1)
        self._has_source_claim = False
        self._latch = False
        self._state: Literal["open", "finished", "tripped"] = "open"

    @property
    def held_sentences(self) -> tuple[CheckedSentence, ...]:
        """Return held sentences and their failures in model order."""

        return tuple(self._held.values())

    @property
    def repairable_sentences(self) -> tuple[CheckedSentence, ...]:
        """Return other held sentences first, then analysis-rule breaks, each in model order.

        A sentence failing only the analysis rule takes a slot only if the other held sentences leave one.
        A sentence holding part of a citation the sentence rule cut is only removed, so it takes no repair slot.
        """

        other_holds: list[CheckedSentence] = []
        breaks: list[CheckedSentence] = []
        for held in self._held.values():
            if held.reading.cut_citation:
                continue
            if held.failures.keys() == {"analysis_rule"}:
                breaks.append(held)
            else:
                other_holds.append(held)
        return (*other_holds, *breaks)

    @property
    def report(self) -> HoldReport:
        """Snapshot the sentences and citations included in text releases."""

        return self._delivery.snapshot()

    @property
    def refusal(self) -> RefusalToken | None:
        """Return the screen's refusal, if it rejected a release or resolution."""

        return self._refusal

    def feed(self, pieces: Iterable[Piece], *, ahead: tuple[Piece, ...] = ()) -> tuple[Release, ...]:
        """Check closed lines and release waiting text once the latch opens."""

        if self._state != "open":
            raise ValueError("hold already finished")
        releases = tuple(self._read_lines(self._lines.feed(pieces)))
        if self._delivery.release_unit == "sentence" and self.refusal is None:
            return releases + self._release_step(self._early_read(ahead), ahead=ahead)
        return releases

    def finish(self, pieces: Iterable[Piece] = ()) -> tuple[Release, ...]:
        """Close the tail, releasing untagged answers whole and leaving held sentences pending."""

        if self._state != "open" or self.refusal is not None:
            return ()
        self._state = "finished"
        releases = list(self._read_lines(self._lines.feed(pieces, finish=True)))
        if self.refusal is not None:
            return tuple(releases)
        if self._draft or self._leading:
            self._close_paragraph(self._leading)
            self._leading = ""
        untagged = not self._held and not self._has_source_claim
        if self._delivery.release_unit == "sentence":
            releases.extend(self._release_step(unlatched=untagged))
        elif self._latch or untagged:
            releases.extend(self._publish(Position(len(self._paragraphs) + 1, 1), whole=not self._latch))
        return tuple(releases)

    def model_text(self, rewrites: Mapping[Position, str] | None = None, *, screened: bool = False) -> str:
        """Read the finished model text in its typed form or as prepared for the screen."""

        if self._state != "finished":
            raise ValueError("finish the hold before reading its model text")
        if not rewrites:
            return _spliced_text(self._paragraphs, lambda _: None, screened=screened, states=self._release_states)
        states, lean_removed = self._final_states({position: text for position, text in rewrites.items() if text.strip()})

        def splice(checked: CheckedSentence) -> str | None:
            position = checked.sentence.position
            rewrite = rewrites.get(position)
            if rewrite is None or position in lean_removed:
                return None
            if not rewrite.strip():
                return ""
            if states[position] != "repaired":
                return None
            if not screened:
                return rewrite.strip()
            # Read the unchecked rewrite over the final set and lay it out by the sentence rule alone.
            reader = TagReader(self._evidence.hits.values())
            pieces = reader.feed(rewrite) + reader.finish()
            return _screened_rewrite(
                sentence for atoms, _ in _rewrite_lines(pieces) for sentence in _sentence_pieces(atoms)
            )

        return _spliced_text(self._paragraphs, splice, screened=screened, states=states)

    def check_rewrite(self, text: str, *, held: CheckedSentence) -> tuple[tuple[Piece, ...], bool]:
        """Read a held sentence's rewrite over the original evidence and report whether it passes the gate."""

        reader = TagReader(self._evidence.hits.values())
        pieces = reader.feed(text) + reader.finish()
        accepted = self._accepted_rewrite(pieces, held)
        position = held.sentence.position
        if accepted is not None and self._state == "finished" and self._held.get(position) is held:
            self._checked_rewrites[position] = accepted
        return pieces, accepted is not None

    def _accepted_rewrite(self, pieces: tuple[Piece, ...], held: CheckedSentence) -> _Rewrite | None:
        if held.kind == "source_claim" and not any(isinstance(piece, ResolvedTag) for piece in pieces):
            return None
        # A citation the sentence rule cut is read whole only across its sentences, so a fragment's
        # rewrite, checked alone, could rejoin or change it beside a neighbour's; it is removed instead.
        if held.reading.cut_citation:
            return None
        sentences = []
        for checked in _classify_rewrite(pieces, self._evidence, held.quote_start, analysis_repair=self._analysis_repair):
            if checked.failures:
                return None
            sentences.append(checked)
        if not sentences:
            return None
        quote_open = sentences[-1].quote_end
        if quote_open != held.quote_end and not self._later_sentences_unchanged(held, quote_open):
            return None
        rewrites = tuple(checked.sentence for checked in sentences)
        for check in CHECKS:
            if (check.rewrite_condition is not None and (failed := held.failures.get(check.id))
                    and not check.rewrite_condition(held.sentence, failed, rewrites, self._evidence)):
                return None
        return _Rewrite(pieces, tuple(sentences))

    def _later_sentences_unchanged(self, held: CheckedSentence, quote_open: bool) -> bool:
        """Whether the paragraph's later sentences read alike after a rewrite that moves the quotation state.

        A repair that closes an unclosed quotation changes the state its paragraph carries forward, so
        each later sentence is classified and checked again from the new state and must come out as before.
        """

        position = held.sentence.position
        case_names = _case_names(self._evidence)
        for checked in self._paragraphs[position.paragraph - 1].sentences:
            if checked.sentence.position.sentence <= position.sentence:
                continue
            classification = classify_sentence(
                checked.sentence.pieces, quote_open, self._evidence.citation_evidence.user_details, case_names,
                reading=checked.reading,
            )
            again = _check_sentence(
                checked.sentence, self._evidence, quote_open, classification, checked.reading,
                analysis_repair=self._analysis_repair,
            )
            if (again.kind, dict(again.failures), again.failure_end, again.quote_end, again.quote_mark) != (
                checked.kind, dict(checked.failures), checked.failure_end, checked.quote_end, checked.quote_mark,
            ):
                return False
            quote_open = again.quote_end
        return True

    def resolve(self, ends: _Ends | None = None) -> HoldResult | None:
        """Build the final answer from checked rewrites unless the screen refuses it."""

        if self.refusal is not None:
            return None
        if self._state != "finished":
            raise ValueError("finish the hold before resolving it")
        replacements: dict[Position, _Rewrite] = {}
        for position, rewrite in ({} if ends is None else ends).items():
            held = self._held.get(position)
            if held is None:
                raise ValueError("resolution names a sentence that was not held")
            if rewrite is None or not any(piece.text.strip() for piece in rewrite):
                continue
            # Repair already checked these pieces against the held sentence at this position.
            accepted = self._checked_rewrites.get(position)
            if accepted is None or accepted.pieces != rewrite:
                accepted = self._accepted_rewrite(rewrite, held)
            if accepted is None:
                raise ValueError("resolution contains a rewrite that did not pass the gate")
            replacements[position] = accepted
        replacements, states = self._without_rejoined_failures(replacements)
        survives = self._latch or not self._has_source_claim or any(
            checked.kind == "source_claim" for rewrite in replacements.values() for checked in rewrite.sentences
        ) or any(
            checked.kind == "source_claim" and states[checked.sentence.position] == "shown"
            for paragraph in self._paragraphs for checked in paragraph.sentences
        )
        if self._screen is not None:
            def splice(checked: CheckedSentence) -> str | None:
                position = checked.sentence.position
                state = states[position]
                if state == "repaired":
                    return _screened_rewrite(item.sentence.pieces for item in replacements[position].sentences)
                return _notice_for(checked, state, REMOVAL_NOTICE)

            displayed = (
                _spliced_text(self._paragraphs, splice, screened=True, states=states) if survives else NOTHING_SURVIVES_NOTICE
            )
            self._refusal = self._screen(displayed, 0)
            if self.refusal is not None:
                return None

        progress = _Progress(
            self._delivery.release_unit, self._evidence.hits, analysis_repair=self._delivery.analysis_repair,
        )
        paragraphs: list[_Rendered] = []
        releases: list[Release] = []
        for paragraph in self._paragraphs:
            rendered = self._render(paragraph, progress, states, visible=survives, rewrites=replacements)
            paragraphs.append(rendered)
            if self._released == Position(1, 1) and has_shown_content(rendered):
                releases.append(Release(rendered.text, progress.snapshot(), rendered.sentences))
        final = _joined(paragraphs)
        return HoldResult(
            final.text if survives else NOTHING_SURVIVES_NOTICE,
            "complete" if survives else "unverified", progress.snapshot(), tuple(releases), final.sentences,
        )

    def _final_states(
        self, rewrites: Mapping[Position, object], *, release_states: Mapping[Position, _ReleaseState] | None = None,
    ) -> tuple[dict[Position, _FinalState], set[Position]]:
        """Walk the original sentences in model order and identify removals that follow their antecedents."""

        if release_states is None:
            release_states = self._release_states
        states: dict[Position, _FinalState] = {}
        lean_removed: set[Position] = set()
        previous: _FinalState | None = None
        for paragraph in self._paragraphs:
            for checked in paragraph.sentences:
                position = checked.sentence.position
                release = release_states[position]
                if checked.lean is not None and previous == "removed":
                    lean_removed.add(position)
                    state: _FinalState = "removed"
                elif release == "removed":
                    state = "removed"
                elif release == "held":
                    state = "repaired" if position in rewrites else "removed"
                else:
                    state = "shown"
                states[position] = previous = state
        return states, lean_removed

    def _without_rejoined_failures(
        self, replacements: Mapping[Position, _Rewrite],
    ) -> tuple[dict[Position, _Rewrite], dict[Position, _FinalState]]:
        """Drop rewrites whose antecedent was removed or whose spliced line fails a check.

        A rewrite is checked alone, so a citation it completes beside a neighbour is read only over the spliced line.
        Removed sentences separate that text, and each pass can only shrink the kept set.
        """

        kept = dict(replacements)
        while True:
            states, lean_removed = self._final_states(kept)
            if not kept:
                return kept, states
            rejected = (kept.keys() & lean_removed) | self._rejoining_rewrites(kept, states)
            if not rejected:
                return kept, states
            for position in rejected:
                del kept[position]

    def _rejoining_rewrites(
        self, kept: Mapping[Position, _Rewrite], states: Mapping[Position, _FinalState],
    ) -> set[Position]:
        rejected: set[Position] = set()
        for paragraph in self._paragraphs:
            segment: list[CheckedSentence] = []
            for checked in (*paragraph.sentences, None):
                removed = checked is None or states[checked.sentence.position] == "removed"
                if removed or (checked is not None and segment and checked.line != segment[-1].line):
                    rewritten = [entry.sentence.position for entry in segment if entry.sentence.position in kept]
                    if rewritten and self._segment_fails_after_splicing(segment, kept):
                        rejected.update(rewritten)
                    segment = []
                if checked is not None and not removed:
                    segment.append(checked)
        return rejected

    def _segment_fails_after_splicing(self, segment: Sequence[CheckedSentence], kept: Mapping[Position, _Rewrite]) -> bool:
        pieces = tuple(
            piece for entry in segment
            for piece in (
                _spliced_pieces(entry.sentence, kept[entry.sentence.position].pieces)
                if entry.sentence.position in kept else entry.sentence.pieces
            )
        )
        # In an untagged sentence the kind rule reads an exact object or caption, under its citation and case reasons.
        return any(
            check in ("web_link", "free_citation", "nested_citation", "details") or failure.reason in ("citation", "case")
            for checked in _classify_rewrite(
                pieces, self._evidence, segment[0].quote_start, analysis_repair=self._analysis_repair,
            )
            for check, failures in checked.failures.items()
            for failure in failures
        )

    def trip(self, refusal: str, *, separator: str) -> HoldResult:
        """Keep the released prefix and stream the refusal after it."""

        self._state = "tripped"
        closed = self._released.paragraph - 1
        partial = self._released.sentence > 1
        if partial:
            sentences = self._paragraphs[closed].sentences if closed < len(self._paragraphs) else self._open_sentences()
            prefix_paragraph = _Paragraph(sentences[:self._released.sentence - 1], "")
        del self._paragraphs[closed:]
        if partial:
            self._paragraphs.append(prefix_paragraph)
        self._draft.clear()
        self._lines = _LineReader()
        self._leading = ""
        self._quote_open = False
        self._held.clear()
        self._checked_rewrites.clear()
        progress = _Progress(
            self._delivery.release_unit, self._evidence.hits, analysis_repair=self._delivery.analysis_repair,
        )
        states, _ = self._final_states({}, release_states=self._states_for_release())
        self._early.clear()
        self._early_waiting = None
        prefix = _joined(
            self._render(paragraph, progress, states, rewrites={}, complete=number <= closed)
            for number, paragraph in enumerate(self._paragraphs, 1)
        )
        displayed_refusal = separator + refusal if has_shown_content(prefix) else refusal
        return HoldResult(
            prefix.text, "tripped", progress.snapshot(),
            (Release(displayed_refusal, self.report),), prefix.sentences, refusal=refusal,
        )

    def _read_lines(self, lines: Iterable[list[_Atom]]) -> Iterator[Release]:
        if self.refusal is None:
            for atoms in lines:
                yield from self._close_line(atoms)
                if self.refusal is not None:
                    break

    def _close_line(self, atoms: list[_Atom]) -> tuple[Release, ...]:
        """Check a complete line, or close the paragraph when the line is blank."""

        if _blank_line(atoms):
            blank = "".join(atom for atom in atoms if isinstance(atom, str))
            if not self._draft:
                self._leading += blank
                return ()
            self._close_paragraph(blank)
            if self._delivery.release_unit == "paragraph" and self._latch:
                return self._publish(Position(len(self._paragraphs) + 1, 1))
            return ()

        if self._leading:
            atoms[:0] = list(self._leading)
        lean_reader = copy(self._lean_reader)
        readings = self._read_line(
            atoms, position=Position(len(self._paragraphs) + 1, len(self._draft) + 1),
            line=self._lines_read + 1, quote_open=self._quote_open, lean_reader=lean_reader,
            previous=next(reversed(self._release_states.values()), None),
        )
        if self._early:
            for position, reading in self._early.items():
                if position.paragraph == self._released.paragraph and position.sentence < self._released.sentence:
                    index = position.sentence - len(self._draft) - 1
                    if index >= len(readings) or readings[index] != reading:
                        raise LineReadDisagreement("closing line read differs from released sentence")
        self._early.clear()
        self._early_waiting = None
        self._leading = ""
        self._lines_read += 1
        self._lean_reader = lean_reader
        for checked, state in readings:
            position = checked.sentence.position
            self._release_states[position] = state
            self._quote_open = checked.quote_end
            self._draft.append(checked)
            if state == "held":
                self._held[position] = checked
            if checked.kind == "source_claim":
                self._has_source_claim = True
                if state == "shown":
                    self._latch = True
        return ()

    def _read_line(
        self, atoms: list[_Atom], *, position: Position, line: int, quote_open: bool,
        lean_reader: LeanReader, previous: _ReleaseState | None,
    ) -> tuple[_LineReading, ...]:
        """Read a line against the supplied position and state, advancing only its lean reader."""

        sentences = _classify_line(
            atoms, position.paragraph, position.sentence, self._evidence, quote_open,
            analysis_repair=self._analysis_repair,
        )
        readings: list[_LineReading] = []
        for index, checked in enumerate(sentences):
            shape = lean_reader.read(
                opaque_sentence_text(checked.sentence.pieces), opens_line=index == 0,
                opens_paragraph=position.sentence == 1 and index == 0,
            )
            checked = replace(checked, line=line, lean=shape)
            state: _ReleaseState
            if (shape is not None and previous == "removed") or checked.failure_end == "remove":
                state = "removed"
            elif checked.failure_end == "repair":
                state = "held"
            elif shape is not None and previous in ("held", "waiting"):
                state = "waiting"
            else:
                state = "shown"
            readings.append((checked, state))
            previous = state
        return tuple(readings)

    def _early_read(self, ahead: tuple[Piece, ...]) -> tuple[CheckedSentence, ...]:
        """Cut the provisional line and read newly settled candidates together."""

        atoms, received, closed = self._lines.provisional(ahead)
        if _blank_line(atoms):
            return ()
        atoms[:0] = list(self._leading)
        received += len(self._leading)
        candidates = _settled_cut(atoms, received, closed)

        position = Position(len(self._paragraphs) + 1, len(self._draft) + 1)
        settled: list[CheckedSentence] = []
        for pieces, (checked, _) in zip(candidates, self._early.values(), strict=False):
            if checked.sentence.position == self._early_waiting or pieces != checked.sentence.pieces:
                return tuple(settled)
            settled.append(checked)
        if len(candidates) <= len(self._early):
            return tuple(settled)

        readings = self._read_line(
            atoms, position=position, line=self._lines_read + 1, quote_open=self._quote_open,
            lean_reader=copy(self._lean_reader), previous=next(reversed(self._release_states.values()), None),
        )
        for index in range(len(self._early), len(candidates)):
            checked, state = readings[index]
            following = readings[index + 1][0] if index + 1 < len(readings) else None
            self._early[checked.sentence.position] = (checked, state)
            if not closed and not _citation_break_settled(checked, following):
                self._early_waiting = checked.sentence.position
                break
            settled.append(checked)
        return tuple(settled)

    def _open_sentences(self) -> tuple[CheckedSentence, ...]:
        return (*self._draft, *(checked for checked, _ in self._early.values()))

    def _states_for_release(self) -> Mapping[Position, _ReleaseState]:
        if not self._early:
            return self._release_states
        return ChainMap(self._release_states, {position: state for position, (_, state) in self._early.items()})

    def _close_paragraph(self, tail: str) -> None:
        self._paragraphs.append(_Paragraph(tuple(self._draft), tail))
        self._draft.clear()
        self._quote_open = False

    def _project_forms(
        self, ahead: tuple[Piece, ...], states: Mapping[Position, _ReleaseState],
    ) -> tuple[_Projection, _Projection]:
        """Project the two display forms from the release position through the text read ahead."""

        start = self._released
        # A sentence waiting for its line can still change state, so it stands with the text that has none.
        early = [checked for checked, _ in self._early.values() if checked.sentence.position != self._early_waiting]
        pending = [*self._paragraphs[start.paragraph - 1:], _Paragraph((*self._draft, *early), "")]
        if start.sentence > 1:
            pending[0] = replace(pending[0], sentences=pending[0].sentences[start.sentence - 1:])
        positions: list[Position] = []
        for number, paragraph in enumerate(pending, start.paragraph):
            positions.extend(Position(number, checked.sentence.position.sentence + 1) for checked in paragraph.sentences)
            positions.append(Position(number + 1, 1))
        known_atoms = sum(
            len(piece.text) if isinstance(piece, TextPiece) else 1
            for checked in early for piece in checked.sentence.pieces
        )
        atoms = [*self._leading, *self._lines.atoms]
        unknown = _screened_text((*_pieces(atoms[known_atoms:]), *ahead))

        def project(notice: str) -> _Projection:
            ends: list[int] = []
            text = _spliced_text(
                pending, lambda checked: _notice_for(checked, states[checked.sentence.position], notice),
                screened=True, states=states, ends=ends,
            )
            return _Projection(text + unknown, dict(zip(positions, ends, strict=True)), len(text))

        return project(VERIFYING_PLACEHOLDER), project(REMOVAL_NOTICE)

    def _release_step(
        self, early: Sequence[CheckedSentence] = (), *, ahead: tuple[Piece, ...] = (), unlatched: bool = False,
    ) -> tuple[Release, ...]:
        """Walk settled sentences in order, opening the first release with a shown source claim."""

        if self.refusal is not None:
            return ()
        start = self._released
        can_release = unlatched or start != Position(1, 1)
        states = self._states_for_release()
        paragraphs = [*self._paragraphs[start.paragraph - 1:], _Paragraph((*self._draft, *early), "")]
        ends: list[Position] = []
        for number, paragraph in enumerate(paragraphs, start.paragraph):
            first = start.sentence if number == start.paragraph else 1
            for checked in paragraph.sentences[first - 1:]:
                position = checked.sentence.position
                can_release |= checked.kind == "source_claim" and states[position] == "shown"
                if can_release:
                    ends.append(Position(number, position.sentence + 1))
            if can_release and number <= len(self._paragraphs):
                ends.append(Position(number + 1, 1))
        if not ends:
            return ()
        end: Position | None = ends[-1]
        projections: tuple[_Projection, _Projection] | None = None
        if self._state == "open":
            projections = self._project_forms(ahead, states)
            end = self._screened_end(ends, projections)
        if end is None:
            return ()
        releases = self._publish(end, whole=True, projections=projections)
        if releases and not unlatched:
            self._latch = True
        return releases

    def _screened_end(self, ends: Sequence[Position], projections: tuple[_Projection, _Projection]) -> Position | None:
        """Choose the last end both forms allow, keeping together what the screen does not let a release split."""

        assert self._open_screen is not None
        allowed: list[Position] = []
        for end in ends:
            # A paragraph's tail is whitespace, so it leaves with the sentence before it.
            if end.sentence > 1 and any(len(form.text) - form.ends[end] < self._open_screen.lag for form in projections):
                break
            allowed.append(end)
        if not allowed:
            return None

        placeholders, removals = projections
        seen: set[tuple[str, int]] = set()
        for shown, form, judged in (
            (self._displayed, placeholders, self._judged), (self._displayed_removed, removals, self._judged_removed),
        ):
            # With no held or removed sentence the two forms are one text.
            if (shown + form.text, judged) in seen:
                continue
            seen.add((shown + form.text, judged))
            ranges = self._open_screen.judge(shown + form.text, judged)
            if ranges is None:
                # Only text whose display is settled can refuse the answer. A match that needs later text waits for it.
                if self._screen is not None:
                    self._refusal = self._screen(shown + form.text[:form.settled], judged)
                return None
            allowed = [
                end for end in allowed
                if not any(left < len(shown) + form.ends[end] < right for left, right in ranges)
            ]
        return allowed[-1] if allowed else None

    def _publish(
        self, end: Position, *, whole: bool = False, projections: tuple[_Projection, _Projection] | None = None,
    ) -> tuple[Release, ...]:
        start = self._released
        if start == end:
            return ()
        pending = self._paragraphs[start.paragraph - 1:end.paragraph - 1]
        if end.sentence > 1:
            sentences = (
                self._paragraphs[end.paragraph - 1].sentences
                if end.paragraph <= len(self._paragraphs) else self._open_sentences()
            )
            pending.append(_Paragraph(sentences[:end.sentence - 1], ""))
        states = self._states_for_release()
        if projections is not None:
            # Both forms were judged with the text after this release.
            placeholder_form, removal_form = projections
            self._displayed += placeholder_form.text[:placeholder_form.ends[end]]
            self._displayed_removed += removal_form.text[:removal_form.ends[end]]
        elif self._screen is not None:
            # A trip later shows the released sentences with removal notices in place,
            # so both forms of the released text must pass before either is shown.
            screened = pending
            if start.sentence > 1:
                screened = [replace(pending[0], sentences=pending[0].sentences[start.sentence - 1:]), *pending[1:]]
            placeholders = self._displayed + _spliced_text(
                screened,
                lambda checked: _notice_for(checked, states[checked.sentence.position], VERIFYING_PLACEHOLDER),
                screened=True, states=states,
            )
            removals = self._displayed_removed + _spliced_text(
                screened,
                lambda checked: _notice_for(checked, states[checked.sentence.position], REMOVAL_NOTICE),
                screened=True, states=states,
            )
            for form, judged in dict.fromkeys(((placeholders, self._judged), (removals, self._judged_removed))):
                self._refusal = self._screen(form, judged)
                if self.refusal is not None:
                    return ()
            self._displayed, self._displayed_removed = placeholders, removals
        if self._open_screen is not None:
            self._judged = max(0, len(self._displayed) - self._open_screen.context)
            self._judged_removed = max(0, len(self._displayed_removed) - self._open_screen.context)

        releases: list[Release] = []
        paragraphs: list[_Rendered] = []
        for number, paragraph in enumerate(pending, start.paragraph):
            rendered = self._render(
                paragraph, self._delivery, states,
                first_sentence=start.sentence if number == start.paragraph else 1,
                complete=number < end.paragraph,
            )
            if whole:
                paragraphs.append(rendered)
            else:
                releases.append(Release(rendered.text, self.report, rendered.sentences))
        self._released = end
        if paragraphs:
            rendered = _joined(paragraphs)
            if rendered.text or rendered.sentences or self._delivery.release_unit == "paragraph":
                releases.append(Release(rendered.text, self.report, rendered.sentences))
        return tuple(releases)

    def _render(
        self, paragraph: _Paragraph, progress: _Progress, states: Mapping[Position, _ReleaseState | _FinalState], *,
        visible: bool = True, rewrites: Mapping[Position, _Rewrite] | None = None,
        first_sentence: int = 1, complete: bool = True,
    ) -> _Rendered:
        rendered = self._render_sentences(
            paragraph.sentences[first_sentence - 1:], progress, states, visible=visible, rewrites=rewrites,
        )
        if not visible or not complete:
            return rendered
        progress.paragraphs += bool(paragraph.sentences)
        return _Rendered(rendered.text + paragraph.tail, rendered.sentences)

    def _render_sentences(
        self, sentences: Sequence[CheckedSentence], progress: _Progress,
        states: Mapping[Position, _ReleaseState | _FinalState], *,
        visible: bool, rewrites: Mapping[Position, _Rewrite] | None,
    ) -> _Rendered:
        parts: list[_Rendered] = []
        for checked in sentences:
            sentence = checked.sentence
            state = states[sentence.position]
            removed_for_lean = state == "removed" and not checked.failures
            end: HeldEnd | None = None
            if state == "repaired":
                assert rewrites is not None
                end = state
                part, citations = _render_rewrite(sentence, rewrites[sentence.position], self._evidence, progress.renderer)
            else:
                shown: SentenceShown = "sentence"
                quotations: tuple[QuotationSpan, ...] = ()
                reason = None
                if state != "shown":
                    if state == "removed":
                        end = state
                        if removed_for_lean:
                            reason = LEANED_ON_REMOVED
                        else:
                            check, failures = next(iter(checked.failures.items()))
                            reason = removal_reason(check, failures[0].reason)
                    shown = "removed" if state == "removed" else "placeholder"
                    notice = _notice_for(checked, state, VERIFYING_PLACEHOLDER)
                    assert notice is not None
                    rendered = RenderedSentence(_replace_sentence(sentence, notice))
                elif not visible:
                    rendered = RenderedSentence("")
                elif (prior := self._shown.get(sentence.position)) is not None:
                    rendered, quotations = prior
                    progress.renderer.keep(rendered)
                else:
                    rendered, quotations = _render_sentence(sentence, self._evidence, progress.renderer)
                    if rewrites is None:
                        self._shown[sentence.position] = (rendered, quotations)
                citations = rendered.citations
                # User facts contain only TextPieces, copied verbatim unless a marker was cut.
                matched = () if rendered.bare_markers_removed else checked.matched_spans
                part = _sentence_display(rendered, checked.kind, shown, matched, quotations, reason=reason)
            progress.add(
                checked, shown=citations, end=end, kinds=(span.kind for span in part.sentences) if visible else (),
                removed_for_lean=removed_for_lean,
            )
            parts.append(part)
        return _joined(parts) if visible else _Rendered("")
