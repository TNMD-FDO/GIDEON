"""Read resident vector points and record the room available for uploads."""

import logging
from contextlib import suppress
from typing import Final, Protocol

import psycopg

import gideon.host.index.matterslayout as matterslayout
from gideon.worker import binding, dense, documents, settings

ROOM_TASK: Final = "gideon.worker.tasks.read_room"
# exempt: a one-minute reading keeps the upload line current.
ROOM_CRON: Final = "* * * * *"
ROOM_LOCK: Final = "read_room"
# exempt: the reading runs ahead of uploads so they cannot starve it.
ROOM_PRIORITY: Final = 2
# exempt: five missed one-minute readings are enough to invalidate the count.
ROOM_VALID_SECONDS: Final = 5 * 60
UPLOAD_MARGIN_PERCENT: Final = 10  # E82 starting value: room held below the serving ceiling.
ROOM_REASON: Final = "room"
ROOM_FAILURE_REASONS: Final = frozenset({"local", "store", "database"})

READ_SQL: Final = "SELECT public.room_read(%s, %s, %s, %s, %s)"
COUNTER_SQL: Final = "SELECT reserved_chunks FROM public.search_room WHERE id = 1"

logger = logging.getLogger(__name__)


class RoomFailure(Exception):
    """A content-free refusal to take a search room reading."""

    def __init__(self, reason: str) -> None:
        if reason not in ROOM_FAILURE_REASONS:
            raise ValueError("unknown room failure reason")
        self.reason = reason
        super().__init__(reason)


class RoomRecord(Protocol):
    """Read the live matters generation and commit a reading."""

    def live_generation(self) -> str | None: ...
    def write_reading(self, ceiling: int, margin: int, matters: int, other: int, validity: int) -> int: ...
    def close(self) -> None: ...


class VectorStore(Protocol):
    """Read the resident collections and their exact point counts."""

    def collection_names(self) -> tuple[str, ...]: ...
    def point_count(self, name: str) -> int | None: ...
    def close(self) -> None: ...


class PsycopgRoomRecord(documents.PsycopgDocumentRecord):
    """Keep the reading and its counter read in one committed transaction."""

    def live_generation(self) -> str | None:
        rows = self._run(((binding.LIVE_SQL, (matterslayout.COLLECTION_NAME,)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 2 or not all(isinstance(value, str) for value in rows[0]):
            raise RoomFailure("database")
        return rows[0][0]

    def write_reading(self, ceiling: int, margin: int, matters: int, other: int, validity: int) -> int:
        connection = self._get_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute(READ_SQL, (ceiling, margin, matters, other, validity))
                cursor.execute(COUNTER_SQL, ())
                rows = cursor.fetchall()
                if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not int or rows[0][0] < 0:
                    raise RoomFailure("database")
                reserved = rows[0][0]
            connection.commit()
            return reserved
        except (psycopg.Error, RoomFailure):
            with suppress(psycopg.Error):
                connection.rollback()
            raise RoomFailure("database") from None


def take_reading(configuration: settings.Settings, record: RoomRecord, store: VectorStore) -> None:
    """Publish a complete reading and log its counts."""

    ceiling = configuration.serving_ceiling_chunks
    if ceiling is None:
        raise RoomFailure("local")
    margin = ceiling * UPLOAD_MARGIN_PERCENT // 100
    matters = other = 0
    try:
        live = record.live_generation()
        for name in store.collection_names():
            count = store.point_count(name)
            if count is None:
                continue
            if name == live:
                matters = count
            else:
                other += count
        reserved = record.write_reading(ceiling, margin, matters, other, ROOM_VALID_SECONDS)
    except documents.DocumentFailure as exc:
        raise RoomFailure("local" if exc.reason == "local" else "database") from None
    except dense.DenseFailure as exc:
        raise RoomFailure("local" if exc.reason == "local" else "store") from None
    logger.info(
        "search room ceiling_chunks=%d margin_chunks=%d matters_points=%d other_points=%d "
        "reserved_chunks=%d room_left=%d",
        ceiling, margin, matters, other, reserved, ceiling - margin - other - max(reserved, matters),
    )
