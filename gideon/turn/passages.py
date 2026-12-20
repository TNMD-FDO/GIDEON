"""Read passages and chunk metadata from the pinned lexical index."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Final

import httpx

from gideon.turn.fusion import PoolEntry
from gideon.turn.prompt import SECTION_LABELS
from gideon.turn.states import StageWord, State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

# exempt: a starting bound, corrected by the M1 reading.
PASSAGES_TIMEOUT_SECONDS: Final = 2.0


@dataclass(frozen=True, slots=True)
class Passage:
    """One ranked chunk and its text from the lexical serving copy."""

    chunk_id: str
    pool_rank: int
    section_type: str
    text: str = field(repr=False)
    doc_id: str
    section_id: str
    token_count: int


def _parse_reply(reply: object, entries: Sequence[PoolEntry], word: StageWord) -> tuple[Passage, ...]:
    docs = reply.get("docs") if isinstance(reply, dict) else None
    if not isinstance(docs, list) or len(docs) != len(entries):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)

    ranks = {entry.chunk_id: entry.pool_rank for entry in entries}
    passages: dict[str, Passage] = {}
    for doc in docs:
        if not isinstance(doc, dict) or "error" in doc or doc.get("found") is not True:
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        chunk_id, source = doc.get("_id"), doc.get("_source")
        if (
            not isinstance(chunk_id, str) or chunk_id not in ranks or chunk_id in passages
            or not isinstance(source, dict)
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        text, section_type = source.get("text"), source.get("section_type")
        doc_id, section_id, token_count = source.get("doc_id"), source.get("section_id"), source.get("token_count")
        if (
            not isinstance(text, str) or not text
            or not isinstance(section_type, str) or section_type not in SECTION_LABELS
            or not isinstance(doc_id, str) or not doc_id
            or not isinstance(section_id, str) or not section_id
            or type(token_count) is not int or token_count <= 0
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        passages[chunk_id] = Passage(
            chunk_id, ranks[chunk_id], section_type, text, doc_id=doc_id, section_id=section_id, token_count=token_count,
        )

    return tuple(passages[entry.chunk_id] for entry in entries)


async def fetch(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, entries: Sequence[PoolEntry],
    *, word: StageWord = "passages", timeout: float = PASSAGES_TIMEOUT_SECONDS,
) -> tuple[Passage, ...]:
    """Fetch the selected entries in one multi-get and return passages in the supplied order."""

    if not entries:
        return ()

    body = {"docs": [
        {"_id": entry.chunk_id, "_source": ["text", "section_type", "doc_id", "section_id", "token_count"]}
        for entry in entries
    ]}
    try:
        password = password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.STORE_UNAVAILABLE, word)
        async with asyncio.timeout(timeout):
            response = await client.post(f"/{index}/_mget", auth=(user, password), json=body)
    except (TimeoutError, httpx.TimeoutException):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, word) from None
    except (OSError, UnicodeError, httpx.RequestError):
        raise TurnFailure(State.STORE_UNAVAILABLE, word) from None

    if response.status_code != HTTPStatus.OK:
        raise TurnFailure(State.STORE_UNAVAILABLE, word)
    try:
        reply = response.json()
    except (ValueError, RecursionError):
        raise TurnFailure(State.STORE_REPLY_INVALID, word) from None
    return _parse_reply(reply, entries, word)


@dataclass(frozen=True, slots=True)
class PassageWithMetadata:
    """An unranked passage with its scope, authority, and duplicate metadata."""

    passage: Passage = field(repr=False)
    court: str = field(repr=False)
    precedential: str
    dupe_cluster: str = field(repr=False)
    boilerplate: bool


@dataclass(frozen=True, slots=True)
class PassageRead:
    """The passages found by id and the ids absent from the pinned index."""

    found: Mapping[str, PassageWithMetadata] = field(repr=False)
    missing_ids: frozenset[str] = field(repr=False)


def _parse_by_id(reply: object, ids: Sequence[str], word: StageWord) -> PassageRead:
    docs = reply.get("docs") if isinstance(reply, dict) else None
    if not isinstance(docs, list) or len(docs) != len(ids):
        raise TurnFailure(State.STORE_REPLY_INVALID, word)

    requested = set(ids)
    found: dict[str, PassageWithMetadata] = {}
    missing: set[str] = set()
    for doc in docs:
        if not isinstance(doc, dict) or "error" in doc:
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        chunk_id = doc.get("_id")
        if not isinstance(chunk_id, str) or chunk_id not in requested or chunk_id in found or chunk_id in missing:
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        if doc.get("found") is False:
            missing.add(chunk_id)
            continue
        source = doc.get("_source")
        if doc.get("found") is not True or not isinstance(source, dict):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        text, section_type = source.get("text"), source.get("section_type")
        doc_id, section_id, token_count = source.get("doc_id"), source.get("section_id"), source.get("token_count")
        court, precedential = source.get("court"), source.get("precedential")
        cluster, boilerplate = source.get("dupe_cluster"), source.get("boilerplate")
        if not (
            isinstance(text, str) and text
            and isinstance(section_type, str) and section_type in SECTION_LABELS
            and isinstance(doc_id, str) and doc_id
            and isinstance(section_id, str) and section_id
            and type(token_count) is int and token_count > 0
            and isinstance(court, str) and court
            and isinstance(precedential, str) and precedential in PRECEDENTIAL_VALUES
            and isinstance(cluster, str) and cluster
            and isinstance(boilerplate, bool)
        ):
            raise TurnFailure(State.STORE_REPLY_INVALID, word)
        found[chunk_id] = PassageWithMetadata(
            Passage(chunk_id, 0, section_type, text, doc_id, section_id, token_count),
            court, precedential, cluster, boilerplate,
        )
    return PassageRead(found, frozenset(missing))


async def fetch_by_id(
    client: httpx.AsyncClient, user: str, password_file: Path, index: str, chunk_ids: Sequence[str],
    *, word: StageWord = "carry", timeout: float = PASSAGES_TIMEOUT_SECONDS,
) -> PassageRead:
    """Fetch distinct chunks with their metadata, allowing ids absent from the index."""

    ids = tuple(dict.fromkeys(chunk_ids))
    if not ids:
        return PassageRead({}, frozenset())
    body = {"docs": [
        {"_id": chunk_id, "_source": [
            "text", "section_type", "doc_id", "section_id", "token_count",
            "court", "precedential", "dupe_cluster", "boilerplate",
        ]}
        for chunk_id in ids
    ]}
    try:
        password = password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.STORE_UNAVAILABLE, word)
        async with asyncio.timeout(timeout):
            response = await client.post(f"/{index}/_mget", auth=(user, password), json=body)
    except (TimeoutError, httpx.TimeoutException):
        raise TurnFailure(State.RETRIEVAL_TIMEOUT, word) from None
    except (OSError, UnicodeError, httpx.RequestError):
        raise TurnFailure(State.STORE_UNAVAILABLE, word) from None

    if response.status_code != HTTPStatus.OK:
        raise TurnFailure(State.STORE_UNAVAILABLE, word)
    try:
        reply = response.json()
    except (ValueError, RecursionError):
        raise TurnFailure(State.STORE_REPLY_INVALID, word) from None
    return _parse_by_id(reply, ids, word)
