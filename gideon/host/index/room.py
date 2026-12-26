"""Read search room and matter holdings, admit a build, and release its hold."""

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, TypeGuard

from gideon.host import worker
from gideon.host.corpus.record import database_fix
from gideon.host.index.generations import valid_generation_name
from gideon.host.render.worker import TENANT_PATTERN
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

# exempt: a refusal's length, not a measured setting.
NAMED_MATTERS: Final = 5
# The store reader's own rule for a collection name, safe inside an array literal.
_COLLECTION: Final = re.compile(r"[A-Za-z0-9._-]+\Z")


@dataclass(frozen=True, slots=True)
class Hold:
    generation: str
    held_chunks: int
    read_points: int


@dataclass(frozen=True, slots=True)
class Room:
    reserved_chunks: int
    release_count: int
    holds: tuple[Hold, ...]


@dataclass(frozen=True, slots=True)
class Matter:
    kb_id: str
    chunks: int
    documents: int


@dataclass(frozen=True, slots=True)
class Holdings:
    named: tuple[Matter, ...]
    other_matters: int
    other_chunks: int
    unbound_documents: int
    unbound_chunks: int


_ROOM_SQL = """SELECT json_build_object(
    'reserved_chunks', r.reserved_chunks, 'release_count', r.release_count,
    'holds', coalesce((
        SELECT json_agg(json_build_object(
            'gen_id', h.gen_id, 'held_chunks', h.held_chunks, 'read_points', h.read_points
        ) ORDER BY h.gen_id)
        FROM public.build_holds AS h
    ), '[]'::json)
) FROM public.search_room AS r WHERE r.id = 1;
"""

_HOLDINGS_SQL = """WITH holdings AS (
    SELECT b.kb_id, sum(d.room_chunks) AS chunks, count(*) AS documents
    FROM public.documents AS d
    LEFT JOIN public.kb_documents AS b ON b.doc_id = d.doc_id
    WHERE d.room_chunks IS NOT NULL
    GROUP BY b.kb_id
), ranked AS (
    SELECT kb_id, chunks, documents,
           row_number() OVER (ORDER BY chunks DESC, kb_id COLLATE "C") AS position
    FROM holdings WHERE kb_id IS NOT NULL
)
SELECT json_build_object(
    'named', coalesce(json_agg(json_build_object(
        'kb_id', kb_id, 'chunks', chunks, 'documents', documents
    ) ORDER BY position) FILTER (WHERE position <= :'v_limit'::integer), '[]'::json),
    'other_matters', count(*) FILTER (WHERE position > :'v_limit'::integer),
    'other_chunks', coalesce(sum(chunks) FILTER (WHERE position > :'v_limit'::integer), 0),
    'unbound_documents', coalesce((SELECT documents FROM holdings WHERE kb_id IS NULL), 0),
    'unbound_chunks', coalesce((SELECT chunks FROM holdings WHERE kb_id IS NULL), 0)
) FROM ranked;
"""


def _run(host: Host, rendered_dir: PathLike, sql: str, command_path: str) -> str | Problem:
    fix = database_fix(rendered_dir, command_path)
    try:
        result = host.run(worker.psql_argv(rendered_dir), input=sql)
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"search room command could not run ({type(exc).__name__})", fix)
    if result.returncode == 127:
        return Problem("search room command is unavailable (exit 127)", fix)
    if result.returncode != 0:
        return Problem(f"search room command failed (exit {result.returncode})", fix)
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        return Problem("search room reply is invalid", fix)
    return lines[0]


