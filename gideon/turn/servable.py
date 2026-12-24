"""Check that both stores hold a member of the pinned generation."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from pathlib import Path

import httpx

from gideon.turn import dense, lexical
from gideon.turn.generation import PinnedGeneration
from gideon.turn.provenance import RequestSpan
from gideon.turn.states import LegWord, State, TurnFailure, store_failure


async def _read_member(
    credential_file: Path, request: Callable[[str], Awaitable[httpx.Response]],
    has_member: Callable[[object], bool], *, leg: LegWord, clock: Callable[[], float], timeout: float,
) -> tuple[bool, RequestSpan]:
    try:
        credential = credential_file.read_text(encoding="utf-8").strip()
        if not credential:
            raise store_failure(leg, credential_empty=True)
        async with asyncio.timeout(timeout):
            started = clock()
            response = await request(credential)
            span = RequestSpan(started, clock())
    except (TimeoutError, httpx.TimeoutException):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, leg) from None
    except (OSError, UnicodeError, httpx.RequestError) as error:
        raise store_failure(leg, error=error) from None
    if response.status_code == HTTPStatus.NOT_FOUND:
        return False, span
    if response.status_code != HTTPStatus.OK:
        raise store_failure(leg, status_code=response.status_code)
    try:
        reply = response.json()
    except ValueError:
        raise TurnFailure(State.STORE_REPLY_INVALID, leg) from None
    return has_member(reply), span


def _dense_has_member(reply: object) -> bool:
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        raise TurnFailure(State.STORE_REPLY_INVALID, "dense")
    result = reply.get("result")
    points = result.get("points") if isinstance(result, dict) else None
    if not isinstance(points, list):
        raise TurnFailure(State.STORE_REPLY_INVALID, "dense")
    if not points:
        return False
    point = points[0]
    point_id = point.get("id") if isinstance(point, dict) else None
    if not ((type(point_id) is int and point_id >= 0) or (isinstance(point_id, str) and point_id)):
        raise TurnFailure(State.STORE_REPLY_INVALID, "dense")
    return True


def _lexical_has_member(reply: object) -> bool:
    if not isinstance(reply, dict) or reply.get("timed_out") is not False:
        raise TurnFailure(State.STORE_REPLY_INVALID, "lexical")
    shards = reply.get("_shards")
    failed = shards.get("failed") if isinstance(shards, dict) else None
    if type(failed) is not int or failed != 0:
        raise TurnFailure(State.STORE_REPLY_INVALID, "lexical")
    hits = reply.get("hits")
    total = hits.get("total") if isinstance(hits, dict) else None
    if not isinstance(total, dict):
        raise TurnFailure(State.STORE_REPLY_INVALID, "lexical")
    value, relation = total.get("value"), total.get("relation")
    if type(value) is not int or value < 0 or relation not in ("eq", "gte") or (value == 0 and relation != "eq"):
        raise TurnFailure(State.STORE_REPLY_INVALID, "lexical")
    return value > 0


async def read_dense(
    client: httpx.AsyncClient, key_file: Path, collection: str, *,
    clock: Callable[[], float] = time.monotonic, timeout: float = dense.DENSE_TIMEOUT_SECONDS,
) -> tuple[bool, RequestSpan]:
    """Scroll for one Qdrant point and return whether it exists and the request span."""

    return await _read_member(
        key_file,
        lambda key: client.post(
            f"/collections/{collection}/points/scroll", headers={"api-key": key},
            json={"limit": 1, "with_payload": False, "with_vector": False},
        ),
        _dense_has_member, leg="dense", clock=clock, timeout=timeout,
    )


async def read_lexical(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, *,
    clock: Callable[[], float] = time.monotonic, timeout: float = lexical.LEXICAL_TIMEOUT_SECONDS,
) -> tuple[bool, RequestSpan]:
    """Count up to one OpenSearch hit and return whether it exists and the request span."""

    return await _read_member(
        password_file,
        lambda password: client.post(
            f"/{index}/_search", auth=(user, password), json={"size": 0, "track_total_hits": 1},
        ),
        _lexical_has_member, leg="lexical", clock=clock, timeout=timeout,
    )


async def check(
    dense_client: httpx.AsyncClient, lexical_client: httpx.AsyncClient, generation: PinnedGeneration, *,
    dense_key_file: Path, lexical_user: str, lexical_password_file: Path, clock: Callable[[], float] = time.monotonic,
) -> tuple[RequestSpan, RequestSpan]:
    """Check both stores concurrently and return their spans in dense, lexical order."""

    dense_result, lexical_result = await asyncio.gather(
        read_dense(dense_client, dense_key_file, generation.stores.dense_collection, clock=clock),
        read_lexical(lexical_client, lexical_user, lexical_password_file, generation.stores.lexical_index, clock=clock),
        return_exceptions=True,
    )
    if not isinstance(dense_result, BaseException) and not dense_result[0]:
        raise TurnFailure(State.NO_LIVE_GENERATION, "dense")
    if not isinstance(lexical_result, BaseException) and not lexical_result[0]:
        raise TurnFailure(State.NO_LIVE_GENERATION, "lexical")
    if isinstance(dense_result, BaseException):
        raise dense_result
    if isinstance(lexical_result, BaseException):
        raise lexical_result
    return dense_result[1], lexical_result[1]


def for_pin(failure: TurnFailure, generation: PinnedGeneration) -> TurnFailure:
    """Report an absent named generation as unreadable under the same word."""

    if generation.named and failure.state == State.NO_LIVE_GENERATION:
        return TurnFailure(State.GENERATION_NOT_READABLE, failure.word)
    return failure
