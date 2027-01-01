"""Read the cases cited in a parent answer and seat passages found by searching them."""

import asyncio
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final, Literal, get_args

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.finalset import FinalHit, FinalSet
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import Connect
from gideon.turn.passagevalue import Passage
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import State, TurnFailure

CITED_CASE_SEATS: Final = 3  # E100's starting seat count.
CITED_CASE_LEG_LIMIT: Final = 40  # E100's starting limit for each leg.
CITED_CASE_PASSAGE_CAP: Final = 4_000  # E100's starting cap on passages searched.
# exempt: a starting bound, corrected by the M1 reading.
CITED_CASES_TIMEOUT_SECONDS: Final = 2.0
_HEX_ID: Final = re.compile(r"[0-9a-f]{64}")
_COURT_ID: Final = re.compile(r"[a-z0-9]{1,32}")
_CASES_SQL: Final = """WITH thread_cases AS (
    SELECT o.cluster_id, array_agg(c.chunk_id ORDER BY c.chunk_id) AS thread_ids
    FROM public.chunks AS c
    JOIN public.opinions AS o ON o.doc_id = c.doc_id
    WHERE c.chunk_id = ANY(%s)
    GROUP BY o.cluster_id
)
SELECT t.cluster_id, t.thread_ids, o.doc_id, o.court,
    ARRAY(SELECT c.chunk_id FROM public.chunks AS c
        WHERE c.doc_id = o.doc_id AND c.pipeline = %s ORDER BY c.ordinal)
FROM thread_cases AS t
JOIN public.opinions AS o ON o.cluster_id = t.cluster_id"""

SearchState = Literal["off", "no_thread", "no_cases", "searched"]
LeftOutReason = Literal["in_set", "duplicate", "budget"]
LEFT_OUT_REASONS: Final[tuple[LeftOutReason, ...]] = get_args(LeftOutReason)


@dataclass(frozen=True, slots=True)
class CaseDocument:
    """A case's document and its passages under the requested pipeline."""

    cluster_id: int = field(repr=False)
    doc_id: str = field(repr=False)
    court: str = field(repr=False)
    chunk_ids: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class CaseRead:
    """The thread's case membership, its cases' documents, and the read's span."""

    thread_cases: Mapping[str, int] = field(repr=False)
    documents: tuple[CaseDocument, ...] = field(repr=False)
    span: RequestSpan


def _parse_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and _HEX_ID.fullmatch(item) for item in value):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
    if len(set(value)) != len(value):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
    return tuple(value)


def _parse_rows(reply: object, requested: set[str]) -> tuple[dict[str, int], tuple[CaseDocument, ...]]:
    if not isinstance(reply, (list, tuple)):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
    thread_cases: dict[str, int] = {}
    cluster_threads: dict[int, tuple[str, ...]] = {}
    seen_documents: set[str] = set()
    seen_chunks: set[str] = set()
    documents: list[CaseDocument] = []
    for row in reply:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
        cluster_id, raw_thread_ids, doc_id, court, raw_chunk_ids = row
        if not (
            type(cluster_id) is int
            and isinstance(doc_id, str) and _HEX_ID.fullmatch(doc_id) and doc_id not in seen_documents
            and isinstance(court, str) and _COURT_ID.fullmatch(court)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
        thread_ids = _parse_ids(raw_thread_ids)
        chunk_ids = _parse_ids(raw_chunk_ids)
        if not thread_ids or not requested.issuperset(thread_ids) or not seen_chunks.isdisjoint(chunk_ids):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
        if cluster_id in cluster_threads:
            if thread_ids != cluster_threads[cluster_id]:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
        else:
            if any(chunk_id in thread_cases for chunk_id in thread_ids):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases")
            cluster_threads[cluster_id] = thread_ids
            thread_cases.update(dict.fromkeys(thread_ids, cluster_id))
        seen_documents.add(doc_id)
        seen_chunks.update(chunk_ids)
        documents.append(CaseDocument(cluster_id, doc_id, court, chunk_ids))
    return thread_cases, tuple(documents)


async def read_cases(
    record: RecordCoordinates, chunk_ids: Iterable[str], pipeline: str,
    *, connect: Connect = AsyncConnection.connect, clock: Callable[[], float] = time.monotonic,
    timeout: float = CITED_CASES_TIMEOUT_SECONDS,
) -> CaseRead:
    """Read the distinct thread chunks' cases and their documents under one deadline."""

    ids = list(dict.fromkeys(chunk_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> CaseRead:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "cited_cases")
        started = clock()
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            try:
                await cursor.execute(_CASES_SQL, (ids, pipeline))
                reply = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "cited_cases") from None
        thread_cases, documents = _parse_rows(reply, set(ids))
        return CaseRead(MappingProxyType(thread_cases), documents, RequestSpan(started, clock()))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "cited_cases")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "cited_cases") from None
    finally:
        if not task.done():
            task.cancel()
        # Close the socket before waiting for the driver, even on a caller disconnect.
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class SearchSet:
    """The documents and passages to search, with case and exclusion counts."""

    doc_ids: tuple[str, ...] = field(repr=False)
    chunk_ids: tuple[str, ...] = field(repr=False)
    cases: int
    outside_scope: int
    past_cap: int
    without_case: int


