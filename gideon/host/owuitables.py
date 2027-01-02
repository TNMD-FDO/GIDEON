"""The frontend reconcile's table and claim reads and validated snapshot.

The column list is the pinned frontend's catalog for the four tables, and both
the reader role's grants and the statements are built from it, so no statement
names a column the role was not granted. A definer returns claim pairs. This
module keeps only validated ids and creation times, and opens no connection.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, TypeGuard

from gideon.host import owuifeedbackshapes


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    data_type: str
    read: bool = True


# Every column is granted. Only the columns marked for reading are projected.
TABLE_COLUMNS: Final[Mapping[str, tuple[Column, ...]]] = MappingProxyType({
    "public.knowledge": (
        Column("id", "text"),
        Column("user_id", "text"),
        Column("created_at", "bigint"),
        Column("updated_at", "bigint", read=False),
    ),
    "public.knowledge_file": (
        Column("id", "text", read=False),
        Column("knowledge_id", "text"),
        Column("file_id", "text"),
        Column("user_id", "text"),
        Column("created_at", "bigint"),
        Column("updated_at", "bigint", read=False),
    ),
    "public.file": (
        Column("id", "character varying"),
        Column("user_id", "character varying"),
        Column("created_at", "bigint", read=False),
        Column("updated_at", "bigint", read=False),
    ),
    "public.chat": (
        Column("id", "character varying"),
        Column("user_id", "character varying"),
        Column("created_at", "bigint", read=False),
        Column("updated_at", "bigint", read=False),
    ),
})
SOFT_DELETE_MARKERS: Final = frozenset({"deleted_at", "archived_at", "status"})
_WHOLE_NUMBER: Final = re.compile(r"[+-]?[0-9]+")


def _statement(table: str, columns: tuple[Column, ...]) -> str:
    projection = ", ".join(
        column.name if column.data_type == "bigint" else f"{column.name}::text"
        for column in columns if column.read
    )
    return f"SELECT {projection} FROM {table};"


STATEMENTS: Final[Mapping[str, str]] = MappingProxyType({
    table: _statement(table, columns) for table, columns in TABLE_COLUMNS.items()
})
CLAIMS_SCHEMA: Final = "gideon_claims"
CLAIMS_FUNCTION: Final = f"{CLAIMS_SCHEMA}.upload_claims"
CLAIMS_SIGNATURE: Final = f"{CLAIMS_FUNCTION}()"
CLAIMS_STATEMENT: Final = f"SELECT knowledge_id::text, file_id::text FROM {CLAIMS_SIGNATURE};"


@dataclass(frozen=True, slots=True, repr=False)
class Snapshot:
    knowledge_bases: frozenset[tuple[str, str, int]]
    memberships: frozenset[tuple[str, str, str, int]]
    files: frozenset[tuple[str, str]]
    chats: frozenset[tuple[str, str]]
    dropped_rows: Mapping[str, int]
    dangling_memberships: int
    claims: frozenset[tuple[str, str]]
    dropped_claims: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "dropped_rows", MappingProxyType(dict(self.dropped_rows)))

    def __repr__(self) -> str:
        return (
            f"Snapshot(knowledge_bases={len(self.knowledge_bases)}, "
            f"memberships={len(self.memberships)}, files={len(self.files)}, "
            f"chats={len(self.chats)}, dropped_rows={dict(self.dropped_rows)}, "
            f"dangling_memberships={self.dangling_memberships}, "
            f"claims={len(self.claims)}, dropped_claims={self.dropped_claims})"
        )


def _is_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(value) is not None


def _read_time(value: object) -> int | None:
    # A database driver supplies an int and psql supplies its decimal text.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _WHOLE_NUMBER.fullmatch(value):
        return int(value)
    return None


def _id_pair(row: Sequence[object]) -> tuple[str, str] | None:
    first, second = row
    if _is_id(first) and _is_id(second):
        return first, second
    return None


def _knowledge(row: Sequence[object]) -> tuple[str, str, int] | None:
    owned = _id_pair(row[:2])
    created_at = _read_time(row[2])
    if owned is not None and created_at is not None:
        return *owned, created_at
    return None


def _membership(row: Sequence[object]) -> tuple[str, str, str, int] | None:
    knowledge_id, file_id, adder, raw_time = row
    created_at = _read_time(raw_time)
    if _is_id(knowledge_id) and _is_id(file_id) and _is_id(adder) and created_at is not None:
        return knowledge_id, file_id, adder, created_at
    return None


def _collect[Row](
    field_count: int, rows: Iterable[object], decode: Callable[[Sequence[object]], Row | None],
) -> tuple[frozenset[Row], int]:
    kept: set[Row] = set()
    dropped = 0
    for row in rows:
        if (
            isinstance(row, Sequence)
            and not isinstance(row, (str, bytes, bytearray))
            and len(row) == field_count
        ):
            decoded = decode(row)
            if decoded is not None:
                kept.add(decoded)
                continue
        dropped += 1
    return frozenset(kept), dropped


def _table_rows[Row](
    table: str, rows: Iterable[object], decode: Callable[[Sequence[object]], Row | None],
) -> tuple[frozenset[Row], int]:
    return _collect(sum(column.read for column in TABLE_COLUMNS[table]), rows, decode)


def build_snapshot(
    knowledge_rows: Iterable[object], membership_rows: Iterable[object],
    file_rows: Iterable[object], chat_rows: Iterable[object],
    claim_rows: Iterable[object] = (),
) -> Snapshot:
    """Validate the four tables in table-list order and any claims against them."""
    knowledge, dropped_knowledge = _table_rows("public.knowledge", knowledge_rows, _knowledge)
    memberships, dropped_memberships = _table_rows("public.knowledge_file", membership_rows, _membership)
    files, dropped_files = _table_rows("public.file", file_rows, _id_pair)
    chats, dropped_chats = _table_rows("public.chat", chat_rows, _id_pair)

    knowledge_ids = {row[0] for row in knowledge}
    file_ids = {row[0] for row in files}

    def claim(row: Sequence[object]) -> tuple[str, str] | None:
        pair = _id_pair(row)
        if pair is not None and pair[0] in knowledge_ids and pair[1] in file_ids:
            return pair
        return None

    claims, dropped_claims = _collect(2, claim_rows, claim)
    dangling = sum(
        knowledge_id not in knowledge_ids or file_id not in file_ids
        for knowledge_id, file_id, _, _ in memberships
    )
    return Snapshot(
        knowledge_bases=knowledge,
        memberships=memberships,
        files=files,
        chats=chats,
        dropped_rows={
            "public.knowledge": dropped_knowledge,
            "public.knowledge_file": dropped_memberships,
            "public.file": dropped_files,
            "public.chat": dropped_chats,
        },
        dangling_memberships=dangling,
        claims=claims,
        dropped_claims=dropped_claims,
    )
