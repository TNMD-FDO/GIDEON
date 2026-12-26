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

READ_SQL: Final = "SELECT * FROM public.room_read(%s, %s, %s, %s::text[], %s::bigint[], %s, %s)"
COUNTER_SQL: Final = "SELECT release_count FROM public.search_room WHERE id = 1"

logger = logging.getLogger(__name__)


class RoomFailure(Exception):
    """A content-free refusal to take a search room reading."""

    def __init__(self, reason: str) -> None:
        if reason not in ROOM_FAILURE_REASONS:
            raise ValueError("unknown room failure reason")
        self.reason = reason
        super().__init__(reason)


class RoomRecord(Protocol):
    """Read the release counter and live matters generation and commit a reading."""

    def release_count(self) -> int: ...
    def live_generation(self) -> str | None: ...
    def write_reading(
        self, ceiling: int, margin: int, matters: int, names: list[str], counts: list[int],
        validity: int, release_count: int,
    ) -> tuple[int, int, int, int, int] | None: ...
    def close(self) -> None: ...


class VectorStore(Protocol):
    """Read the resident collections and their exact point counts."""

    def collection_names(self) -> tuple[str, ...]: ...
    def point_count(self, name: str) -> int | None: ...
    def close(self) -> None: ...


class PsycopgRoomRecord(documents.PsycopgDocumentRecord):
    """Commit a reading only when its sample still covers every release."""

    def release_count(self) -> int:
        rows = self._run(((COUNTER_SQL, ()),), read=True)
        if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not int or rows[0][0] < 0:
            raise RoomFailure("database")
        return rows[0][0]

    def live_generation(self) -> str | None:
        rows = self._run(((binding.LIVE_SQL, (matterslayout.COLLECTION_NAME,)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 2 or not all(isinstance(value, str) for value in rows[0]):
            raise RoomFailure("database")
        return rows[0][0]

    def write_reading(
        self, ceiling: int, margin: int, matters: int, names: list[str], counts: list[int],
        validity: int, release_count: int,
    ) -> tuple[int, int, int, int, int] | None:
        connection = self._get_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute(READ_SQL, (ceiling, margin, matters, names, counts, validity, release_count))
                rows = cursor.fetchall()
                if rows:
                    if len(rows) != 1 or len(rows[0]) != 5 or any(type(value) is not int for value in rows[0]):
                        raise RoomFailure("database")
                    if min(rows[0][:4]) < 0:
                        raise RoomFailure("database")
            connection.commit()
            return rows[0] if rows else None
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
    try:
        for _ in range(2):
            release_count = record.release_count()
            live = record.live_generation()
            matters = 0
            names: list[str] = []
            counts: list[int] = []
            for name in store.collection_names():
                count = store.point_count(name)
                if count is None:
                    continue
                if name == live:
                    matters = count
                else:
                    names.append(name)
                    counts.append(count)
            figures = record.write_reading(ceiling, margin, matters, names, counts, ROOM_VALID_SECONDS, release_count)
            if figures is not None:
                break
        else:
            raise RoomFailure("database")
    except documents.DocumentFailure as exc:
        raise RoomFailure("local" if exc.reason == "local" else "database") from None
    except dense.DenseFailure as exc:
        raise RoomFailure("local" if exc.reason == "local" else "store") from None
    logger.info(
        "search room ceiling_chunks=%d margin_chunks=%d matters_points=%d other_points=%d "
        "held_chunks=%d reserved_chunks=%d room_left=%d",
        ceiling, margin, *figures,
    )
