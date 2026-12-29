"""Search each granted matter and read its reserved passages under the turn's tenant filters."""

import asyncio
import math
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal

import httpx
import psycopg

from gideon.api.settings import RecordCoordinates
from gideon.turn import dense, embedder, lexical, matterquery, passages
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import Connect, MattersGeneration, read_matters_generation
from gideon.turn.matterquery import Tenants, TenantsRefused
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.provenance import MatterRun, RequestSpan
from gideon.turn.states import StageWord, State, TurnFailure, store_failure

# The upload builders' section words: a text file's, a sheet's, and a PDF's layout.
UPLOAD_SECTION_TYPES: Final = frozenset({"heading", "body", "table", "caption", "footnote", "unknown"})
type _Leg = Literal["matter_dense", "matter_lexical"]
type _Word = _Leg | StageWord


@dataclass(frozen=True, slots=True)
class MatterHit:
    """One ranked upload chunk from one tenant's reply."""

    chunk_id: str
    rank: int
    dupe_cluster: str = field(repr=False)
    kb_id: str
    doc_id: str
    section_type: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class MatterSeat:
    """One distinct chunk dealt to the pool, with every tenant that returned it."""

    chunk_id: str
    matter_rank: int
    dupe_cluster: str = field(repr=False)
    kb_ids: tuple[str, ...]
    doc_id: str
    section_type: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class TenantLegs:
    """A single matter's two legs in store order."""

    dense: tuple[MatterHit, ...]
    lexical: tuple[MatterHit, ...]


@dataclass(frozen=True, slots=True)
class MatterSearch:
    """All legs and seats from one pinned matters generation."""

    generation: MattersGeneration
    legs: Mapping[str, TenantLegs]
    seats: tuple[MatterSeat, ...]
    spans: tuple[RequestSpan, ...] = field(repr=False)

    @property
    def counts(self) -> dict[str, dict[str, int]]:
        """Count shared chunks separately in every leg that returned them."""
        return {kb: {"dense": len(pair.dense), "lexical": len(pair.lexical)} for kb, pair in self.legs.items()}

    def provenance(self, reservation: int) -> MatterRun:
        """Keep the counts and every grant that returned each seat through the pool cut."""
        return MatterRun(
            self.generation.gen_id, reservation, self.counts, {seat.chunk_id: seat.kb_ids for seat in self.seats},
        )


def _ordered(pair: TenantLegs, rrf_k: int) -> Iterator[MatterHit]:
    """Fuse just this tenant's legs, breaking ties as in the corpus."""
    ranks: dict[str, list[int]] = defaultdict(list)
    best: dict[str, MatterHit] = {}
    for hit in (*pair.dense, *pair.lexical):
        ranks[hit.chunk_id].append(hit.rank)
        previous = best.get(hit.chunk_id)
        if previous is None or hit.rank < previous.rank:
            best[hit.chunk_id] = hit

    def priority(hit: MatterHit) -> tuple[float, int, str]:
        score = math.fsum(1 / (rrf_k + rank) for rank in ranks[hit.chunk_id])
        return -score, hit.rank, hit.chunk_id

    return iter(sorted(best.values(), key=priority))


def _deal(legs: Mapping[str, TenantLegs], rrf_k: int, reservation: int, collapse: bool) -> tuple[MatterSeat, ...]:
    # Collect all returning ids before the first seat, even for a hit beyond another tenant's share.
    returned: dict[str, set[str]] = defaultdict(set)
    for kb, pair in legs.items():
        for hit in (*pair.dense, *pair.lexical):
            returned[hit.chunk_id].add(kb)

    orders = [_ordered(pair, rrf_k) for pair in legs.values()]
    seats: list[MatterSeat] = []
    seated: set[str] = set()
    clusters: set[str] = set()
    while len(seats) < reservation:
        before = len(seats)
        for order in orders:
            for hit in order:
                if hit.chunk_id in seated or (collapse and hit.dupe_cluster in clusters):
                    continue
                seated.add(hit.chunk_id)
                clusters.add(hit.dupe_cluster)
                seats.append(MatterSeat(
                    hit.chunk_id, len(seats) + 1, hit.dupe_cluster, tuple(sorted(returned[hit.chunk_id])),
                    hit.doc_id, hit.section_type,
                ))
                break
            if len(seats) == reservation:
                break
        if len(seats) == before:
            break
    return tuple(seats)


