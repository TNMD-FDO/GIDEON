"""Bind confirmed chat files and count which files can supply evidence on this turn."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final, Literal, cast, get_args

import anyio

from gideon.api.settings import RecordCoordinates
from gideon.turn.frontend import FileStatus
from gideon.turn.generation import RECORD_TIMEOUT_SECONDS, Connect
from gideon.turn.states import State, TurnFailure

BindState = Literal["unrecorded", "processing", "failed", "pending", "indexed", "room", "unread"]
_STATES: Final = frozenset(get_args(BindState))
_DOC_ID: Final = re.compile(r"[0-9a-f]{64}")
_BIND_SQL: Final = "SELECT doc_id, state FROM public.session_bind(%s, %s, %s)"
_STATES_SQL: Final = "SELECT doc_id, state FROM public.session_binding_states(%s, %s)"
# E93's starting value: how long a turn waits for a new binding to read indexed.
ATTACHMENT_WAIT_SECONDS: Final = 10.0
# exempt: mechanics
ATTACHMENT_POLL_INTERVAL_SECONDS: Final = 0.5


@dataclass(frozen=True, slots=True)
class Counts:
    """Count files separately because two uploads can share one document."""

    named: int = 0
    searched: int = 0
    preparing: int = 0
    unconfirmed: int = 0
    failed: int = 0
    unmapped: int = 0
    no_room: int = 0


@dataclass(frozen=True, slots=True)
class BindResult:
    """Only indexed documents may enter the chat's search filter."""

    doc_ids: tuple[str, ...] = field(repr=False)
    counts: Counts


def provenance_entry(counts: Counts) -> dict[str, int]:
    """Publish file counts alone because the record may contain private identifiers."""
    return {
        "named": counts.named, "searched": counts.searched, "preparing": counts.preparing,
        "unconfirmed": counts.unconfirmed, "failed": counts.failed, "unmapped": counts.unmapped, "no_room": counts.no_room,
    }


def _parse_binding(reply: object) -> tuple[str | None, BindState]:
    if not isinstance(reply, (list, tuple)) or len(reply) != 1:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
    row = reply[0]
    if not isinstance(row, tuple) or len(row) != 2:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
    doc_id, state = row
    if not isinstance(state, str) or state not in _STATES:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
    if state == "unrecorded":
        if doc_id is not None:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
        return None, "unrecorded"
    if not isinstance(doc_id, str) or _DOC_ID.fullmatch(doc_id) is None:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
    return doc_id, cast(BindState, state)


def _poll_states(reply: object, pending: Counter[str]) -> dict[str, str]:
    """A missing row grants nothing and can reappear before the wait expires."""
    if not isinstance(reply, (list, tuple)):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
    states: dict[str, str] = {}
    for row in reply:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
        doc_id, state = row
        if (
            not isinstance(doc_id, str) or doc_id not in pending or doc_id in states
            or not isinstance(state, str) or state not in ("pending", "indexed", "removing")
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments")
        states[doc_id] = state
    return states


async def bind(
    record: RecordCoordinates | None, chat_id: str, confirmed: tuple[tuple[str, FileStatus], ...],
    unconfirmed: int, user_id: str, *, connect: Connect | None = None, timeout: float = RECORD_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> BindResult:
    """Commit each binding separately and share one indexing wait across all pending files."""
    if not confirmed:
        return BindResult((), Counts(named=unconfirmed, unconfirmed=unconfirmed))
    if record is None:
        raise TurnFailure(State.RECORD_UNAVAILABLE, "attachments")

    from psycopg import AsyncConnection, DataError, Error

    connection: AsyncConnection[tuple[object, ...]] | None = None
    files = dict(confirmed)

    async def bind_files() -> BindResult:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "attachments")
        # Each statement commits before the next document lock to preserve lock order.
        driver = AsyncConnection.connect if connect is None else connect
        connection = await driver(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        documents: set[str] = set()
        pending: Counter[str] = Counter()
        states: Counter[BindState] = Counter()
        async with connection.cursor() as cursor:
            async def read_rows() -> object:
                try:
                    return await cursor.fetchall()
                except DataError:
                    raise TurnFailure(State.RECORD_REPLY_INVALID, "attachments") from None

            for file_id in sorted(files):
                await cursor.execute(_BIND_SQL, (chat_id, file_id, user_id))
                doc_id, state = _parse_binding(await read_rows())
                if state == "unrecorded":
                    # Only a pending upload can still reach the hook and acquire a record.
                    if files[file_id] == "pending":
                        state = "processing"
                    elif files[file_id] == "failed":
                        state = "failed"
                elif state == "indexed" and doc_id is not None:
                    documents.add(doc_id)
                elif state == "pending" and doc_id is not None:
                    pending[doc_id] += 1
                states[state] += 1

            # Poll each document once per interval but credit every file that named it. The poll after
            # the last pause still runs, so a binding indexed just before the bound is searched.
            remaining = ATTACHMENT_WAIT_SECONDS
            until = clock() + remaining
            while pending and remaining > 0:
                await sleep(min(ATTACHMENT_POLL_INTERVAL_SECONDS, remaining))
                await cursor.execute(_STATES_SQL, (chat_id, sorted(pending)))
                for doc_id, status in _poll_states(await read_rows(), pending).items():
                    if status == "indexed":
                        documents.add(doc_id)
                        count = pending.pop(doc_id)
                        states["pending"] -= count
                        states["indexed"] += count
                    elif status == "removing":
                        # The binding no longer grants access, so leave its files preparing.
                        del pending[doc_id]
                remaining = until - clock()
        return BindResult(tuple(sorted(documents)), Counts(
            named=len(files) + unconfirmed, searched=states["indexed"],
            preparing=states["processing"] + states["pending"] + states["unread"],
            unconfirmed=unconfirmed, failed=states["failed"], unmapped=states["unrecorded"], no_room=states["room"],
        ))

    task = asyncio.create_task(bind_files())
    try:
        try:
            done, _ = await asyncio.wait((task,), timeout=timeout + ATTACHMENT_WAIT_SECONDS)
        finally:
            if not task.done():
                task.cancel()
            # Close before joining the driver because cancellation can wait for the socket.
            with anyio.CancelScope(shield=True):
                try:
                    if connection is not None:
                        await connection.close()
                finally:
                    await asyncio.gather(task, return_exceptions=True)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "attachments")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "attachments") from None