def search_set(
    thread_ids: Sequence[str], read: CaseRead, *, courts: Sequence[str] | None, cap: int = CITED_CASE_PASSAGE_CAP,
) -> SearchSet:
    """Keep a prefix of whole cases in thread order after applying the stated scope."""

    ids = tuple(dict.fromkeys(thread_ids))
    ordered_cases = dict.fromkeys(read.thread_cases[chunk_id] for chunk_id in ids if chunk_id in read.thread_cases)
    without_case = sum(chunk_id not in read.thread_cases for chunk_id in ids)
    by_case: dict[int, list[CaseDocument]] = {cluster_id: [] for cluster_id in ordered_cases}
    outside_scope = 0
    for document in sorted(read.documents, key=lambda document: document.doc_id):
        if not document.chunk_ids:
            continue
        if courts is not None and document.court not in courts:
            outside_scope += 1
        else:
            by_case[document.cluster_id].append(document)

    doc_ids: list[str] = []
    chunk_ids: list[str] = []
    cases = past_cap = 0
    for case_documents in by_case.values():
        if not case_documents:
            continue
        size = sum(len(document.chunk_ids) for document in case_documents)
        if past_cap or len(chunk_ids) + size > cap:
            past_cap += 1
            continue
        cases += 1
        for document in case_documents:
            doc_ids.append(document.doc_id)
            chunk_ids.extend(document.chunk_ids)
    return SearchSet(tuple(doc_ids), tuple(chunk_ids), cases, outside_scope, past_cap, without_case)


@dataclass(frozen=True, slots=True)
class Candidates:
    """Fused entries eligible for a passage read and their exclusion counts."""

    entries: tuple[PoolEntry, ...] = field(repr=False)
    left_out: Mapping[LeftOutReason, int]


def candidates_to_read(entries: Sequence[PoolEntry], own: FinalSet, pool: Sequence[PoolEntry]) -> Candidates:
    """Pass over chunks and duplicate clusters already held by the turn's own set."""

    left_out = dict.fromkeys(LEFT_OUT_REASONS, 0)
    own_ids = {hit.chunk_id for hit in own.hits}
    clusters = {entry.dupe_cluster for entry in pool if entry.chunk_id in own_ids}
    candidates: list[PoolEntry] = []
    for entry in entries:
        if entry.chunk_id in own_ids:
            left_out["in_set"] += 1
        elif entry.dupe_cluster in clusters:
            left_out["duplicate"] += 1
        else:
            candidates.append(entry)
    return Candidates(tuple(candidates), left_out)


@dataclass(frozen=True, slots=True)
class Selection:
    """The extended final set, the new passages in seat order, and exclusion counts."""

    final_set: FinalSet = field(repr=False)
    passages: tuple[Passage, ...] = field(repr=False)
    left_out: Mapping[LeftOutReason, int]


