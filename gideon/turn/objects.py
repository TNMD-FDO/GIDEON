"""Extract exact objects from the turn message and describe their lexical legs."""

import asyncio
import dataclasses
import logging
import re
import warnings
from collections.abc import Callable, Sequence
from threading import Lock
from time import monotonic
from typing import Final, Literal

from gideon.casecite.found import CaseCiteExtraction
from gideon.extraction import contract, extract
from gideon.turn.plan import case_name_occurrences
from gideon.turn.states import State, TurnFailure

# exempt: a starting bound, corrected by the M1 reading.
EXTRACTION_TIMEOUT_SECONDS: Final = 5.0
CITATION_LOGGERS: Final = frozenset({"eyecite", "reporters_db", "courts_db"})
CAPTION_PATTERN_ID: Final = "query-plan/caption@1"
_EXTRACTION_LOCK = Lock()

type CaseExtractor = Callable[[str], CaseCiteExtraction]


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
class ObjectSearch:
    """One search against a lexical field for an exact object."""

    name: Literal["held", "citing", "matched"]
    field: Literal["caption", "cites", "text"]
    kind: Literal["phrase", "term"]
    values: tuple[str, ...] = dataclasses.field(repr=False)


def load_case_extractor() -> CaseExtractor | None:
    """Drop citation library diagnostics before loading the image-only adapter."""

    for name in sorted(CITATION_LOGGERS):
        logger = logging.getLogger(name)
        # Catch descendants' records here and keep them from the root and lastResort.
        logger.handlers[:] = [logging.NullHandler()]
        logger.propagate = False
        warnings.filterwarnings("ignore", module=rf"^{re.escape(name)}(?:\.|$)")

    try:
        from gideon.casecite.adapter import extract_turn_case_cites
    except ImportError:
        return None
    return extract_turn_case_cites


def _has_violations(message: str, exact: tuple[contract.ExactObject, ...]) -> bool:
    return bool(
        contract.span_violations(message, exact)
        or contract.key_violations(exact)
        or contract.ordering_violations(exact)
    )


def _extract_before_deadline(
    message: str, adapter: CaseExtractor, deadline: float,
) -> TurnExtraction:
    remaining = deadline - monotonic()
    if remaining <= 0 or not _EXTRACTION_LOCK.acquire(timeout=remaining):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, "extraction")
    try:
        # A thread may get the lock just as its turn expires.
        if monotonic() >= deadline:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "extraction")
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
    finally:
        _EXTRACTION_LOCK.release()


async def extract_objects(message: str, adapter: CaseExtractor | None) -> TurnExtraction:
    """Extract under one deadline, including the wait for the adapter lock."""

    if adapter is None:
        raise TurnFailure(State.EXTRACTION_UNAVAILABLE, "extraction")
    deadline = monotonic() + EXTRACTION_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(deadline - monotonic()):
            return await asyncio.to_thread(_extract_before_deadline, message, adapter, deadline)
    except TimeoutError:
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, "extraction") from None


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