def _rows(reply: object, word: _Word) -> list[object]:
    if not isinstance(reply, dict):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    if word == "matter_dense":
        result = reply.get("result")
        rows = result.get("points") if isinstance(result, dict) and reply.get("status") == "ok" else None
    else:
        shards = reply.get("_shards")
        failed = shards.get("failed") if isinstance(shards, dict) else None
        if reply.get("timed_out") is not False or type(failed) is not int or failed != 0:
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        hits = reply.get("hits")
        rows = hits.get("hits") if isinstance(hits, dict) else None
    if not isinstance(rows, list):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    return rows


def _fields(row: object, word: _Word, tenants: Tenants) -> dict[str, object]:
    key = "payload" if word == "matter_dense" else "_source"
    source = row.get(key) if isinstance(row, dict) else None
    if not isinstance(source, dict) or not tenants.permits(source.get("kb_id"), source.get("doc_id")):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    return source


def _identifier(source: dict[str, object], key: str, word: _Word) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value:
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    return value


def _section(source: dict[str, object], word: _Word) -> str:
    section = source.get("section_type")
    if not isinstance(section, str) or section not in UPLOAD_SECTION_TYPES:
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    return section


def _hits(reply: object, leg: _Leg, tenant: Tenants) -> tuple[MatterHit, ...]:
    hits: list[MatterHit] = []
    seen: set[str] = set()
    for rank, row in enumerate(_rows(reply, leg), start=1):
        source = _fields(row, leg, tenant)
        chunk_id = _identifier(source, "chunk_id", leg)
        if chunk_id in seen or type(source.get("boilerplate")) is not bool:
            raise TurnFailure(State.STORE_REPLY_INVALID, leg)
        seen.add(chunk_id)
        hits.append(MatterHit(
            chunk_id, rank, _identifier(source, "dupe_cluster", leg), tenant.ids[0],
            _identifier(source, "doc_id", leg), _section(source, leg),
        ))
    return tuple(hits)


async def _post(
    client: httpx.AsyncClient, path: str, body: dict[str, object], secret_file: Path, *,
    user: str | None, word: _Word, clock: Callable[[], float], timeout: float,
) -> tuple[object, RequestSpan]:
    try:
        secret = secret_file.read_text(encoding="utf-8").strip()
        if not secret:
            raise store_failure(word, credential_empty=True)
        async with asyncio.timeout(timeout):
            started = clock()
            if user is None:
                response = await client.post(path, headers={"api-key": secret}, json=body)
            else:
                response = await client.post(path, auth=(user, secret), json=body)
            span = RequestSpan(started, clock())
    except (TimeoutError, httpx.TimeoutException):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, word) from None
    except (OSError, UnicodeError, httpx.RequestError) as error:
        raise store_failure(word, error=error) from None
    if response.status_code == HTTPStatus.NOT_FOUND:
        raise TurnFailure(State.NO_LIVE_GENERATION, word)
    if response.status_code != HTTPStatus.OK:
        raise store_failure(word, status_code=response.status_code)
    try:
        return response.json(), span
    except (ValueError, RecursionError):
        raise TurnFailure(State.STORE_REPLY_INVALID, word) from None


