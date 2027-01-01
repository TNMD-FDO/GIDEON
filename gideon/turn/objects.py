"""Read turn citations and exact objects, prepare prior messages, and describe lexical legs."""

import asyncio
import dataclasses
import logging
import re
import warnings
from collections.abc import Callable, Mapping, Sequence
from threading import Lock
from time import monotonic
from typing import Final, Literal

from gideon.casecite.found import (
    CaseCiteExtraction,
    CaseCiteFacts,
    CiteForm,
    CiteKind,
    FoundCitation,
    fold_whitespace,
)
from gideon.extraction import contract, extract
from gideon.turn import casenames, freeform, history
from gideon.turn.citation import CitationHit
from gideon.turn.kinds import UserDetails
from gideon.turn.plan import case_name_occurrences
from gideon.turn.states import FailureWord, State, TurnFailure

# exempt: a starting bound, corrected by the M1 reading.
EXTRACTION_TIMEOUT_SECONDS: Final = 5.0
CITATION_LOGGERS: Final = frozenset({"eyecite", "reporters_db", "courts_db"})
CAPTION_PATTERN_ID: Final = "query-plan/caption@1"
_EXTRACTION_LOCK = Lock()

type CaseExtractor = Callable[[str], CaseCiteExtraction]
type CitationFinder = Callable[[str], Sequence[FoundCitation]]


@dataclasses.dataclass(frozen=True, slots=True)
class CaseAdapter:
    """The image adapter's entries for the current message and prior answers."""

    extractor: CaseExtractor
    finder: CitationFinder


@dataclasses.dataclass(frozen=True, slots=True)
class CitationReading:
    """A citation's typed offsets, classification, and reported spellings."""

    start: int
    end: int
    form: CiteForm
    kind: CiteKind
    reporter_cite: str | None = dataclasses.field(repr=False)
    pincite: str | None = dataclasses.field(repr=False)


@dataclasses.dataclass(frozen=True, slots=True)
class TurnObject:
    """An exact object in message order with its optional citation details and matched cases."""

    index: int
    exact: contract.ExactObject = dataclasses.field(repr=False)
    indexed_spelling: str | None = dataclasses.field(repr=False)
    case_cite_facts: CaseCiteFacts | None = dataclasses.field(default=None, repr=False)
    case_ids: tuple[int, ...] = dataclasses.field(default=(), repr=False)


@dataclasses.dataclass(frozen=True, slots=True)
class TurnExtraction:
    """The extracted turn objects and their citation name spans."""

    objects: tuple[TurnObject, ...] = dataclasses.field(repr=False)
    name_spans: tuple[tuple[int, int], ...]


@dataclasses.dataclass(frozen=True, slots=True)
class StrippedHistory:
    """Prepared prior messages and their total of removed citations."""

    messages: list[dict[str, str]] = dataclasses.field(repr=False)
    citations_removed: int


@dataclasses.dataclass(frozen=True, slots=True)
class ObjectSearch:
    """One search against a lexical field for an exact object."""

    name: Literal["held", "citing", "matched"]
    field: Literal["caption", "cites", "text", "cluster_id"]
    kind: Literal["phrase", "term"]
    values: tuple[str, ...] = dataclasses.field(repr=False)


def load_case_adapter() -> CaseAdapter | None:
    """Drop citation library diagnostics before loading the image-only adapter."""

    for name in sorted(CITATION_LOGGERS):
        logger = logging.getLogger(name)
        # Catch descendants' records here and keep them from the root and lastResort.
        logger.handlers[:] = [logging.NullHandler()]
        logger.propagate = False
        warnings.filterwarnings("ignore", module=rf"^{re.escape(name)}(?:\.|$)")

    try:
        from gideon.casecite.adapter import extract_turn_case_cites, find_citations
    except ImportError:
        return None
    return CaseAdapter(extract_turn_case_cites, find_citations)


def folding_finder(finder: CitationFinder) -> Callable[[str], tuple[CitationReading, ...]]:
    """Read with folded whitespace and return citations at their typed offsets."""

    def find(text: str) -> tuple[CitationReading, ...]:
        folded = fold_whitespace(text)
        return tuple(
            CitationReading(
                *folded.typed_span(found.start, found.end),
                found.form, found.kind, found.reporter_cite, found.pincite,
            )
            for found in finder(folded.text)
            if 0 <= found.start < found.end <= len(folded.text)
        )

    return find


def locked_finder(finder: freeform.Finder) -> freeform.Finder:
    """Serialize the hold's citation reads with extraction for the adapter's whole run."""
    def find(text: str) -> Sequence[freeform.FinderResult]:
        with _EXTRACTION_LOCK:
            return finder(text)

    return find


def _check_deadline(deadline: float, word: FailureWord) -> None:
    if monotonic() >= deadline:
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, word)