def _count(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def _generation(value: object) -> TypeGuard[str]:
    return type(value) is str and valid_generation_name(value)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _object(line: str) -> dict[str, object]:
    try:
        value = json.loads(line, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def read_room(host: Host, rendered_dir: PathLike, command_path: str) -> Room | Problem:
    """Read the reservation, release counter, and holds in one snapshot."""

    reply = _run(host, rendered_dir, _ROOM_SQL, command_path)
    if isinstance(reply, Problem):
        return reply
    invalid = Problem("search room row is invalid", database_fix(rendered_dir, command_path))
    row = _object(reply)
    if row.keys() != {"reserved_chunks", "release_count", "holds"}:
        return invalid
    reserved, counter, rows = row["reserved_chunks"], row["release_count"], row["holds"]
    if not _count(reserved) or not _count(counter) or not isinstance(rows, list):
        return invalid
    holds: list[Hold] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict) or item.keys() != {"gen_id", "held_chunks", "read_points"}:
            return invalid
        name, chunks, points = item["gen_id"], item["held_chunks"], item["read_points"]
        if not _generation(name) or name in seen or not _count(chunks) or not _count(points):
            return invalid
        seen.add(name)
        holds.append(Hold(name, chunks, points))
    return Room(reserved, counter, tuple(holds))


def admit_build(
    host: Host, rendered_dir: PathLike, name: str, chunks: int, ceiling: int,
    counts: Mapping[str, int], release_count: int, *, command_path: str,
) -> str | Problem:
    """Admit a projection against the reservation and holds under the room lock."""

    fix = database_fix(rendered_dir, command_path)
    if not _generation(name) or not all(_count(n) for n in (chunks, ceiling, release_count)):
        return Problem("build admission arguments are invalid", fix)
    names: list[str] = []
    points: list[str] = []
    for collection, count in counts.items():
        if _COLLECTION.fullmatch(collection) is None or collection in {".", ".."} or not _count(count):
            return Problem("build admission collection count is invalid", fix)
        names.append(collection)
        points.append(str(count))
    sql = "\n".join((
        worker.bind("v_name", name),
        worker.bind("v_chunks", str(chunks)),
        worker.bind("v_ceiling", str(ceiling)),
        worker.bind("v_names", "{" + ",".join(names) + "}"),
        worker.bind("v_counts", "{" + ",".join(points) + "}"),
        worker.bind("v_release_count", str(release_count)),
        """SELECT public.build_admit(:'v_name', :'v_chunks'::bigint, :'v_ceiling'::bigint,
    :'v_names'::text[], :'v_counts'::bigint[], :'v_release_count'::bigint);
""",
    ))
    reply = _run(host, rendered_dir, sql, command_path)
    if isinstance(reply, Problem):
        return reply
    if reply not in ("held", "renewed", "skip", "room", "moved"):
        return Problem("build admission reply is invalid", fix)
    return reply


def release_build(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str,
) -> str | Problem:
    """Give back the hold taken by a run that stopped before queuing a job."""

    fix = database_fix(rendered_dir, command_path)
    if not _generation(name):
        return Problem("build release generation is invalid", fix)
    sql = worker.bind("v_name", name) + "\nSELECT public.build_release(:'v_name');\n"
    reply = _run(host, rendered_dir, sql, command_path)
    if isinstance(reply, Problem):
        return reply
    if reply not in ("released", "none"):
        return Problem("build release reply is invalid", fix)
    return reply


def read_holdings(host: Host, rendered_dir: PathLike, command_path: str) -> Holdings | Problem:
    """Count every binding and the documents with no binding, returning only ids and counts."""

    sql = worker.bind("v_limit", str(NAMED_MATTERS)) + "\n" + _HOLDINGS_SQL
    reply = _run(host, rendered_dir, sql, command_path)
    if isinstance(reply, Problem):
        return reply
    invalid = Problem("matter holdings row is invalid", database_fix(rendered_dir, command_path))
    row = _object(reply)
    if row.keys() != {"named", "other_matters", "other_chunks", "unbound_documents", "unbound_chunks"}:
        return invalid
    rows = row["named"]
    others, other_chunks = row["other_matters"], row["other_chunks"]
    unbound, unbound_chunks = row["unbound_documents"], row["unbound_chunks"]
    if (
        not isinstance(rows, list) or len(rows) > NAMED_MATTERS
        or not _count(others) or not _count(other_chunks) or not _count(unbound) or not _count(unbound_chunks)
        or (others and len(rows) < NAMED_MATTERS) or (not others and other_chunks) or (not unbound and unbound_chunks)
    ):
        return invalid
    named: list[Matter] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict) or item.keys() != {"kb_id", "chunks", "documents"}:
            return invalid
        kb_id, chunks, documents = item["kb_id"], item["chunks"], item["documents"]
        if (
            not isinstance(kb_id, str) or not re.fullmatch(TENANT_PATTERN, kb_id) or kb_id in seen
            or not _count(chunks) or not _count(documents) or not documents
        ):
            return invalid
        if named and (-chunks, kb_id) < (-named[-1].chunks, named[-1].kb_id):
            return invalid
        seen.add(kb_id)
        named.append(Matter(kb_id, chunks, documents))
    return Holdings(tuple(named), others, other_chunks, unbound, unbound_chunks)
