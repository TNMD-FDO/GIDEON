"""Search the pinned lexical index for the turn's exact objects."""

import asyncio
import json
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from itertools import islice, zip_longest
from pathlib import Path
from typing import Final

import httpx

from gideon.turn import lexical
from gideon.turn.casenames import CaseNameForm
from gideon.turn.fusion import LegHit
from gideon.turn.objects import ObjectSearch, TurnObject, object_leg
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import FailureWord, State, TurnFailure, store_failure

# exempt: a starting bound, corrected by the M1 reading.
OBJECT_LEG_TIMEOUT_SECONDS: Final = 2.0
# exempt: a starting bound on the encoded request, since every search carries the whole message.
OBJECT_REQUEST_MAX_BYTES: Final = 16 * 1024 * 1024
CASE_NAME_MAX_CANDIDATES: Final = 50  # E95
CASE_NAME_MAX_GAPS: Final = 12  # E95

type CandidateCases = tuple[tuple[int, str], ...] | None


@dataclass(frozen=True, slots=True)
class CandidateResult:
    """Each form's case and document ids, or None for a full list, and the request span."""

    by_form: tuple[CandidateCases, ...]
    span: RequestSpan | None


@dataclass(frozen=True, slots=True)
class SearchResult:
    """One object search and its hits in store order."""

    search: ObjectSearch
    hits: tuple[LegHit, ...]


@dataclass(frozen=True, slots=True)
class ObjectLegResult:
    """Hits by object and the measured work of the shared request.

    ``owners`` maps each searched object to the first object in message order
    whose leg equals it, the one that seats the shared leg's hits. ``past_cap``
    lists the skipped objects in message order, and ``past_cap_legs`` counts
    their distinct legs.
    """

    by_object: dict[int, tuple[SearchResult, ...]]
    span: RequestSpan | None
    limit: int
    returned: int
    searches: int
    owners: dict[int, int]
    cap: int
    past_cap: tuple[int, ...]
    past_cap_legs: int


def _filter(search: ObjectSearch) -> dict[str, object]:
    clauses: list[dict[str, object]]
    if search.kind == "term" and search.field == "cluster_id":
        clauses = [{"term": {search.field: int(value)}} for value in search.values]
    elif search.kind == "term":
        clauses = [
            {"term": {search.field: {"value": value, "case_insensitive": True}}}
            for value in search.values
        ]
    else:
        clauses = [{"match_phrase": {search.field: value}} for value in search.values]
    if len(clauses) == 1:
        return clauses[0]
    return {"bool": {"should": clauses}}