async def _under_extraction_deadline[T](work: Callable[[float], T], word: FailureWord) -> T:
    deadline = monotonic() + EXTRACTION_TIMEOUT_SECONDS

    def run() -> T:
        remaining = deadline - monotonic()
        if remaining <= 0 or not _EXTRACTION_LOCK.acquire(timeout=remaining):
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, word)
        try:
            # A thread may get the lock just as its turn expires.
            _check_deadline(deadline, word)
            return work(deadline)
        finally:
            _EXTRACTION_LOCK.release()

    try:
        async with asyncio.timeout(deadline - monotonic()):
            return await asyncio.to_thread(run)
    except TimeoutError:
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, word) from None


def _has_violations(message: str, exact: tuple[contract.ExactObject, ...]) -> bool:
    return bool(
        contract.span_violations(message, exact)
        or contract.key_violations(exact)
        or contract.ordering_violations(exact)
    )


def _extract_message(message: str, adapter: CaseExtractor) -> TurnExtraction:
    try:
        grammar = extract(message)
        case_cites = adapter(message)
        combined = contract.combine_extractions(grammar, tuple(obj for obj, _ in case_cites.cites))
        invalid = _has_violations(message, combined)
        indexed = dict(case_cites.cites)
        name_spans = case_cites.name_spans
        facts = case_cites.case_cite_facts
    except Exception:  # noqa: BLE001 - refuse without exposing extraction diagnostics.
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction") from None
    if invalid:
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction")
    extracted = tuple(
        TurnObject(index, obj, indexed.get(obj), facts.get(obj) if obj.type == "case_cite" else None)
        for index, obj in enumerate(combined)
    )
    return TurnExtraction(extracted, name_spans)


async def extract_objects(message: str, adapter: CaseExtractor | None) -> TurnExtraction:
    """Extract under one deadline, including the wait for the adapter lock."""

    if adapter is None:
        raise TurnFailure(State.EXTRACTION_UNAVAILABLE, "extraction")
    return await _under_extraction_deadline(lambda _: _extract_message(message, adapter), "extraction")


