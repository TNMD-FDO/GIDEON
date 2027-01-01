"""Search each granted matter and read its reserved passages under the turn's tenant filters."""

import asyncio
import math
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

import httpx
import psycopg

from gideon.api.settings import RecordCoordinates
from gideon.turn import (
    dense,
    embedder,
    lexical,
    matterquery,
    notice,
    passages,
    readycount,
)
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import Connect, MattersGeneration, read_matters_generation
from gideon.turn.matterquery import Tenants, TenantsRefused
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.provenance import MatterCopies, MatterRun, RequestSpan
from gideon.turn.states import StageWord, State, TurnFailure, store_failure

# The upload builders' section words: a text file's, a sheet's, and a PDF's layout.
UPLOAD_SECTION_TYPES: Final = frozenset({"heading", "body", "table", "caption", "footnote", "unknown"})
type _Leg = Literal["matter_dense", "matter_lexical"]
type _Word = _Leg | Literal["matter_copies"] | StageWord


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
    clusters_by_kb: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    copies: Mapping[str, MatterCopies] = field(default_factory=lambda: MappingProxyType({}), repr=False)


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
    facts: readycount.Facts | None = field(default=None, repr=False)

    @property
    def counts(self) -> dict[str, dict[str, int]]:
        """Count shared chunks separately in every leg that returned them."""
        return {kb: {"dense": len(pair.dense), "lexical": len(pair.lexical)} for kb, pair in self.legs.items()}

    def provenance(self, reservation: int) -> MatterRun:
        """Keep the counts and every grant that returned each seat through the pool cut."""
        return MatterRun(
            self.generation.gen_id, reservation, self.counts, {seat.chunk_id: seat.kb_ids for seat in self.seats},
            {seat.chunk_id: seat.copies for seat in self.seats if seat.copies},
            documents=self.facts.provenance() if self.facts is not None else {},
        )


async def _whole_legs(legs: dict[str, TenantLegs], reader: readycount.Opened) -> None:
    pairs = {
        (kb, hit.doc_id)
        for kb, pair in legs.items() if kb in reader.facts.by_kb
        for hit in (*pair.dense, *pair.lexical)
    }
    whole = await reader.whole(pairs)
    for kb in reader.facts.by_kb:
        pair = legs[kb]
        legs[kb] = TenantLegs(
            tuple(hit for hit in pair.dense if (kb, hit.doc_id) in whole),
            tuple(hit for hit in pair.lexical if (kb, hit.doc_id) in whole),
        )


def _ordered(pair: TenantLegs, rrf_k: int) -> list[MatterHit]:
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

    return sorted(best.values(), key=priority)


def _deal(legs: Mapping[str, TenantLegs], rrf_k: int, reservation: int, collapse: bool) -> tuple[MatterSeat, ...]:
    # A shared chunk can carry a different name beyond another tenant's share of the seats.
    returned: dict[str, dict[str, str]] = defaultdict(dict)
    orders: list[Iterator[MatterHit]] = []
    for kb, pair in legs.items():
        hits = _ordered(pair, rrf_k)
        for hit in hits:
            returned[hit.chunk_id][kb] = hit.dupe_cluster
        orders.append(iter(hits))

    seats: list[MatterSeat] = []
    seated: set[str] = set()
    clusters: set[str] = set()
    while len(seats) < reservation:
        before = len(seats)
        for order in orders:
            for hit in order:
                names = returned[hit.chunk_id]
                if hit.chunk_id in seated or (collapse and not clusters.isdisjoint(names.values())):
                    continue
                seated.add(hit.chunk_id)
                if collapse:
                    clusters.update(names.values())
                seats.append(MatterSeat(
                    hit.chunk_id, len(seats) + 1, hit.dupe_cluster, tuple(sorted(names)),
                    hit.doc_id, hit.section_type, MappingProxyType(names),
                ))
                break
            if len(seats) == reservation:
                break
        if len(seats) == before:
            break
    return tuple(seats)


def _rows(reply: object, word: _Word, *, shape: Literal["query", "scroll", "search"] = "search") -> list[object]:
    if not isinstance(reply, dict):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)
    if shape in ("query", "scroll"):
        result = reply.get("result")
        if not isinstance(result, dict) or reply.get("status") != "ok":
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        if shape == "scroll" and result.get("next_page_offset", False) is not None:
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        rows = result.get("points")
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
    rows = _rows(reply, leg, shape="query" if leg == "matter_dense" else "search")
    for rank, row in enumerate(rows, start=1):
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