def _raw_score(entry: PoolEntry) -> float:
    score = entry.stage2_score
    assert score is not None
    return score


def select(
    own: FinalSet, pool: Sequence[PoolEntry], entries: Sequence[PoolEntry], found: Mapping[str, Passage],
    *, budget: int, stage_scored: bool, left_out: Mapping[LeftOutReason, int] | None = None,
) -> Selection:
    """Seat the best eligible entries under the remaining budget and append any missing pool entries."""

    excluded = {reason: (left_out or {}).get(reason, 0) for reason in LEFT_OUT_REASONS}
    if own.support_level == "none":
        return Selection(own, (), excluded)

    ordered = sorted(entries, key=lambda entry: (entry.pool_rank, entry.chunk_id))
    if stage_scored:
        ordered.sort(key=_raw_score, reverse=True)
    accepted: list[PoolEntry] = []
    clusters: set[str] = set()
    for candidate in ordered:
        if len(accepted) == CITED_CASE_SEATS:
            break
        if candidate.dupe_cluster in clusters:
            excluded["duplicate"] += 1
        else:
            accepted.append(candidate)
            clusters.add(candidate.dupe_cluster)

    tokens = sum(hit.tokens for hit in own.hits) + sum(found[entry.chunk_id].token_count for entry in accepted)
    while accepted and tokens > budget:
        tokens -= found[accepted.pop().chunk_id].token_count
        excluded["budget"] += 1

    pool_by_id = {entry.chunk_id: entry for entry in pool}
    next_pool_rank = max((entry.pool_rank for entry in pool), default=0) + 1
    hits: list[FinalHit] = []
    seated_passages: list[Passage] = []
    appended_entries: list[PoolEntry] = []
    for number, candidate in enumerate(accepted, start=len(own.hits) + 1):
        passage = found[candidate.chunk_id]
        entry = pool_by_id.get(candidate.chunk_id)
        if entry is None:
            entry = PoolEntry(
                candidate.chunk_id, next_pool_rank, 0.0, (), candidate.dupe_cluster, candidate.boilerplate,
                candidate.authority_tier, rank=next_pool_rank, cited_case=True,
            )
            appended_entries.append(entry)
            next_pool_rank += 1
        hits.append(FinalHit(
            number=number, chunk_id=candidate.chunk_id, pool_rank=entry.pool_rank, rank=entry.rank,
            stage2_score=candidate.stage2_score if stage_scored else None, authority_tier=candidate.authority_tier,
            seat="cited_case", object=None, doc_id=passage.doc_id, tokens=passage.token_count,
        ))
        seated_passages.append(replace(passage, pool_rank=entry.pool_rank))

    final_set = replace(
        own, hits=(*own.hits, *hits), cited_case_count=len(hits),
        appended_entries=(*own.appended_entries, *appended_entries),
    )
    return Selection(final_set, tuple(seated_passages), excluded)


def provenance_entry(
    state: SearchState, *, searched: SearchSet | None = None, dense_returned: int = 0, lexical_returned: int = 0,
    fused: int = 0, scored: int = 0, seated: int = 0, appended: int = 0,
    left_out: Mapping[LeftOutReason, int] | None = None,
) -> dict[str, object]:
    """Describe the search and its seats using words and counts alone."""

    return {
        "state": state,
        "cases": searched.cases if searched is not None else 0,
        "documents": len(searched.doc_ids) if searched is not None else 0,
        "passages": len(searched.chunk_ids) if searched is not None else 0,
        "outside_scope": searched.outside_scope if searched is not None else 0,
        "past_cap": searched.past_cap if searched is not None else 0,
        "without_case": searched.without_case if searched is not None else 0,
        "dense_returned": dense_returned,
        "lexical_returned": lexical_returned,
        "fused": fused,
        "scored": scored,
        "seated": seated,
        "appended": appended,
        "left_out": {reason: (left_out or {}).get(reason, 0) for reason in LEFT_OUT_REASONS},
    }