def _extraction_step[T, **P](word: FailureWord, work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return work(*args, **kwargs)
    except Exception:  # noqa: BLE001 - discard diagnostics from the text being read.
        pass
    # Raise outside the handler so the failure does not retain the original exception.
    raise TurnFailure(State.EXTRACTION_FAILED, word) from None


def _assemble_history(
    entries: Sequence[history.HistoryEntry], stripped_answers: Mapping[int, str], citations_removed: int,
) -> StrippedHistory:
    messages = _extraction_step("history", history.assemble_prior_turn_messages, entries, stripped_answers)
    return StrippedHistory(messages, citations_removed)


async def strip_history(entries: Sequence[history.HistoryEntry], finder: CitationFinder | None) -> StrippedHistory:
    """Prepare history under the extraction lock when it has assistant answers."""

    if not any(entry.role == history.ASSISTANT_ROLE for entry in entries):
        return _assemble_history(entries, {}, 0)
    if finder is None:
        raise TurnFailure(State.EXTRACTION_UNAVAILABLE, "history")

    def strip(deadline: float) -> StrippedHistory:
        stripped_answers: dict[int, str] = {}
        citations_removed = 0
        for index, entry in enumerate(entries):
            if entry.role != history.ASSISTANT_ROLE:
                continue
            _check_deadline(deadline, "history")
            findings = _extraction_step("history", finder, entry.text)
            _check_deadline(deadline, "history")
            answer = _extraction_step("history", history.counted_name_only, entry.text, findings)
            stripped_answers[index] = answer.text
            citations_removed += answer.citations_removed
        return _assemble_history(entries, stripped_answers, citations_removed)

    return await _under_extraction_deadline(strip, "history")


def _cited_cases(text: str, extractor: CaseExtractor) -> tuple[freeform.CitedCase, ...]:
    extracted = extractor(text)
    cases = []
    for obj, corrected in extracted.cites:
        if not corrected:
            continue
        start = max(
            (start for start, end in extracted.name_spans if start < obj.start and obj.end <= end),
            default=obj.start,
        )
        caption = text[start:obj.start].rstrip().removesuffix(",").strip()
        cases.append(freeform.CitedCase(corrected, caption))
    return tuple(cases)


async def read_citation_evidence(
    question: str, entries: Sequence[history.HistoryEntry], user_details: UserDetails, finder: freeform.Finder | None,
    *, hits: Sequence[CitationHit], extractor: CaseExtractor | None,
) -> freeform.CitationEvidence:
    """Read the user's messages and final passages under the extraction deadline."""

    if finder is None or extractor is None:
        raise TurnFailure(State.EXTRACTION_UNAVAILABLE, "citations")

    def read(deadline: float) -> freeform.CitationEvidence:
        messages = (question, *(entry.text for entry in entries if entry.role == history.USER_ROLE))
        found = []
        for text in messages:
            _check_deadline(deadline, "citations")
            found.append((text, _extraction_step("citations", finder, text)))
        passages = []
        passage_findings = {}
        for hit in hits:
            _check_deadline(deadline, "citations")
            cases: tuple[freeform.CitedCase, ...] = ()
            if hit.span is not None:
                text = hit.span.text
                cases = _extraction_step("citations", _cited_cases, text, extractor)
                _check_deadline(deadline, "citations")
                passage_findings[hit.number] = _extraction_step("citations", finder, text)
            passages.append((hit, cases))
        _check_deadline(deadline, "citations")
        evidence = _extraction_step(
            "citations", freeform.build_citation_evidence, found, user_details, hits=passages,
            passage_findings=passage_findings,
        )
        _check_deadline(deadline, "citations")
        return evidence

    return await _under_extraction_deadline(read, "citations")


def add_captions(
    message: str, case_names: Sequence[str], extraction: TurnExtraction,
) -> tuple[TurnObject, ...]:
    """Add verbatim captions outside existing objects and citation name spans."""

    candidates = tuple(
        contract.ExactObject("caption", start, end, message[start:end], pattern_id=CAPTION_PATTERN_ID)
        for name in case_names
        for start, end in case_name_occurrences(message, name)
        if not any(start < name_end and name_start < end for name_start, name_end in extraction.name_spans)
    )
    extracted = extraction.objects
    combined = contract.combine_extractions(tuple(obj.exact for obj in extracted), candidates)
    if _has_violations(message, combined):
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction")
    if len(combined) == len(extracted):
        return extracted
    by_exact = {obj.exact: obj for obj in extracted}
    return tuple(
        dataclasses.replace(by_exact[obj], index=index) if obj in by_exact else TurnObject(index, obj, None)
        for index, obj in enumerate(combined)
    )


def _is_plan_caption(obj: TurnObject) -> bool:
    return obj.exact.type == "caption" and obj.exact.pattern_id == CAPTION_PATTERN_ID


def case_names_for_search(message: str, extraction: TurnExtraction) -> tuple[casenames.CaseName, ...]:
    """Keep occurrences whose longer forms overlap neither cite names nor extracted objects."""

    blocked = extraction.name_spans + tuple(
        (obj.exact.start, obj.exact.end) for obj in extraction.objects if not _is_plan_caption(obj)
    )
    names = []
    for name in casenames.read_names(message):
        occurrences = tuple(
            occurrence for occurrence in name.occurrences
            if not any(
                occurrence.forms[0].start < end and start < occurrence.forms[0].end
                for start, end in blocked
            )
        )
        if occurrences:
            names.append(casenames.CaseName(occurrences))
    return tuple(names)


def add_case_names(
    message: str, matches: Sequence[tuple[casenames.CaseNameForm, tuple[int, ...]]],
    extracted: tuple[TurnObject, ...],
) -> tuple[TurnObject, ...]:
    """Add each standing matched form, replacing overlapping plan captions."""

    candidates = {
        contract.ExactObject(
            "caption", form.start, form.end, message[form.start:form.end], pattern_id=casenames.CASE_NAME_PATTERN_ID,
        ): case_ids
        for form, case_ids in matches
    }
    kept = tuple(
        obj for obj in extracted
        if not (_is_plan_caption(obj) and any(
            candidate.start < obj.exact.end and obj.exact.start < candidate.end for candidate in candidates
        ))
    )
    combined = contract.combine_extractions(tuple(obj.exact for obj in kept), tuple(candidates))
    if _has_violations(message, combined):
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction")
    by_exact = {obj.exact: obj for obj in kept}
    return tuple(
        dataclasses.replace(by_exact[obj], index=index) if obj in by_exact
        else TurnObject(index, obj, None, case_ids=candidates[obj])
        for index, obj in enumerate(combined)
    )


def object_leg(
    obj: contract.ExactObject, indexed_spelling: str | None, message: str,
    *, case_ids: tuple[int, ...] = (),
) -> tuple[ObjectSearch, ...]:
    """Describe the searches for an object in pin order."""

    typed = message[obj.start:obj.end]
    if obj.type == "case_cite":
        values: tuple[str, ...] = (typed,)
        if indexed_spelling is not None and indexed_spelling != typed:
            values = (typed, indexed_spelling)
        return (
            ObjectSearch("held", "caption", "phrase", values),
            ObjectSearch("citing", "cites", "term", values),
        )
    if obj.type in contract.KEYED_TYPES:
        assert obj.key is not None
        return (ObjectSearch("matched", "cites", "term", (obj.key,)),)
    if obj.type in ("bare_section", "bare_rule"):
        return (ObjectSearch("matched", "text", "phrase", (typed,)),)
    if obj.type == "caption" and case_ids:
        return tuple(ObjectSearch("matched", "cluster_id", "term", (str(case_id),)) for case_id in sorted(case_ids))
    if obj.type in ("docket", "caption"):
        return (ObjectSearch("matched", "caption", "phrase", (typed,)),)
    return ()
