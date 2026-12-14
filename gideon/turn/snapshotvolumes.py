"""Read and cache the largest reporter volumes in the pinned case-law snapshots."""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from decimal import Decimal
from time import monotonic
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.risk import OPINION_SCOPE

# exempt: a starting bound for the background scan, subject to its measured runtime.
SNAPSHOT_VOLUME_READ_TIMEOUT_SECONDS: Final = 60.0
# exempt: a starting bound for a turn's wait, subject to the scan's measured runtime.
SNAPSHOT_VOLUME_WAIT_SECONDS: Final = 2.0

_LOG = logging.getLogger(__name__)

# Split at the first and last spaces so multiword reporter names stay whole.
_VOLUMES_SQL: Final = (
    "SELECT matched.parts[2], max(matched.parts[1]::numeric) "
    "FROM public.opinions AS o JOIN public.documents AS d ON d.doc_id = o.doc_id "
    "CROSS JOIN LATERAL unnest(o.reporter_cites) AS cite(spelling) "
    "CROSS JOIN LATERAL regexp_matches(cite.spelling, '^([0-9]+) (.+) [^ ]+$') AS matched(parts) "
    f"WHERE {OPINION_SCOPE} GROUP BY matched.parts[2]"
)


async def _read_snapshot_volumes(
    record: RecordCoordinates, snapshot_dates: tuple[str, ...], court_ids: tuple[str, ...],
    *, connect: Connect, timeout: float,
) -> Mapping[str, int]:
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> Mapping[str, int]:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise ValueError("Empty corpus record password.")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_VOLUMES_SQL, (list(snapshot_dates), list(court_ids)))
            rows = await cursor.fetchall()

        volumes: dict[str, int] = {}
        for reporter, volume in rows:
            if not (
                isinstance(reporter, str) and reporter and reporter not in volumes
                and isinstance(volume, Decimal) and volume.is_finite() and volume == volume.to_integral_value()
            ):
                raise ValueError("Invalid snapshot volume row.")
            volumes[reporter] = int(volume)
        return MappingProxyType(volumes)

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TimeoutError("Snapshot volume read timed out.")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        # Close the active socket before awaiting driver cancellation.
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)


class SnapshotVolumeCache:
    """Share one background volume read per pinned label set on the service loop."""

    def __init__(
        self, record: RecordCoordinates, *, connect: Connect = AsyncConnection.connect,
        read_timeout: float = SNAPSHOT_VOLUME_READ_TIMEOUT_SECONDS,
    ) -> None:
        self._record = record
        self._connect = connect
        self._read_timeout = read_timeout
        self._reads: dict[frozenset[str], asyncio.Task[Mapping[str, int] | None]] = {}

    def start(self, labels: Iterable[str], *, snapshot_dates: Iterable[str], court_ids: Iterable[str]) -> None:
        """Start the read if the pinned label set has no running or successful read."""

        key = frozenset(labels)
        if key not in self._reads:
            self._reads[key] = asyncio.create_task(self._read(key, tuple(sorted(snapshot_dates)), tuple(sorted(court_ids))))

    def running(self, labels: Iterable[str]) -> bool:
        """Say whether the pinned label set's read is still under way."""

        task = self._reads.get(frozenset(labels))
        return task is not None and not task.done()

    async def wait(
        self, labels: Iterable[str], *, timeout: float = SNAPSHOT_VOLUME_WAIT_SECONDS,
    ) -> Mapping[str, int] | None:
        """Return the volumes if ready within the caller's wait bound."""

        task = self._reads.get(frozenset(labels))
        if task is None:
            return None
        # Waiting on the task's completion leaves it running on timeout or cancellation.
        done, _ = await asyncio.wait((task,), timeout=timeout)
        return task.result() if done and not task.cancelled() else None

    async def _read(
        self, key: frozenset[str], snapshot_dates: tuple[str, ...], court_ids: tuple[str, ...],
    ) -> Mapping[str, int] | None:
        started = monotonic()
        try:
            volumes = await _read_snapshot_volumes(
                self._record, snapshot_dates, court_ids, connect=self._connect, timeout=self._read_timeout,
            )
        except Exception as exc:  # noqa: BLE001 - callers need a missing result and logs must omit record diagnostics.
            self._reads.pop(key, None)
            _LOG.warning("snapshot volumes read failed error=%s", type(exc).__name__)
            return None
        _LOG.info("snapshot volumes read reporters=%d seconds=%.3f", len(volumes), monotonic() - started)
        return volumes
