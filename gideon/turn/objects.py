"""Extract turn objects, describe their lexical legs, and prepare prior messages."""

import asyncio
import dataclasses
import logging
import re
import warnings
from collections.abc import Callable, Mapping, Sequence
from threading import Lock
from time import monotonic
from typing import Final, Literal

from gideon.casecite.found import CaseCiteExtraction
from gideon.extraction import contract, extract
from gideon.turn import history
from gideon.turn.plan import case_name_occurrences
from gideon.turn.states import FailureWord, State, TurnFailure

# exempt: a starting bound, corrected by the M1 reading.
EXTRACTION_TIMEOUT_SECONDS: Final = 5.0
CITATION_LOGGERS: Final = frozenset({"eyecite", "reporters_db", "courts_db"})
CAPTION_PATTERN_ID: Final = "query-plan/caption@1"
_EXTRACTION_LOCK = Lock()

type CaseExtractor = Callable[[str], CaseCiteExtraction]
type CitationFinder = Callable[[str], Sequence[history.CitationFinding]]


@dataclasses.dataclass(frozen=True, slots=True)
class CaseAdapter:
    """The image adapter's entries for the current message and prior answers."""

    extractor: CaseExtractor
    finder: CitationFinder


@dataclasses.dataclass(frozen=True, slots=True)
class TurnObject:
    """An exact object in message order with its optional indexed spelling."""

    index: int
    exact: contract.ExactObject = dataclasses.field(repr=False)
    indexed_spelling: str | None = dataclasses.field(repr=False)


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
    field: Literal["caption", "cites", "text"]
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
    except Exception:  # noqa: BLE001 - refuse without exposing extraction diagnostics.
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction") from None
    if invalid:
        raise TurnFailure(State.EXTRACTION_FAILED, "extraction")
    extracted = tuple(TurnObject(index, obj, indexed.get(obj)) for index, obj in enumerate(combined))
    return TurnExtraction(extracted, name_spans)


async def extract_objects(message: str, adapter: CaseExtractor | None) -> TurnExtraction:
    """Extract under one deadline, including the wait for the adapter lock."""

    if adapter is None:
        raise TurnFailure(State.EXTRACTION_UNAVAILABLE, "extraction")
    return await _under_extraction_deadline(lambda _: _extract_message(message, adapter), "extraction")


def _history_step[T, **P](work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return work(*args, **kwargs)
    except Exception:  # noqa: BLE001 - discard finder, stripping, and assembly diagnostics.
        pass
    # Raise outside the handler so the failure does not retain the original exception.
    raise TurnFailure(State.EXTRACTION_FAILED, "history") from None


def _assemble_history(
    entries: Sequence[history.HistoryEntry], stripped_answers: Mapping[int, str], citations_removed: int,
) -> StrippedHistory:
    messages = _history_step(history.assemble_prior_turn_messages, entries, stripped_answers)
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
            findings = _history_step(finder, entry.text)
            _check_deadline(deadline, "history")
            answer = _history_step(history.counted_name_only, entry.text, findings)
            stripped_answers[index] = answer.text
            citations_removed += answer.citations_removed
        return _assemble_history(entries, stripped_answers, citations_removed)

    return await _under_extraction_deadline(strip, "history")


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
    indexed = {obj.exact: obj.indexed_spelling for obj in extracted}
    return tuple(TurnObject(index, obj, indexed.get(obj)) for index, obj in enumerate(combined))


def object_leg(
    obj: contract.ExactObject, indexed_spelling: str | None, message: str,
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
    if obj.type in ("docket", "caption"):
        return (ObjectSearch("matched", "caption", "phrase", (typed,)),)
    return ()
