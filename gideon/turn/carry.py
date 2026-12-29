"""Read a parent answer's passage thread and select passages to carry forward."""

import asyncio
import re
import time
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from typing import Final, Literal, get_args

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.finalset import FinalHit, FinalSet
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import Connect
from gideon.turn.matterlegs import MatterPassageWithMetadata
from gideon.turn.passages import Passage, PassageWithMetadata
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.states import State, TurnFailure

# exempt: starting bounds, corrected by the M1 reading.
CARRY_TIMEOUT_SECONDS: Final = 2.0
CARRY_ROW_WAIT_SECONDS: Final = 0.5
CARRY_POLL_INTERVAL_SECONDS: Final = 0.05
# exempt: bound the number of chunk ids held by one row.
THREAD_CAP: Final = 64
_CHUNK_ID: Final = re.compile(r"[0-9a-f]{64}")
# SQL NULL marks an absent path. Malformed containers project a non-list and
# malformed citation entries project a null element, both refused by the parser.
_PARENT_SQL: Final = """WITH parent AS (
    SELECT gate_report #> '{citations,pincite_hits}' AS cited,
        provenance #> '{carry,held_ids}' AS held,
        evidence, provenance #> '{carry,held_matter_ids}' AS held_matter
    FROM public.turn_log
    WHERE chat_id = %s AND message_id = %s
    ORDER BY at DESC, id DESC
    LIMIT 1
)
SELECT CASE
    WHEN cited IS NULL THEN NULL
    WHEN jsonb_typeof(cited) = 'array' THEN (
        SELECT COALESCE(jsonb_agg(
            CASE WHEN jsonb_typeof(hit -> 'number') = 'number'
                AND (hit ->> 'number') ~ '^[1-9][0-9]*$'
                THEN hit -> 'chunk_id' END
            ORDER BY hit -> 'number', ordinal
        ), '[]'::jsonb)
        FROM jsonb_array_elements(cited) WITH ORDINALITY AS hits(hit, ordinal)
    ) ELSE 'false'::jsonb END,
    CASE WHEN held IS NULL OR jsonb_typeof(held) = 'array' THEN held ELSE 'false'::jsonb END,
    CASE WHEN (evidence IS NULL OR jsonb_typeof(evidence) = 'array')
        AND (held_matter IS NULL OR jsonb_typeof(held_matter) = 'array') THEN (
        SELECT COALESCE(jsonb_agg(hit -> 'chunk_id' ORDER BY ordinal), '[]'::jsonb)
        FROM jsonb_array_elements(evidence) WITH ORDINALITY AS hits(hit, ordinal)
        WHERE hit ->> 'authority_tier' = 'matter'
    ) || COALESCE(held_matter, '[]'::jsonb) ELSE 'false'::jsonb END
FROM parent"""

ThreadState = Literal["off", "no_parent", "no_row", "empty", "cited", "held"]
LeftOutReason = Literal["in_set", "not_in_generation", "outside_grant", "duplicate", "outside_scope", "budget"]
LEFT_OUT_REASONS: Final[tuple[LeftOutReason, ...]] = get_args(LeftOutReason)


@dataclass(frozen=True, slots=True)
class Thread:
    """The state of the parent read and the last cited chunk ids in order."""

    state: ThreadState
    chunk_ids: tuple[str, ...] = field(default=(), repr=False)
    matter_ids: frozenset[str] = field(default=frozenset(), repr=False)


def _parse_ids(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and _CHUNK_ID.fullmatch(item) for item in value):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "carry")
    return tuple(dict.fromkeys(value))


def _parse_rows(reply: object) -> Thread:
    if not isinstance(reply, (list, tuple)) or len(reply) > 1:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "carry")
    if not reply:
        return Thread("no_row")
    row = reply[0]
    if not isinstance(row, tuple) or len(row) != 3:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "carry")
    cited, held, matter = (_parse_ids(value) for value in row)
    ids = (cited or held)[:THREAD_CAP]
    if not ids:
        return Thread("empty")
    return Thread("cited" if cited else "held", ids, frozenset(matter).intersection(ids))


async def read_thread(
    record: RecordCoordinates, chat_id: str, parent_message_id: str,
    *, connect: Connect = AsyncConnection.connect, clock: Callable[[], float] = time.monotonic,
    timeout: float = CARRY_TIMEOUT_SECONDS, row_wait: float = CARRY_ROW_WAIT_SECONDS,
) -> Thread:
    """Read the latest matching parent row, polling only for an absent row under one deadline."""

    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> Thread:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "carry")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            wait_until = clock() + row_wait
            while True:
                await cursor.execute(_PARENT_SQL, (chat_id, parent_message_id))
                try:
                    reply = await cursor.fetchall()
                except DataError:
                    raise TurnFailure(State.RECORD_REPLY_INVALID, "carry") from None
                thread = _parse_rows(reply)
                if thread.state != "no_row":
                    return thread
                remaining = wait_until - clock()
                if remaining <= 0:
                    return thread
                await asyncio.sleep(min(CARRY_POLL_INTERVAL_SECONDS, remaining))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "carry")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "carry") from None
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


