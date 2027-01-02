"""Find the opinion clusters holding each asserted reporter coordinate in the pinned corpus."""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.generation import Connect
from gideon.turn.risk import OPINION_SCOPE, TreatmentBinding
from gideon.turn.states import State, TurnFailure

# exempt: a starting bound, corrected by the asserted timing.
HELD_CASES_TIMEOUT_SECONDS: Final = 2.0

# The dump's numbered types put combined and lead writings before separate ones.
_HELD_CASES_SQL: Final = (
    "SELECT DISTINCT ON (asked.coordinate, o.cluster_id) asked.coordinate, o.cluster_id, o.doc_id "
    "FROM unnest(%s::text[]) AS asked(coordinate) "
    "JOIN public.opinions AS o ON o.reporter_cites && ARRAY[asked.coordinate] "
    "JOIN public.documents AS d ON d.doc_id = o.doc_id "
    f"WHERE {OPINION_SCOPE} "
    "ORDER BY asked.coordinate, o.cluster_id, o.opinion_type, o.doc_id"
)


@dataclass(frozen=True, slots=True)
class HeldCases:
    """Cluster and document pairs by coordinate, including the coordinates with no match."""

    matches: Mapping[str, tuple[tuple[int, str], ...]] = field(repr=False)


def _matches(rows: Sequence[tuple[object, ...]], coordinates: Sequence[str]) -> HeldCases:
    clusters: dict[str, dict[int, str]] = {coordinate: {} for coordinate in coordinates}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "asserted")
        coordinate, cluster, doc_id = row
        if not (
            isinstance(coordinate, str) and coordinate in clusters
            and type(cluster) is int and cluster not in clusters[coordinate]
            and isinstance(doc_id, str) and doc_id
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "asserted")
        clusters[coordinate][cluster] = doc_id
    return HeldCases(MappingProxyType({coordinate: tuple(cases.items()) for coordinate, cases in clusters.items()}))


async def read_held_cases(
    record: RecordCoordinates, binding: TreatmentBinding, coordinates: Iterable[str], *,
    connect: Connect = AsyncConnection.connect, timeout: float = HELD_CASES_TIMEOUT_SECONDS,
) -> HeldCases:
    """Read one document per matching cluster under a single deadline."""

    asked = list(dict.fromkeys(coordinates))
    if not asked:
        return HeldCases(MappingProxyType({}))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> HeldCases:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "asserted")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_HELD_CASES_SQL, (asked, sorted(binding.snapshot_dates), sorted(binding.court_ids)))
            try:
                rows = await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "asserted") from None
        return _matches(rows, asked)

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "asserted")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "asserted") from None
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