def _check_seat_names(reply: object, expected: Mapping[str, Mapping[str, str]], tenants: Tenants) -> None:
    """Require exactly one matching dense name for each lexical-only tenant and seat."""
    remaining = {(kb, chunk): name for kb, names in expected.items() for chunk, name in names.items()}
    for row in _rows(reply, "matter_copies", shape="scroll"):
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        kb = _identifier(payload, "kb_id", "matter_copies")
        # Whole-grant scrolls omit doc_id. A restricted read must account for every returned document.
        if ("doc_id" in payload or tenants.restriction is not None) and not tenants.permits(kb, payload.get("doc_id")):
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        chunk = _identifier(payload, "chunk_id", "matter_copies")
        if remaining.pop((kb, chunk), None) != _identifier(payload, "dupe_cluster", "matter_copies"):
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    if remaining:
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")


def _complete(aggregation: object) -> list[object]:
    """Refuse a terms aggregation that left any document outside its buckets."""
    if not isinstance(aggregation, dict) or not isinstance(aggregation.get("buckets"), list):
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    for key in ("sum_other_doc_count", "doc_count_error_upper_bound"):
        value = aggregation.get(key, 0)
        if type(value) is not int or value != 0:
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    return aggregation["buckets"]


def _buckets(aggregation: object, expected: Collection[str]) -> Iterator[tuple[str, int, dict[str, object]]]:
    """Require one complete bucket per requested id, with no unrequested names."""
    remaining = set(expected)
    for bucket in _complete(aggregation):
        if not isinstance(bucket, dict):
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        key = _identifier(bucket, "key", "matter_copies")
        count = bucket.get("doc_count")
        if key not in remaining or type(count) is not int or count < 1:
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        remaining.remove(key)
        yield key, count, bucket
    if remaining:
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")


def _members(
    bucket: dict[str, object], count: int, seat: MatterSeat, kb: str, cluster: str, tenants: Tenants,
) -> MatterCopies:
    # A large group's first hits can omit the seat, so its own bucket must still hold that chunk once. Another
    # seat's chunk may sit here too: a file bound in two matters is seated through one and grouped in the other.
    if not any(
        isinstance(row, dict) and row.get("key") == seat.chunk_id and row.get("doc_count") == 1
        for row in _complete(bucket.get("seats"))
    ):
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    members = bucket.get("members")
    hits = members.get("hits") if isinstance(members, dict) else None
    rows = hits.get("hits") if isinstance(hits, dict) else None
    if not isinstance(rows, list) or len(rows) != min(count, matterquery.COPY_LIMIT + 1):
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    seen: set[str] = set()
    others: list[tuple[str, str]] = []
    for row in rows:
        source = _fields(row, "matter_copies", tenants)
        if source.get("kb_id") != kb or source.get("dupe_cluster") != cluster:
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        chunk = _identifier(source, "chunk_id", "matter_copies")
        doc = _identifier(source, "doc_id", "matter_copies")
        if chunk in seen or (chunk == seat.chunk_id and doc != seat.doc_id):
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
        seen.add(chunk)
        if chunk != seat.chunk_id and len(others) < matterquery.COPY_LIMIT:
            others.append((chunk, doc))
    if len(rows) == count and seat.chunk_id not in seen:
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    return MatterCopies(count - 1, tuple(others))


def _copies(
    reply: object, seats: tuple[MatterSeat, ...], requested: Mapping[str, Mapping[str, str]], tenants: Tenants,
) -> tuple[MatterSeat, ...]:
    """Accept each count only under the tenant and cluster that credited the seat."""
    if not isinstance(reply, dict) or _rows(reply, "matter_copies"):
        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    aggregations = reply.get("aggregations")
    by_kb = aggregations.get("by_kb") if isinstance(aggregations, dict) else None
    by_chunk = {seat.chunk_id: seat for seat in seats}
    copies: dict[str, dict[str, MatterCopies]] = defaultdict(dict)
    for kb, total, tenant in _buckets(by_kb, requested.keys()):
        groups = requested[kb]
        for cluster, count, bucket in _buckets(tenant.get("clusters"), groups.keys()):
            seat = by_chunk[groups[cluster]]
            copies[seat.chunk_id][kb] = _members(bucket, count, seat, kb, cluster, tenants)
            total -= count
        if total != 0:
            raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
    return tuple(replace(seat, copies=MappingProxyType(copies[seat.chunk_id])) for seat in seats)


