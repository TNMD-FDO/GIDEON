"""Check Legal answer sentences and hold their paragraphs until a source claim passes."""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final, Literal, get_args

from gideon.extraction.grammar import extract
from gideon.turn.citation import (
    CitationHit,
    CitationRenderer,
    CitationUse,
    FailedTag,
    GateReport,
    Piece,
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
    SentenceKind,
    UserDetails,
    classify_sentence,
    read_user_details,
)
from gideon.turn.notice import (
    NOTHING_SURVIVES_NOTICE,
    REMOVAL_NOTICE,
    VERIFYING_PLACEHOLDER,
)
from gideon.turn.pincite import read_pincites
from gideon.turn.quotes import (
    QuoteFailureReason,
    folded_prose,
    folded_quotation_pieces,
    quotation_ranges,
    read_quotations,
)
from gideon.turn.research import RESEARCH_CONFIG

SENTENCE_RULE: Final = 3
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

type _Atom = str | ResolvedTag | FailedTag
type HeldEnd = Literal["repaired", "removed"]
# exempt: the two dispositions for a failed check.
type CheckEnd = Literal["repair", "remove"]


@dataclass(frozen=True, slots=True)
class Position:
    """One-based paragraph and sentence coordinates in the answer."""

    paragraph: int
    sentence: int


@dataclass(frozen=True, slots=True)
class Sentence:
    """One sentence in the model's own text, with opaque tags."""

    position: Position
    pieces: tuple[Piece, ...]

    @property
    def text(self) -> str:
        """Return the model's own sentence, including any tags as typed."""

        return "".join(piece.text for piece in self.pieces)


def _abbreviated(line: str, mark: int) -> bool:
    start = mark
    while start and (line[start - 1].isalpha() or line[start - 1] == "."):
        start -= 1
    word = line[start:mark].lstrip(".").casefold()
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


def _boundaries(atoms: list[_Atom]) -> Iterator[int]:
    # Tags occupy one position each, regardless of the punctuation or whitespace they contain.
    line = "".join(atom if isinstance(atom, str) else "\0" for atom in atoms)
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


class _LineReader:
    def __init__(self) -> None:
        self._atoms: list[_Atom] = []
        self._after_cr = False

    def _close(self) -> list[_Atom]:
        atoms, self._atoms = self._atoms, []
        self._after_cr = False
        return atoms

    def feed(self, pieces: Iterable[Piece], *, finish: bool = False) -> Iterator[list[_Atom]]:
        for piece in pieces:
            if isinstance(piece, TextPiece):
                for part in _LINE_PARTS.findall(piece.text):
                    if self._after_cr:
                        if part == "\n":
                            self._atoms.append(part)
                            yield self._close()
                            continue
                        yield self._close()
                    self._atoms.extend(part)
                    if part.endswith("\n"):
                        yield self._close()
                    self._after_cr = part == "\r"
            else:
                if self._after_cr:
                    yield self._close()
                self._atoms.append(piece)
        if finish and self._atoms:
            yield self._close()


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
    """The final-set hits by number and the details read from the user."""

    hits: Mapping[int, CitationHit]
    user_details: UserDetails = field(repr=False)


type _RewriteCondition = Callable[[Sentence, Sequence[CheckFailure], Sequence[Sentence], Evidence], bool]


@dataclass(frozen=True, slots=True)
class Check:
    """One required sentence check, with its evidence input and failure vocabulary."""

    id: str
    run: Callable[[Sentence, Evidence, Classification], tuple[CheckFailure, ...]]
    end: CheckEnd
    reasons: tuple[str, ...] = ()
    tally: Callable[[Sentence, Evidence], Mapping[str, int]] | None = None
    tally_words: tuple[str, ...] = ()
    rewrite_condition: _RewriteCondition | None = None


def _tag_resolution(sentence: Sentence, evidence: Evidence, classification: Classification) -> tuple[CheckFailure, ...]:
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


def _user_fact(sentence: Sentence, evidence: Evidence, classification: Classification) -> tuple[CheckFailure, ...]:
    if classification.kind == "user_fact":
        return tuple(CheckFailure(reason, ()) for reason in classification.unmatched_types)
    return ()


