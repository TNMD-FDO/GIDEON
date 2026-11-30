"""Read the pinned generation's treatment signals and their source opinions."""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Final, Literal, cast

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.citation import QUALIFIER_WORDS, SIGNAL_WORDS, RiskState
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure

# exempt: a release switch for reading and displaying treatment.
RISK_DISPLAY: Final[bool] = True
# exempt: a starting bound, corrected by the treatment timing.
RISK_TIMEOUT_SECONDS: Final = 2.0

PATTERN_ELEMENT_KEYS: Final = frozenset({
    "source", "pattern_set", "signal", "qualifier", "state", "section",
    "citation_id", "doc_id", "citing_cluster", "court", "year",
})
LIST_ELEMENT_KEYS: Final = frozenset({
    "source", "row_id", "signal", "qualifier", "state", "overruling_name",
    "overruling_cite", "overruling_docket", "overruling_year",
    "overruling_cluster", "overruling_resolution",
})

_TREATMENT_SQL: Final = (
    "SELECT cluster_id, state, signals FROM public.cluster_treatment "
    "WHERE gen_id = %s AND cluster_id = ANY(%s)"
)
_SOURCES_SQL: Final = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)


@dataclass(frozen=True, slots=True)
class TreatmentSignal:
    """The named signal for a cluster, with the source's corpus attribution."""

    state: RiskState
    source: Literal["pattern", "list"]
    signal: str
    qualifier: str
    name: str | None = field(repr=False)
    court_id: str | None = field(repr=False)
    year: int | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class _PatternSignal:
    state: RiskState
    signal: str
    qualifier: str
    citation_id: str
    doc_id: str
    year: int


def _named_signal(row_state: RiskState, signals: object) -> TreatmentSignal | _PatternSignal:
    if not isinstance(signals, list) or not signals:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    listed = None
    patterns = []
    for element in signals:
        if not isinstance(element, dict):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        state, source = element.get("state"), element.get("source")
        signal, qualifier = element.get("signal"), element.get("qualifier")
        if not (
            state in ("negative", "caution")
            and isinstance(signal, str) and signal in SIGNAL_WORDS
            and isinstance(qualifier, str) and qualifier in QUALIFIER_WORDS
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        if source == "list" and element.keys() == LIST_ELEMENT_KEYS:
            name, year = element["overruling_name"], element["overruling_year"]
            if row_state != "negative" or state != row_state or not isinstance(name, str) or type(year) is not int:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            if listed is None:
                listed = TreatmentSignal(row_state, "list", signal, qualifier, name or None, None, year)
        elif source == "pattern" and element.keys() == PATTERN_ELEMENT_KEYS:
            citation_id, doc_id, year = element["citation_id"], element["doc_id"], element["year"]
            if not (
                isinstance(citation_id, str) and citation_id.strip()
                and isinstance(doc_id, str) and doc_id.strip()
                and type(year) is int
            ):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            if state == row_state:
                patterns.append(_PatternSignal(row_state, signal, qualifier, citation_id, doc_id, year))
        else:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    if listed is not None:
        return listed
    if not patterns:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    return min(patterns, key=lambda pattern: (-pattern.year, pattern.citation_id))


def _treatments(
    rows: Sequence[tuple[object, ...]], requested: set[int],
) -> dict[int, TreatmentSignal | _PatternSignal]:
    treatments: dict[int, TreatmentSignal | _PatternSignal] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        cluster_id, state, signals = row
        if not (
            type(cluster_id) is int and cluster_id in requested and cluster_id not in treatments
            and state in ("negative", "caution")
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        treatments[cluster_id] = _named_signal(cast(RiskState, state), signals)
    return treatments


def _source_opinions(
    rows: Sequence[tuple[object, ...]], requested: set[str],
) -> dict[str, tuple[str | None, str, int | None]]:
    sources: dict[str, tuple[str | None, str, int | None]] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        doc_id, name, court, decided, approximate = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in sources
            and (name is None or isinstance(name, str))
            and isinstance(court, str) and court.strip()
            and type(decided) is date
            and isinstance(approximate, bool)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        sources[doc_id] = (name or None, court, None if approximate else decided.year)
    if sources.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    return sources


async def read_treatment(
    record: RecordCoordinates, corpus_record: RecordCoordinates, gen_id: str, cluster_ids: Iterable[int],
    *, connect: Connect = AsyncConnection.connect, timeout: float = RISK_TIMEOUT_SECONDS,
) -> Mapping[int, TreatmentSignal]:
    """Read treatment and its chosen sources under one deadline for both records."""

    ids = list(dict.fromkeys(cluster_ids))
    connections = AsyncExitStack()

    async def fetch(coordinates: RecordCoordinates, sql: str, params: tuple[object, ...]) -> list[tuple[object, ...]]:
        password = coordinates.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "treatment")
        connection = await connect(
            host=coordinates.host, port=coordinates.port, dbname=coordinates.database_name,
            user=coordinates.role, password=password, autocommit=True,
        )
        connections.push_async_callback(connection.close)
        async with connection.cursor() as cursor:
            await cursor.execute(sql, params)
            try:
                return await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment") from None

    async def read_rows() -> Mapping[int, TreatmentSignal]:
        treatments = _treatments(await fetch(record, _TREATMENT_SQL, (gen_id, ids)), set(ids))
        documents = list(dict.fromkeys(
            signal.doc_id for signal in treatments.values() if isinstance(signal, _PatternSignal)
        ))
        sources = (
            _source_opinions(await fetch(corpus_record, _SOURCES_SQL, (documents,)), set(documents))
            if documents else {}
        )
        result = {}
        for cluster_id, signal in treatments.items():
            if isinstance(signal, _PatternSignal):
                name, court, year = sources[signal.doc_id]
                result[cluster_id] = TreatmentSignal(signal.state, "pattern", signal.signal, signal.qualifier, name, court, year)
            else:
                result[cluster_id] = signal
        return MappingProxyType(result)

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "treatment")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "treatment") from None
    finally:
        if not task.done():
            task.cancel()
        # Close the active socket before awaiting driver cancellation.
        with anyio.CancelScope(shield=True):
            try:
                await connections.aclose()
            finally:
                await asyncio.gather(task, return_exceptions=True)