async def _whole_copies(seats: tuple[MatterSeat, ...], reader: readycount.Opened) -> tuple[MatterSeat, ...]:
    pairs = {
        (kb, doc)
        for seat in seats for kb, group in seat.copies.items() if kb in reader.facts.by_kb
        for _, doc in group.members
    }
    whole = await reader.whole(pairs)
    filtered: list[MatterSeat] = []
    for seat in seats:
        copies = dict(seat.copies)
        for kb, group in seat.copies.items():
            if kb not in reader.facts.by_kb:
                continue
            unchecked = group.count - len(group.members)
            members = tuple(member for member in group.members if (kb, member[1]) in whole)
            copies[kb] = MatterCopies(len(members) + unchecked, members, unchecked)
        filtered.append(replace(seat, copies=MappingProxyType(copies)))
    return tuple(filtered)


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


async def _together(*tasks: asyncio.Task[Any]) -> None:
    """Cancel and drain sibling requests before propagating a failure."""
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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

    kb_ids = tuple(kb for kb in tenants.ids if not kb.startswith("session:"))
    snapshot = readycount.opened(
        record, kb_ids, notice.MATTER_FAILED_NAME_CAP, connect=connect,
    ) if kb_ids else nullcontext()
    async with snapshot as reader:
        singles = tenants.singles()
        tasks = [
            asyncio.create_task(request(single, leg))
            for single in singles for leg in ("matter_dense", "matter_lexical")
        ]
        await _together(*tasks)
        replies = [task.result() for task in tasks]

        legs = {
            kb: TenantLegs(dense_reply[0], lexical_reply[0])
            for kb, dense_reply, lexical_reply in zip(tenants.ids, replies[::2], replies[1::2], strict=True)
        }
        if reader is not None:
            await _whole_legs(legs, reader)
        seats = _deal(legs, rrf_k, reservation, collapse)
        spans = tuple(span for _, span in replies)
        if collapse and seats:
            # A regroup writes one store and then the other, so a chunk both legs returned under two names is mid-write.
            for seat in seats:
                for kb in seat.kb_ids:
                    pair = legs[kb]
                    if len({hit.dupe_cluster for hit in (*pair.dense, *pair.lexical) if hit.chunk_id == seat.chunk_id}) > 1:
                        raise TurnFailure(State.STORE_REPLY_INVALID, "matter_copies")
            requested: dict[str, dict[str, str]] = defaultdict(dict)
            for seat in seats:
                for kb, cluster in seat.clusters_by_kb.items():
                    requested[kb][cluster] = seat.chunk_id
            expected: dict[str, dict[str, str]] = defaultdict(dict)
            for kb, groups in requested.items():
                dense_ids = {hit.chunk_id for hit in legs[kb].dense}
                for cluster, chunk in groups.items():
                    if chunk not in dense_ids:
                        expected[kb][chunk] = cluster

            async def read_copies() -> tuple[tuple[MatterSeat, ...], RequestSpan]:
                reply, span = await _post(
                    lexical_client, f"/{generation.stores.lexical_index}/_search",
                    matterquery.copies_body(requested, tenants=tenants), lexical_password_file,
                    user=lexical_user, word="matter_copies", clock=clock, timeout=lexical_timeout,
                )
                return _copies(reply, seats, requested, tenants), span

            async def check_names() -> RequestSpan:
                reply, span = await _post(
                    dense_client, f"/collections/{generation.stores.dense_collection}/points/scroll",
                    matterquery.seat_names_body(expected, tenants=tenants), dense_key_file,
                    user=None, word="matter_copies", clock=clock, timeout=dense_timeout,
                )
                _check_seat_names(reply, expected, tenants)
                return span

            if expected:
                copies_task = asyncio.create_task(read_copies())
                names_task = asyncio.create_task(check_names())
                await _together(copies_task, names_task)
                seats, span = copies_task.result()
                spans = (*spans, span, names_task.result())
            else:
                seats, span = await read_copies()
                spans = (*spans, span)
            if reader is not None:
                seats = await _whole_copies(seats, reader)
        return MatterSearch(
            generation, MappingProxyType(legs), seats, spans, facts=reader.facts if reader is not None else None,
        )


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
