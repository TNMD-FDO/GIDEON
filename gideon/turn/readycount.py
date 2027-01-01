"""Read matter document counts, failures and whole bindings in one record snapshot."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Collection, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, NoReturn

import anyio

from gideon.api.settings import RecordCoordinates
from gideon.turn import citation, notice
from gideon.turn.generation import RECORD_TIMEOUT_SECONDS, Connect
from gideon.turn.states import State, TurnFailure

if TYPE_CHECKING:
    from psycopg import AsyncConnection

_COUNTS_SQL: Final = "SELECT kb_id, ready, processing, failed FROM public.matter_document_counts(%s)"
_FAILED_SQL: Final = (
    "SELECT kb_id, doc_id, name, container, reasons FROM public.matter_failed_documents(%s, %s)"
)
_WHOLE_SQL: Final = "SELECT kb_id, doc_id FROM public.matter_whole_documents(%s, %s)"
_DOC_ID: Final = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class Counts:
    ready: int
    processing: int
    failed: int

    @property
    def total(self) -> int:
        return self.ready + self.processing + self.failed

    def provenance(self) -> dict[str, int]:
        return {"ready": self.ready, "processing": self.processing, "failed": self.failed, "total": self.total}


@dataclass(frozen=True, slots=True)
class FailedEntry:
    name: str = field(repr=False)
    container: bool
    reasons: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class Group:
    counts: Counts
    failed: tuple[FailedEntry, ...]
    failed_more: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class Facts:
    by_kb: Mapping[str, Group] = field(repr=False)
    all: Group

    def provenance(self) -> dict[str, dict[str, int]]:
        return {kb: group.counts.provenance() for kb, group in self.by_kb.items()}


def _invalid() -> NoReturn:
    raise TurnFailure(State.RECORD_REPLY_INVALID, "ready_count")


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        _invalid()
    return value


def _reasons(value: object) -> dict[str, int]:
    if not isinstance(value, dict) or not value:
        _invalid()
    reasons: dict[str, int] = {}
    for reason, count in value.items():
        if not isinstance(reason, str) or reason not in notice.MATTER_FAILURE_PHRASES or not _integer(count):
            _invalid()
        reasons[reason] = count
    return reasons


def _facts(
    kb_ids: list[str], limit: int, figures: list[tuple[object, ...]], failures: list[tuple[object, ...]],
) -> Facts:
    missing: set[str | None] = {None, *kb_ids}
    counts: dict[str | None, Counts] = {}
    for row in figures:
        if not isinstance(row, tuple) or len(row) != 4:
            _invalid()
        kb, ready, processing, failed = row
        if (kb is not None and not isinstance(kb, str)) or kb not in missing:
            _invalid()
        missing.remove(kb)
        counts[kb] = Counts(_integer(ready), _integer(processing), _integer(failed))
    if missing:
        _invalid()

    entries: dict[str | None, dict[str, FailedEntry]] = {key: {} for key in counts}
    more: dict[str | None, dict[str, int]] = {}
    for row in failures:
        if not isinstance(row, tuple) or len(row) != 5:
            _invalid()
        kb, doc_id, name, container, raw = row
        if (kb is not None and not isinstance(kb, str)) or kb not in counts or kb in more:
            _invalid()
        reasons = _reasons(raw)
        listed = entries[kb]
        if doc_id is None:
            if name is not None or container is not None or len(listed) != limit:
                _invalid()
            more[kb] = reasons
            continue
        if not (
            isinstance(doc_id, str) and _DOC_ID.fullmatch(doc_id) and doc_id not in listed
            and len(listed) < limit and isinstance(container, bool)
            and (container or sum(reasons.values()) == 1)
            and (name is None or (isinstance(name, str) and name.strip()))
        ):
            _invalid()
        display = notice.MATTER_DOCUMENT if name is None else citation.matter_name(name)
        listed[doc_id] = FailedEntry(display, container, reasons)

    groups: dict[str | None, Group] = {}
    for key, figures_for_group in counts.items():
        failures_for_group = tuple(entries[key].values())
        omitted = more.get(key, {})
        shown = sum(sum(entry.reasons.values()) for entry in failures_for_group)
        if shown + sum(omitted.values()) != figures_for_group.failed:
            _invalid()
        groups[key] = Group(figures_for_group, failures_for_group, omitted)
    return Facts({kb: groups[kb] for kb in kb_ids}, groups[None])


@dataclass(slots=True)
class _Record:
    timeout: float
    connection: AsyncConnection[tuple[object, ...]] | None = field(default=None, repr=False)

    async def close(self) -> None:
        from psycopg import Error

        with anyio.CancelScope(shield=True):
            if self.connection is not None:
                connection, self.connection = self.connection, None
                try:
                    await connection.close()
                except (Error, OSError):
                    raise TurnFailure(State.RECORD_UNAVAILABLE, "ready_count") from None

    async def bounded[T](self, operation: Coroutine[Any, Any, T]) -> T:
        from psycopg import DataError, Error

        task = asyncio.create_task(operation)
        try:
            done, _ = await asyncio.wait((task,), timeout=self.timeout)
            if not done:
                raise TurnFailure(State.RETRIEVAL_TIMEOUT, "ready_count")
            return task.result()
        except DataError:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "ready_count") from None
        except (Error, OSError, ValueError):
            raise TurnFailure(State.RECORD_UNAVAILABLE, "ready_count") from None
        finally:
            if not task.done():
                task.cancel()
                # A driver awaiting cancellation can need the socket closed before it returns.
                with anyio.CancelScope(shield=True):
                    try:
                        await self.close()
                    finally:
                        await asyncio.gather(task, return_exceptions=True)

    async def rows(self, sql: str, params: tuple[object, ...]) -> list[tuple[object, ...]]:
        if self.connection is None:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "ready_count")
        async with self.connection.cursor() as cursor:
            await cursor.execute(sql, params)
            rows = await cursor.fetchall()
            if not isinstance(rows, (list, tuple)):
                _invalid()
            return list(rows)


@dataclass(frozen=True, slots=True)
class Opened:
    """Only pairs within the snapshot's grants may be checked."""

    facts: Facts
    _record: _Record = field(repr=False)

    async def whole(self, pairs: Collection[tuple[str, str]]) -> frozenset[tuple[str, str]]:
        asked = set(pairs)
        if not asked:
            return frozenset()
        if any(kb not in self.facts.by_kb for kb, _ in asked):
            _invalid()

        async def check() -> frozenset[tuple[str, str]]:
            kb_ids, doc_ids = zip(*sorted(asked), strict=True)
            rows = await self._record.rows(_WHOLE_SQL, (list(kb_ids), list(doc_ids)))
            found: set[tuple[str, str]] = set()
            for row in rows:
                if not isinstance(row, tuple) or len(row) != 2:
                    _invalid()
                kb, doc = row
                if not isinstance(kb, str) or not isinstance(doc, str) or row not in asked or row in found:
                    _invalid()
                found.add((kb, doc))
            return frozenset(found)

        return await self._record.bounded(check())


@asynccontextmanager
async def opened(
    record: RecordCoordinates | None, kb_ids: Collection[str], limit: int, *,
    connect: Connect | None = None, timeout: float = RECORD_TIMEOUT_SECONDS,
) -> AsyncIterator[Opened]:
    """Hold one read-only snapshot across the search and its binding checks."""
    from psycopg import AsyncConnection

    if limit < 1:
        raise ValueError("the failed entries' limit is at least one")
    ids = sorted({kb for kb in kb_ids if not kb.startswith("session:")})
    reader = _Record(timeout)

    async def start() -> Facts:
        if record is None:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "ready_count")
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "ready_count")
        driver = AsyncConnection.connect if connect is None else connect
        reader.connection = await driver(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with reader.connection.cursor() as cursor:
            await cursor.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        figures = await reader.rows(_COUNTS_SQL, (ids,))
        failures = await reader.rows(_FAILED_SQL, (ids, limit))
        return _facts(ids, limit, figures, failures)

    try:
        yield Opened(await reader.bounded(start()), reader)
    finally:
        await reader.close()