def _analysis_rule(sentence: Sentence, evidence: Evidence, classification: Classification) -> tuple[CheckFailure, ...]:
    if classification.kind == "analysis":
        return tuple(CheckFailure(reason, ()) for reason in classification.unmatched_types)
    return ()


def _quote_verbatim(sentence: Sentence, evidence: Evidence, classification: Classification) -> tuple[CheckFailure, ...]:
    return tuple(
        CheckFailure(entry.reason, entry.tag_numbers, entry.ordinal)
        for entry in read_quotations(sentence.pieces, evidence.hits) if entry.reason is not None
    )


def _quote_tally(sentence: Sentence, evidence: Evidence) -> Mapping[str, int]:
    entries = read_quotations(sentence.pieces, evidence.hits)
    counts: Counter[str] = Counter(entry.reason or entry.verdict for entry in entries)
    return {**counts, "read": len(entries)}


def _quote_rewrite(
    held: Sentence, failures: Sequence[CheckFailure], rewrites: Sequence[Sentence], evidence: Evidence,
) -> bool:
    quoted: set[str] = set()
    for sentence in rewrites:
        entries = read_quotations(sentence.pieces, evidence.hits)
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
    for entry in read_quotations(held.pieces, evidence.hits):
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


CHECKS: Final = (
    Check("tag_resolution", _tag_resolution, "repair", get_args(TagFailureReason)),
    Check("user_fact", _user_fact, "repair", get_args(DetailType)),
    Check("analysis_rule", _analysis_rule, "remove", get_args(DetailType)),
    Check(
        "quote_verbatim", _quote_verbatim, "repair", get_args(QuoteFailureReason),
        tally=_quote_tally, tally_words=("read", "passed", "unjudged", *get_args(QuoteFailureReason)),
        rewrite_condition=_quote_rewrite,
    ),
)


@dataclass(frozen=True, slots=True)
class CheckedSentence:
    """A sentence's classification, check failures, and quotation boundary."""

    sentence: Sentence
    failures: Mapping[str, tuple[CheckFailure, ...]]
    kind: SentenceKind
    matched_spans: tuple[tuple[int, int], ...] = field(repr=False)
    failure_end: CheckEnd | None
    quote_start: bool
    quote_end: bool
    quote_mark: str | None = field(repr=False)
    tallies: Mapping[str, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({}))


def _case_names(evidence: Evidence) -> tuple[str, ...]:
    return tuple(hit.case_name for hit in evidence.hits.values() if hit.case_name is not None)


def _classify_line(
    atoms: list[_Atom], paragraph: int, first_sentence: int, evidence: Evidence, quote_open: bool,
) -> Iterator[tuple[Sentence, bool, Classification]]:
    start = 0
    case_names = _case_names(evidence)
    for number, end in enumerate(_boundaries(atoms), first_sentence):
        pieces = _pieces(atoms[start:end])
        classification = classify_sentence(pieces, quote_open, evidence.user_details, case_names)
        yield Sentence(Position(paragraph, number), pieces), quote_open, classification
        quote_open = classification.quote_open
        start = end


def _check_sentence(
    sentence: Sentence, evidence: Evidence, quote_start: bool, classification: Classification,
) -> CheckedSentence:
    failures: dict[str, tuple[CheckFailure, ...]] = {}
    failure_end: CheckEnd | None = None
    for check in CHECKS:
        if failed := check.run(sentence, evidence, classification):
            failures[check.id] = failed
            if failure_end is None or check.end == "repair":
                failure_end = check.end
    tallies = {
        check.id: MappingProxyType(dict(check.tally(sentence, evidence)))
        for check in CHECKS if check.tally is not None
    }
    return CheckedSentence(
        sentence, MappingProxyType(failures), classification.kind, classification.matched_spans, failure_end,
        quote_start, classification.quote_open, classification.quote_mark, MappingProxyType(tallies),
    )