async def search(
    dense_client: httpx.AsyncClient, lexical_client: httpx.AsyncClient, record: RecordCoordinates, *,
    dense_key_file: Path, lexical_user: str, lexical_password_file: Path, tenants: Tenants,
    message: str, embedded: embedder.EmbeddedQuery, space: embedder.EmbeddingSpace,
    leg_limit: int, rrf_k: int, rescore: bool, oversampling: float, collapse: bool, reservation: int,
    clock: Callable[[], float] = time.monotonic, connect: Connect = psycopg.AsyncConnection.connect,
    dense_timeout: float = dense.DENSE_TIMEOUT_SECONDS, lexical_timeout: float = lexical.LEXICAL_TIMEOUT_SECONDS,
) -> MatterSearch:
    """Search the original message in every granted tenant under per-request deadlines."""
    if type(tenants) is not Tenants:
        raise TenantsRefused()
    generation = await read_matters_generation(record, connect=connect)
    reason = embedder.check_space(space, generation.embedding_space, embedded)
    if reason is not None:
        raise TurnFailure(State.EMBEDDER_OUTSIDE_SPACE, reason)
    vector = embedded.vectors[0]

    async def request(single: Tenants, leg: _Leg) -> tuple[tuple[MatterHit, ...], RequestSpan]:
        if leg == "matter_dense":
            body = matterquery.dense_body(vector, leg_limit, tenants=single)
            if rescore:
                body["params"] = {"quantization": {"rescore": True, "oversampling": oversampling}}
            reply, span = await _post(
                dense_client, f"/collections/{generation.stores.dense_collection}/points/query", body,
                dense_key_file, user=None, word=leg, clock=clock, timeout=dense_timeout,
            )
        else:
            reply, span = await _post(
                lexical_client, f"/{generation.stores.lexical_index}/_search",
                matterquery.lexical_body(message, leg_limit, tenants=single), lexical_password_file,
                user=lexical_user, word=leg, clock=clock, timeout=lexical_timeout,
            )
        return _hits(reply, leg, single), span

    singles = tenants.singles()
    tasks = [
        asyncio.create_task(request(single, leg))
        for single in singles for leg in ("matter_dense", "matter_lexical")
    ]
    try:
        replies = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    legs = {
        kb: TenantLegs(dense_reply[0], lexical_reply[0])
        for kb, dense_reply, lexical_reply in zip(tenants.ids, replies[::2], replies[1::2], strict=True)
    }
    seats = _deal(legs, rrf_k, reservation, collapse)
    return MatterSearch(generation, MappingProxyType(legs), seats, tuple(span for _, span in replies))


async def fetch(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, entries: Sequence[PoolEntry], *,
    tenants: Tenants, word: StageWord = "passages", timeout: float = passages.PASSAGES_TIMEOUT_SECONDS,
) -> dict[str, MatterPassage]:
    """Read every selected matter chunk in one search under the turn's whole grant."""
    if type(tenants) is not Tenants:
        raise TenantsRefused()
    ranks = {entry.chunk_id: entry.pool_rank for entry in entries}
    if not ranks:
        return {}
    reply, _ = await _post(
        client, f"/{index}/_search", matterquery.passages_body(tuple(ranks), tenants=tenants),
        password_file, user=user, word=word, clock=time.monotonic, timeout=timeout,
    )
    found: dict[str, MatterPassage] = {}
    for row in _rows(reply, word):
        source = _fields(row, word, tenants)
        chunk_id = _identifier(source, "chunk_id", word)
        text, count = source.get("text"), source.get("token_count")
        if (
            chunk_id not in ranks or chunk_id in found or not isinstance(text, str) or not text
            or type(count) is not int or count <= 0
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        found[chunk_id] = MatterPassage(
            chunk_id, ranks[chunk_id], _section(source, word), text, _identifier(source, "doc_id", word), count,
        )
    if found.keys() != ranks.keys():
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    return found


@dataclass(frozen=True, slots=True)
class MatterPassageWithMetadata:
    """An unranked matter passage with its duplicate and boilerplate metadata."""

    passage: MatterPassage = field(repr=False)
    dupe_cluster: str = field(repr=False)
    boilerplate: bool


async def fetch_by_id(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, chunk_ids: Sequence[str], *,
    tenants: Tenants, word: StageWord = "carry", timeout: float = passages.PASSAGES_TIMEOUT_SECONDS,
) -> dict[str, MatterPassageWithMetadata]:
    """Read the requested chunks visible under the grant, allowing missing chunks."""
    if type(tenants) is not Tenants:
        raise TenantsRefused()
    if not chunk_ids:
        return {}
    reply, _ = await _post(
        client, f"/{index}/_search", matterquery.carry_body(chunk_ids, tenants=tenants),
        password_file, user=user, word=word, clock=time.monotonic, timeout=timeout,
    )
    requested = set(chunk_ids)
    found: dict[str, MatterPassageWithMetadata] = {}
    for row in _rows(reply, word):
        source = _fields(row, word, tenants)
        chunk_id = _identifier(source, "chunk_id", word)
        count, boilerplate = source.get("token_count"), source.get("boilerplate")
        if (
            chunk_id not in requested or chunk_id in found or type(count) is not int or count <= 0
            or type(boilerplate) is not bool
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        passage = MatterPassage(
            chunk_id, 0, _section(source, word), _identifier(source, "text", word),
            _identifier(source, "doc_id", word), count,
        )
        found[chunk_id] = MatterPassageWithMetadata(passage, _identifier(source, "dupe_cluster", word), boilerplate)
    return found
