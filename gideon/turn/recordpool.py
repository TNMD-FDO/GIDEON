"""Bounded, lazy Postgres connections for turn reads and audit writes."""

import asyncio
import time
from collections import deque
from typing import Final

from psycopg import AsyncConnection, Error, OperationalError
from psycopg.pq import TransactionStatus

# A copy of gideon/host/engine.py's CONCURRENT_SESSIONS_CEILING, outside this service's sources; a test holds them equal.
SESSIONS_CEILING: Final = 15
# exempt: a starting bound, twice the sessions ceiling, so a load past the ceiling still finds a place per read.
RECORD_POOL_MAX_SIZE: Final = SESSIONS_CEILING * 2
# exempt: housekeeping limit on idle sockets, checked only at checkout and return.
RECORD_POOL_IDLE_SECONDS: Final = 60


class _Connection(AsyncConnection[tuple[object, ...]]):
    owner: "_Pool | None" = None

    async def close(self) -> None:
        if self.owner is None:
            await super().close()
            return
        pool = self.owner
        self.owner = None
        if (pool.closed or self.closed or self.lock.locked()
                or self.info.transaction_status != TransactionStatus.IDLE):
            try:
                await super().close()
            finally:
                pool.places.release()
            return
        # Kept before any await, so a caller cancelled while older sockets close loses no connection.
        pool.idle.append((time.monotonic(), self))
        pool.places.release()
        await pool.expire()


async def _alive(connection: _Connection) -> bool:
    """Keep driver cancellation behind the socket close on a checkout deadline."""
    probe = asyncio.create_task(connection.execute(""))
    try:
        await asyncio.shield(probe)
    except asyncio.CancelledError:
        await connection.close()
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
        raise
    except (Error, OSError):
        await connection.close()
        return False
    return True


class _Pool:
    def __init__(self) -> None:
        self.places = asyncio.Semaphore(RECORD_POOL_MAX_SIZE)
        self.idle: deque[tuple[float, _Connection]] = deque()
        self.closed = False

    async def expire(self) -> None:
        while self.idle and time.monotonic() - self.idle[0][0] >= RECORD_POOL_IDLE_SECONDS:
            _, connection = self.idle.popleft()
            await connection.close()

    async def checkout(self) -> _Connection | None:
        await self.expire()
        while self.idle:
            _, connection = self.idle.pop()
            if await _alive(connection):
                return connection
        return None

    async def close(self) -> None:
        self.closed = True
        while self.idle:
            _, connection = self.idle.pop()
            await connection.close()


class RecordPools:
    """One pool per database and role, shared over the API lifespan."""

    def __init__(self) -> None:
        self._pools: dict[tuple[str, int, str, str], _Pool] = {}
        self._closed = False

    async def connect(
        self, *, host: str, port: int, dbname: str, user: str, password: str, autocommit: bool,
    ) -> AsyncConnection[tuple[object, ...]]:
        key = (host, port, dbname, user)
        if key not in self._pools:
            self._pools[key] = _Pool()
        pool = self._pools[key]
        await pool.places.acquire()
        try:
            if self._closed:
                raise OperationalError("Record pools are closed.")
            connection = await pool.checkout()
            if connection is None:
                connection = await _Connection.connect(
                    host=host, port=port, dbname=dbname, user=user, password=password, autocommit=autocommit,
                )
            connection.owner = pool
            return connection
        except BaseException:
            pool.places.release()
            raise

    async def close(self) -> None:
        self._closed = True
        for pool in self._pools.values():
            await pool.close()