def _classify_rewrite(
    pieces: Sequence[Piece], evidence: Evidence, quote_open: bool,
) -> Iterator[tuple[Sentence, bool, Classification]]:
    paragraph, number = 1, 1
    leading: list[_Atom] = []
    for atoms in _LineReader().feed(pieces, finish=True):
        if _blank_line(atoms):
            leading.extend(atoms)
            if number > 1:
                paragraph, number = paragraph + 1, 1
            continue
        # Only an interior blank line starts a new paragraph in the stripped splice.
        if paragraph > 1 and number == 1:
            quote_open = False
        # Keep blank lines in the splice while classifying only its sentences.
        atoms, leading = leading + atoms, []
        for sentence, quote_start, classification in _classify_line(atoms, paragraph, number, evidence, quote_open):
            yield sentence, quote_start, classification
            quote_open = classification.quote_open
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
class HoldReport:
    """A frozen snapshot of the hold and citation counts."""

    sentence_rule: int
    kind_rule: int
    release_unit: Literal["paragraph"]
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
    def __init__(self, release_unit: Literal["paragraph"]) -> None:
        self.release_unit = release_unit
        self.renderer = CitationRenderer()
        self.tags = TagTally()
        self.paragraphs = 0
        self.sentences = 0
        self.claims = 0
        self.claims_shown = 0
        self.kinds: Counter[SentenceKind] = Counter()
        self.held: Counter[str] = Counter()
        self.repaired: Counter[str] = Counter()
        self.removed: Counter[str] = Counter()
        self.held_sentences = self.repaired_sentences = self.removed_sentences = 0
        self.tallies: dict[str, Counter[str]] = {check.id: Counter() for check in CHECKS if check.tally is not None}
        self.entries: list[HoldEntry] = []
        self.entries_truncated = False

    def add(
        self, checked: CheckedSentence, *, shown: Sequence[CitationUse], end: HeldEnd | None,
        kinds: Iterable[SentenceKind],
    ) -> None:
        sentence = checked.sentence
        self.sentences += 1
        self.claims += checked.kind == "source_claim"
        self.claims_shown += bool(shown)
        self.kinds.update(kinds)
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
            SENTENCE_RULE, KIND_RULE, self.release_unit, self.paragraphs, self.sentences, self.claims, self.claims_shown,
            MappingProxyType({kind: self.kinds[kind] for kind in get_args(SentenceKind)}),
            MappingProxyType({
                check.id: CheckCounts(self.held[check.id], self.repaired[check.id], self.removed[check.id])
                for check in CHECKS
            }),
            tuple(self.entries), self.entries_truncated, self.renderer.report(self.tags),
            sentences=CheckCounts(self.held_sentences, self.repaired_sentences, self.removed_sentences),
            tallies=MappingProxyType({
                check.id: MappingProxyType({word: self.tallies[check.id][word] for word in check.tally_words})
                for check in CHECKS if check.tally is not None
            }),
        )


@dataclass(frozen=True, slots=True)
class SentenceSpan:
    """A displayed sentence and its detail offsets in the surrounding text."""

    start: int
    end: int
    kind: SentenceKind
    shown: SentenceShown
    details: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Release:
    """One text release and its delivery snapshot."""

    text: str = field(repr=False)
    report: HoldReport
    sentences: tuple[SentenceSpan, ...] = ()


@dataclass(frozen=True, slots=True)
class HoldResult:
    """The final text, its end word, its report, and any new releases."""

    text: str = field(repr=False)
    end: Literal["complete", "unverified", "tripped"]
    report: HoldReport
    releases: tuple[Release, ...] = ()
    sentences: tuple[SentenceSpan, ...] = ()


type _Ends = Mapping[Position, tuple[Piece, ...] | None]