def _encode_searches(bodies: Iterable[dict[str, object]], max_bytes: int, word: FailureWord) -> bytes:
    encoded = bytearray()
    for body in bodies:
        line = b"{}\n" + json.dumps(body, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(encoded) + len(line) > max_bytes:
            raise TurnFailure(State.INVALID_REQUEST, word)
        encoded.extend(line)
    return bytes(encoded)


def query_body(
    searches: Sequence[ObjectSearch], message: str, reservation: int, *, collapse: bool,
    courts: Sequence[str] | None = None, max_bytes: int = OBJECT_REQUEST_MAX_BYTES,
) -> bytes:
    """Encode the searches as NDJSON for the generation's multi-search endpoint.

    A request past ``max_bytes`` is refused as an invalid message before it grows further.
    """

    court_filters = [] if courts is None else [lexical.court_filter(courts)]
    def bodies() -> Iterator[dict[str, object]]:
        for search in searches:
            body = lexical.query_body(message, reservation, collapse=collapse)
            body["query"] = {"bool": {"filter": [_filter(search), *court_filters], "should": [body["query"]]}}
            body["sort"] = [{"_score": "desc"}, {"doc_id": "asc"}, {"ordinal": "asc"}]
            yield body

    return _encode_searches(bodies(), max_bytes, "message")


def _reply_items(reply: object, count: int) -> Iterator[dict[str, object]]:

    items = reply.get("responses") if isinstance(reply, dict) else None
    if not isinstance(items, list) or len(items) != count:
        raise TurnFailure(State.STORE_REPLY_INVALID, "objects")

    for item in items:
        if not isinstance(item, dict):
            raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
        status = item.get("status")
        if type(status) is not int:
            raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
        if status == HTTPStatus.NOT_FOUND:
            raise TurnFailure(State.NO_LIVE_GENERATION, "objects")
        if status != HTTPStatus.OK or "error" in item:
            raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
        yield item


def parse_reply(reply: object, searches: Sequence[ObjectSearch]) -> tuple[SearchResult, ...]:
    """Decode a complete multi-search reply in request order."""

    return tuple(
        SearchResult(search, lexical.parse_reply(item, leg="objects"))
        for search, item in zip(searches, _reply_items(reply, len(searches)), strict=True)
    )


def _intervals(form: CaseNameForm) -> dict[str, object]:
    return {"intervals": {"caption": {"all_of": {
        "ordered": True,
        "max_gaps": CASE_NAME_MAX_GAPS,
        "intervals": [
            {"match": {"query": form.left, "ordered": True}},
            {"any_of": {"intervals": [{"match": {"query": "v"}}, {"match": {"query": "vs"}}]}},
            {"match": {"query": form.right, "ordered": True}},
        ],
    }}}}


def candidates_body(
    forms: Sequence[CaseNameForm], *, courts: Sequence[str] | None = None,
    max_bytes: int = OBJECT_REQUEST_MAX_BYTES,
) -> bytes:
    """Encode a collapsed candidate search for each typed form."""

    court_filters = [] if courts is None else [lexical.court_filter(courts)]
    return _encode_searches(({
        "query": {"bool": {"filter": [_intervals(form), *court_filters]}},
        "collapse": {"field": "cluster_id"},
        "sort": [{"cluster_id": "asc"}],
        "size": CASE_NAME_MAX_CANDIDATES + 1,
        "track_total_hits": False,
        "_source": ["doc_id"],
    } for form in forms), max_bytes, "message")


def _candidate_cases(item: dict[str, object]) -> CandidateCases:
    shards = item.get("_shards")
    failed = shards.get("failed") if isinstance(shards, dict) else None
    hits = item.get("hits")
    rows = hits.get("hits") if isinstance(hits, dict) else None
    if (
        item.get("timed_out") is not False or type(failed) is not int or failed != 0
        or not isinstance(rows, list) or len(rows) > CASE_NAME_MAX_CANDIDATES + 1
    ):
        raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
    cases: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
        source, fields = row.get("_source"), row.get("fields")
        doc_id = source.get("doc_id") if isinstance(source, dict) else None
        ids = fields.get("cluster_id") if isinstance(fields, dict) else None
        if not (
            isinstance(doc_id, str) and doc_id.strip()
            and isinstance(ids, list) and len(ids) == 1 and type(ids[0]) is int and ids[0] not in cases
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, "objects")
        cases[ids[0]] = doc_id
    if len(cases) == CASE_NAME_MAX_CANDIDATES + 1:
        return None
    return tuple(sorted(cases.items()))


def parse_candidates(reply: object, forms: Sequence[CaseNameForm]) -> tuple[CandidateCases, ...]:
    """Read all collapsed candidate lists in request order, marking any full list."""

    return tuple(_candidate_cases(item) for item in _reply_items(reply, len(forms)))


def pin_order(obj: TurnObject, results: Sequence[SearchResult]) -> tuple[LegHit, ...]:
    """Give a matched name's cases alternating pins in ascending case order."""

    if obj.case_ids:
        ordered = sorted(results, key=lambda result: int(result.search.values[0]))
        return tuple(hit for rank in zip_longest(*(result.hits for result in ordered)) for hit in rank if hit is not None)
    return tuple(hit for result in results for hit in result.hits)


def _plan_legs(
    objects: Sequence[TurnObject], message: str, cap: int,
) -> tuple[dict[tuple[ObjectSearch, ...], int], dict[int, int], tuple[int, ...], int]:
    """Plan the first distinct legs in message order and account for repeats."""

    searched_legs: dict[tuple[ObjectSearch, ...], int] = {}
    owners: dict[int, int] = {}
    past_cap: list[int] = []
    skipped_legs: set[tuple[ObjectSearch, ...]] = set()
    for obj in objects:
        leg = object_leg(obj.exact, obj.indexed_spelling, message, case_ids=obj.case_ids)
        if not leg:
            continue
        if leg not in searched_legs and len(searched_legs) == cap:
            past_cap.append(obj.index)
            skipped_legs.add(leg)
            continue
        owners[obj.index] = searched_legs.setdefault(leg, obj.index)
    return searched_legs, owners, tuple(past_cap), len(skipped_legs)


async def _msearch(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, body: bytes,
    clock: Callable[[], float], timeout: float,
) -> tuple[object, RequestSpan]:
    try:
        password = password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise store_failure("objects", credential_empty=True)
        async with asyncio.timeout(timeout):
            started = clock()
            response = await client.post(
                f"/{index}/_msearch", auth=(user, password), content=body,
                headers={"Content-Type": "application/x-ndjson"},
            )
            span = RequestSpan(started, clock())
    except (TimeoutError, httpx.TimeoutException):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, "objects") from None
    except (OSError, UnicodeError, httpx.RequestError) as error:
        raise store_failure("objects", error=error) from None
    if response.status_code == HTTPStatus.NOT_FOUND:
        raise TurnFailure(State.NO_LIVE_GENERATION, "objects")
    if response.status_code != HTTPStatus.OK:
        raise store_failure("objects", status_code=response.status_code)
    try:
        reply = response.json()
    except ValueError:
        raise TurnFailure(State.STORE_REPLY_INVALID, "objects") from None
    return reply, span