def provenance_entry(
    thread: Thread, *, seated: int, left_out: Mapping[LeftOutReason, int] | None = None,
) -> dict[str, object]:
    """Describe the thread and its seats by words and counts, never by id."""

    return {
        "state": thread.state,
        "thread_size": len(thread.chunk_ids),
        "seated": seated,
        "left_out": dict.fromkeys(LEFT_OUT_REASONS, 0) if left_out is None else dict(left_out),
    }


@dataclass(frozen=True, slots=True)
class Selection:
    """The extended final set, carried passages in seat order, and exclusion counts."""

    final_set: FinalSet = field(repr=False)
    passages: tuple[Passage | MatterPassage, ...] = field(repr=False)
    left_out: Mapping[LeftOutReason, int]


def matter_cluster(content_hash: str) -> str:
    """Keep matter content hashes in a separate duplicate space from corpus clusters."""
    return f"matter:{content_hash}"


def select(
    thread: Thread, own: FinalSet, pool: Sequence[PoolEntry], found: Mapping[str, PassageWithMetadata],
    missing_ids: Set[str], *, matter: Mapping[str, MatterPassageWithMetadata], courts: Sequence[str] | None,
    tier_for: Callable[[str, str], str], budget: int,
) -> Selection:
    """Seat the eligible thread's prefix under the remaining token budget.

    ``pool`` is the reply's pool with any tail ``own`` appended, so the carried tail ranks after it.
    """

    left_out = dict.fromkeys(LEFT_OUT_REASONS, 0)
    if own.support_level == "none":
        return Selection(own, (), left_out)

    own_ids = {hit.chunk_id for hit in own.hits}
    pool_by_id = {entry.chunk_id: entry for entry in pool}
    clusters = {entry.dupe_cluster for entry in pool if entry.chunk_id in own_ids}
    accepted: list[PassageWithMetadata | MatterPassageWithMetadata] = []
    for chunk_id in thread.chunk_ids:
        if chunk_id in own_ids:
            left_out["in_set"] += 1
            continue
        candidate: PassageWithMetadata | MatterPassageWithMetadata
        if chunk_id in thread.matter_ids:
            if chunk_id not in matter:
                left_out["outside_grant"] += 1
                continue
            candidate = matter[chunk_id]
            cluster = matter_cluster(candidate.dupe_cluster)
        else:
            if chunk_id in missing_ids:
                left_out["not_in_generation"] += 1
                continue
            candidate = found[chunk_id]
            cluster = candidate.dupe_cluster
        if cluster in clusters:
            left_out["duplicate"] += 1
        elif isinstance(candidate, PassageWithMetadata) and courts is not None and candidate.court not in courts:
            left_out["outside_scope"] += 1
        else:
            accepted.append(candidate)
            clusters.add(cluster)

    tokens = sum(hit.tokens for hit in own.hits) + sum(candidate.passage.token_count for candidate in accepted)
    while accepted and tokens > budget:
        tokens -= accepted.pop().passage.token_count
        left_out["budget"] += 1

    hits: list[FinalHit] = []
    carried_passages: list[Passage | MatterPassage] = []
    appended_entries: list[PoolEntry] = []
    next_pool_rank = max((entry.pool_rank for entry in pool), default=0) + 1
    for number, candidate in enumerate(accepted, start=len(own.hits) + 1):
        passage = candidate.passage
        tier = "matter" if isinstance(candidate, MatterPassageWithMetadata) else tier_for(candidate.court, candidate.precedential)
        entry = pool_by_id.get(passage.chunk_id)
        if entry is None:
            entry = PoolEntry(
                passage.chunk_id, next_pool_rank, 0.0, (), candidate.dupe_cluster, candidate.boilerplate, tier,
                rank=next_pool_rank, carried=True,
            )
            appended_entries.append(entry)
            next_pool_rank += 1
        hits.append(FinalHit(
            number=number, chunk_id=passage.chunk_id, pool_rank=entry.pool_rank, rank=entry.rank,
            stage2_score=entry.stage2_score, authority_tier=tier, seat="carried", object=None,
            doc_id=passage.doc_id, tokens=passage.token_count,
        ))
        carried_passages.append(replace(passage, pool_rank=entry.pool_rank))

    final_set = replace(
        own, hits=(*own.hits, *hits), carried_count=len(hits),
        appended_entries=(*own.appended_entries, *appended_entries),
    )
    return Selection(final_set, tuple(carried_passages), left_out)