@dataclass(frozen=True, slots=True)
class _Rewrite:
    pieces: tuple[Piece, ...] = field(repr=False)
    sentences: tuple[tuple[Sentence, Classification], ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Rendered:
    text: str = field(repr=False)
    sentences: tuple[SentenceSpan, ...] = ()


def _leading_space(text: str) -> int:
    return len(text) - len(text.lstrip())


def _offset_spans(spans: Iterable[SentenceSpan], offset: int) -> Iterator[SentenceSpan]:
    for span in spans:
        yield replace(
            span, start=span.start + offset, end=span.end + offset,
            details=tuple((start + offset, end + offset) for start, end in span.details),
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
    text: str, kind: SentenceKind, shown: SentenceShown, matched: tuple[tuple[int, int], ...],
) -> _Rendered:
    start, end = _leading_space(text), len(text.rstrip())
    details = tuple(sorted(matched)) if kind == "user_fact" and shown == "sentence" else ()
    spans = (SentenceSpan(start, end, kind, shown, details),) if start < end else ()
    return _Rendered(text, spans)


def _notice_for(checked: CheckedSentence, held_notice: str) -> str | None:
    if checked.failure_end is None:
        return None
    notice = REMOVAL_NOTICE if checked.failure_end == "remove" else held_notice
    if checked.quote_mark is None:
        return notice
    return checked.quote_mark + notice if checked.quote_end else notice + checked.quote_mark


def _replace_sentence(sentence: Sentence, replacement: str) -> str:
    text = sentence.text
    leading = text[:_leading_space(text)]
    trailing = text[len(text.rstrip()):]
    return leading + replacement + trailing


def _spliced_text(
    paragraphs: Iterable[_Paragraph], replacement: Callable[[CheckedSentence], str | None],
) -> str:
    return "".join(
        "".join(
            checked.sentence.text if (splice := replacement(checked)) is None
            else _replace_sentence(checked.sentence, splice)
            for checked in paragraph.sentences
        ) + paragraph.tail
        for paragraph in paragraphs
    )


def _render_sentence(sentence: Sentence, evidence: Evidence, renderer: CitationRenderer) -> RenderedSentence:
    entries = read_quotations(sentence.pieces, evidence.hits)
    pincites = read_pincites(sentence.pieces, entries, evidence.hits)
    return renderer.render(sentence.pieces, pincites=pincites)


def _render_rewrite(
    original: Sentence, rewrite: _Rewrite, evidence: Evidence, renderer: CitationRenderer,
) -> tuple[_Rendered, tuple[CitationUse, ...]]:
    parts: list[_Rendered] = []
    citations: list[CitationUse] = []
    for sentence, classification in rewrite.sentences:
        rendered = _render_sentence(sentence, evidence, renderer)
        citations.extend(rendered.citations)
        parts.append(_sentence_display(rendered.text, classification.kind, "sentence", classification.matched_spans))
    replacement = _joined(parts)
    text = _replace_sentence(original, replacement.text.strip())
    offset = _leading_space(text) - _leading_space(replacement.text)
    return _Rendered(text, tuple(_offset_spans(replacement.sentences, offset))), tuple(citations)


class ParagraphHold[RefusalToken]:
    """Release checked paragraphs and resolve held sentences at the end of one answer attempt."""

    def __init__(
        self, hits: Iterable[CitationHit], config: Mapping[str, object] = RESEARCH_CONFIG,
        *, user_details: UserDetails | None = None, screen: Callable[[str], RefusalToken | None] | None = None,
    ) -> None:
        if config.get("release_unit") != "paragraph":
            raise ValueError("unsupported release_unit")
        if config.get("analysis_marker") != "on":
            raise ValueError("unsupported analysis_marker")
        self._evidence = Evidence(
            MappingProxyType({hit.number: hit for hit in hits}),
            read_user_details("") if user_details is None else user_details,
        )
        self._delivery = _Progress("paragraph")
        self._lines = _LineReader()
        self._leading = ""
        self._quote_open = False
        self._draft: list[CheckedSentence] = []
        self._paragraphs: list[_Paragraph] = []
        self._held: dict[Position, CheckedSentence] = {}
        self._shown: dict[Position, RenderedSentence] = {}
        self._screen = screen
        self._displayed = ""
        self._displayed_removed = ""
        self._refusal: RefusalToken | None = None
        self._released = 0
        self._latch = False
        self._state: Literal["open", "finished", "tripped"] = "open"

    @property
    def held_sentences(self) -> tuple[CheckedSentence, ...]:
        """Return held sentences and their failures in model order."""

        return tuple(self._held.values())

    @property
    def report(self) -> HoldReport:
        """Snapshot the sentences and citations included in text releases."""

        return self._delivery.snapshot()

    @property
    def refusal(self) -> RefusalToken | None:
        """Return the screen's refusal, if it rejected a release or resolution."""

        return self._refusal

    def feed(self, pieces: Iterable[Piece]) -> tuple[Release, ...]:
        """Check closed sentences and release waiting paragraphs once the latch opens."""

        if self._state != "open":
            raise ValueError("hold already finished")
        return tuple(self._read_lines(self._lines.feed(pieces)))

    def finish(self) -> tuple[Release, ...]:
        """Close the tail, releasing untagged answers whole and leaving held sentences pending."""

        if self._state != "open" or self.refusal is not None:
            return ()
        self._state = "finished"
        releases = list(self._read_lines(self._lines.feed((), finish=True)))
        if self.refusal is not None:
            return tuple(releases)
        if self._draft or self._leading:
            self._close_paragraph(self._leading)
            self._leading = ""
        if self._latch:
            releases.extend(self._publish())
        elif not self._held:
            releases.extend(self._publish(whole=True))
        return tuple(releases)

    def model_text(self, rewrites: Mapping[Position, str] | None = None) -> str:
        """Read the finished model text, with proposed rewrites at their original positions."""

        if self._state != "finished":
            raise ValueError("finish the hold before reading its model text")
        splices = {} if rewrites is None else rewrites
        return _spliced_text(
            self._paragraphs,
            lambda checked: rewrite.strip() if (rewrite := splices.get(checked.sentence.position)) is not None else None,
        )

    def check_rewrite(self, text: str, *, held: CheckedSentence) -> tuple[tuple[Piece, ...], bool]:
        """Read a held sentence's rewrite over the original evidence and report whether it passes the gate."""

        reader = TagReader(self._evidence.hits.values())
        pieces = reader.feed(text) + reader.finish()
        return pieces, self._accepted_rewrite(pieces, held) is not None

    def _accepted_rewrite(self, pieces: tuple[Piece, ...], held: CheckedSentence) -> _Rewrite | None:
        # A held source claim's rewrite needs a resolved tag; a held user fact's passes untagged when it classifies clean.
        requires_tag = "user_fact" not in held.failures
        if requires_tag and not any(isinstance(piece, ResolvedTag) for piece in pieces):
            return None
        quote_open = held.quote_start
        sentences: list[tuple[Sentence, Classification]] = []
        for sentence, start, classification in _classify_rewrite(pieces, self._evidence, quote_open):
            if _check_sentence(sentence, self._evidence, start, classification).failures:
                return None
            sentences.append((sentence, classification))
            quote_open = classification.quote_open
        if not sentences or (quote_open != held.quote_end and not self._later_sentences_unchanged(held, quote_open)):
            return None
        rewrites = tuple(sentence for sentence, _ in sentences)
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
            classification = classify_sentence(checked.sentence.pieces, quote_open, self._evidence.user_details, case_names)
            again = _check_sentence(checked.sentence, self._evidence, quote_open, classification)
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
            accepted = self._accepted_rewrite(rewrite, held)
            if accepted is None:
                raise ValueError("resolution contains a rewrite that did not pass the gate")
            replacements[position] = accepted
        survives = self._latch or not any(
            checked.kind == "source_claim" for paragraph in self._paragraphs for checked in paragraph.sentences
        ) or any(
            classification.kind == "source_claim" for rewrite in replacements.values() for _, classification in rewrite.sentences
        )
        if self._screen is not None:
            def splice(checked: CheckedSentence) -> str | None:
                rewrite = replacements.get(checked.sentence.position)
                if rewrite is not None:
                    return "".join(piece.text for piece in rewrite.pieces).strip()
                return _notice_for(checked, REMOVAL_NOTICE)

            displayed = _spliced_text(self._paragraphs, splice) if survives else NOTHING_SURVIVES_NOTICE
            self._refusal = self._screen(displayed)
            if self.refusal is not None:
                return None

        progress = _Progress(self._delivery.release_unit)
        paragraphs: list[_Rendered] = []
        releases: list[Release] = []
        for paragraph in self._paragraphs:
            rendered = self._render(paragraph, progress, visible=survives, ends=replacements)
            paragraphs.append(rendered)
            if rendered.text and not self._released:
                releases.append(Release(rendered.text, progress.snapshot(), rendered.sentences))
        final = _joined(paragraphs)
        return HoldResult(
            final.text if survives else NOTHING_SURVIVES_NOTICE,
            "complete" if survives else "unverified", progress.snapshot(), tuple(releases), final.sentences,
        )

    def trip(self, refusal: str, *, separator: str) -> HoldResult:
        """Discard unreleased paragraphs and append the refusal after the released text."""

        self._state = "tripped"
        del self._paragraphs[self._released:]
        self._draft.clear()
        self._lines = _LineReader()
        self._leading = ""
        self._quote_open = False
        self._held.clear()
        progress = _Progress(self._delivery.release_unit)
        prefix = _joined(self._render(paragraph, progress, ends={}) for paragraph in self._paragraphs)
        displayed_refusal = separator + refusal if prefix.text else refusal
        return HoldResult(
            prefix.text + displayed_refusal, "tripped", progress.snapshot(),
            (Release(displayed_refusal, self.report),), prefix.sentences,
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
            return self._publish() if self._latch else ()

        if self._leading:
            atoms[:0] = list(self._leading)
            self._leading = ""
        for sentence, start, classification in _classify_line(
            atoms, len(self._paragraphs) + 1, len(self._draft) + 1, self._evidence, self._quote_open,
        ):
            checked = _check_sentence(sentence, self._evidence, start, classification)
            self._quote_open = classification.quote_open
            self._draft.append(checked)
            if checked.failure_end == "repair":
                self._held[checked.sentence.position] = checked
            elif checked.failure_end is None and checked.kind == "source_claim":
                self._latch = True
        return ()

    def _close_paragraph(self, tail: str) -> None:
        self._paragraphs.append(_Paragraph(tuple(self._draft), tail))
        self._draft.clear()
        self._quote_open = False

    def _publish(self, *, whole: bool = False) -> tuple[Release, ...]:
        pending = self._paragraphs[self._released:]
        if not pending:
            return ()
        if self._screen is not None:
            # A trip later shows the released paragraphs with removal notices in place,
            # so both forms of the released text must pass before either is shown.
            placeholders = self._displayed + _spliced_text(pending, lambda checked: _notice_for(checked, VERIFYING_PLACEHOLDER))
            removals = self._displayed_removed + _spliced_text(pending, lambda checked: _notice_for(checked, REMOVAL_NOTICE))
            for form in dict.fromkeys((placeholders, removals)):
                self._refusal = self._screen(form)
                if self.refusal is not None:
                    return ()
            self._displayed, self._displayed_removed = placeholders, removals

        releases: list[Release] = []
        paragraphs: list[_Rendered] = []
        for paragraph in pending:
            rendered = self._render(paragraph, self._delivery)
            if whole:
                paragraphs.append(rendered)
            else:
                releases.append(Release(rendered.text, self.report, rendered.sentences))
        self._released = len(self._paragraphs)
        if paragraphs:
            rendered = _joined(paragraphs)
            releases.append(Release(rendered.text, self.report, rendered.sentences))
        return tuple(releases)

    def _render(
        self, paragraph: _Paragraph, progress: _Progress, *,
        visible: bool = True, ends: Mapping[Position, _Rewrite] | None = None,
    ) -> _Rendered:
        parts: list[_Rendered] = []
        for checked in paragraph.sentences:
            sentence = checked.sentence
            end: HeldEnd | None = None
            if ends is not None and (rewrite := ends.get(sentence.position)) is not None:
                end = "repaired"
                part, citations = _render_rewrite(sentence, rewrite, self._evidence, progress.renderer)
            else:
                shown: SentenceShown = "sentence"
                if checked.failure_end is not None:
                    if checked.failure_end == "remove" or ends is not None:
                        end = "removed"
                    shown = "removed" if end == "removed" else "placeholder"
                    notice = _notice_for(checked, REMOVAL_NOTICE if end == "removed" else VERIFYING_PLACEHOLDER)
                    assert notice is not None
                    rendered = RenderedSentence(_replace_sentence(sentence, notice))
                elif not visible:
                    rendered = RenderedSentence("")
                elif (prior := self._shown.get(sentence.position)) is not None:
                    progress.renderer.keep(prior)
                    rendered = prior
                else:
                    rendered = _render_sentence(sentence, self._evidence, progress.renderer)
                    if ends is None:
                        self._shown[sentence.position] = rendered
                citations = rendered.citations
                # User facts contain only TextPieces, which the renderer copies verbatim.
                part = _sentence_display(rendered.text, checked.kind, shown, checked.matched_spans)
            progress.add(checked, shown=citations, end=end, kinds=(span.kind for span in part.sentences) if visible else ())
            parts.append(part)
        if not visible:
            return _Rendered("")
        progress.paragraphs += bool(paragraph.sentences)
        return _joined((*parts, _Rendered(paragraph.tail)))