async def search_candidates(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, forms: Sequence[CaseNameForm],
    *, courts: Sequence[str] | None = None,
    clock: Callable[[], float] = time.monotonic, timeout: float = OBJECT_LEG_TIMEOUT_SECONDS,
) -> CandidateResult:
    """Send the candidate forms in one request under the object leg deadline."""

    if not forms:
        return CandidateResult((), None)
    body = candidates_body(forms, courts=courts)
    reply, span = await _msearch(client, user, password_file, index, body, clock, timeout)
    return CandidateResult(parse_candidates(reply, forms), span)


async def search(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, message: str,
    objects: Sequence[TurnObject], reservation: int, cap: int, *, collapse: bool, courts: Sequence[str] | None = None,
    clock: Callable[[], float] = time.monotonic, timeout: float = OBJECT_LEG_TIMEOUT_SECONDS,
) -> ObjectLegResult:
    """Send the planned distinct legs once and return each searched object's results."""

    legs, owners, past_cap, past_cap_legs = _plan_legs(objects, message, cap)
    if not legs:
        return ObjectLegResult(
            {}, None, reservation, returned=0, searches=0, owners=owners,
            cap=cap, past_cap=past_cap, past_cap_legs=past_cap_legs,
        )

    searches = tuple(search for leg in legs for search in leg)
    body = query_body(searches, message, reservation, collapse=collapse, courts=courts)
    reply, span = await _msearch(client, user, password_file, index, body, clock, timeout)

    results = parse_reply(reply, searches)
    ordered = iter(results)
    by_owner = {owner: tuple(islice(ordered, len(leg))) for leg, owner in legs.items()}
    return ObjectLegResult(
        {index: by_owner[owner] for index, owner in owners.items()}, span, reservation,
        returned=sum(len(result.hits) for result in results), searches=len(results), owners=owners,
        cap=cap, past_cap=past_cap, past_cap_legs=past_cap_legs,
    )
