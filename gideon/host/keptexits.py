"""Remove kept-turn copies and report counts without exposing row contents."""

import json
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, TypeGuard
from urllib.parse import quote

from gideon.host import keptturns, owui, owuifeedbackshapes, owuiturn, stack
from gideon.host.render.worker import METRICS_ROLE
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

_DROP_ALL: Final = f"""WITH dropped AS (
    DELETE FROM public.{keptturns.KEPT_TURNS_TABLE}
    RETURNING 1
)
SELECT count(*) FROM dropped;
"""
_EXPIRE: Final = f"""WITH expired AS (
    DELETE FROM public.{keptturns.KEPT_TURNS_TABLE}
    WHERE updated_at < $1::bigint
    RETURNING 1
)
SELECT count(*) FROM expired
"""
_COUNT_KEPT: Final = f"SELECT count(*) FROM public.{keptturns.KEPT_TURNS_TABLE};\n"
_COORDINATES: Final = f"""SELECT json_build_array(
    rating_id, chat_id, rating_swept_at IS NOT NULL, chat_swept_at IS NOT NULL
)
FROM public.{keptturns.KEPT_TURNS_TABLE};
"""
_AUDIT_READ: Final = """WITH requested AS (SELECT $1::jsonb AS ids)
SELECT json_build_array(named.kind, named.id, max(entry.at))
FROM public.audit_log AS entry
CROSS JOIN requested
CROSS JOIN LATERAL (
    SELECT 'ratings' AS kind, entry.detail->'feedback_id' AS id
    WHERE entry.kind = 'feedback_swept'
    UNION ALL
    SELECT 'ratings', feedback.id
    FROM jsonb_array_elements(
        CASE WHEN entry.kind = 'chat_swept' AND jsonb_typeof(entry.detail->'feedback') = 'array'
             THEN entry.detail->'feedback' ELSE '[]'::jsonb END
    ) AS feedback(id)
    UNION ALL
    SELECT 'chats', to_jsonb(entry.chat_id)
    WHERE entry.kind = 'chat_swept'
) AS named
WHERE entry.kind IN ('feedback_swept', 'chat_swept')
  AND (requested.ids->named.kind) @> jsonb_build_array(named.id)
GROUP BY named.kind, named.id
"""
_MARK: Final = f"""WITH marked AS (
    UPDATE public.{keptturns.KEPT_TURNS_TABLE} AS kept
    SET {{column}} = swept.at
    FROM jsonb_to_recordset($1::jsonb) AS swept(rating_id text, at timestamptz)
    WHERE kept.rating_id = swept.rating_id AND kept.{{column}} IS NULL
    RETURNING 1
)
SELECT count(*) FROM marked
"""
_WITHDRAW: Final = f"""WITH withdrawn AS (
    DELETE FROM public.{keptturns.KEPT_TURNS_TABLE}
    WHERE rating_id IN (SELECT jsonb_array_elements_text($1::jsonb))
    RETURNING 1
)
SELECT count(*) FROM withdrawn
"""
_KEPT_IDS: Final = f"SELECT rating_id FROM public.{keptturns.KEPT_TURNS_TABLE};\n"


@dataclass(frozen=True, slots=True)
class ExitsResult:
    """Counts, the remaining rating ids when known, and the first problem.

    ``kept`` is None when the first statement failed, since nothing then says
    how many copies remain.
    """

    expired: int = 0
    withdrawn: int = 0
    marked: int = 0
    dropped: int = 0
    kept: int | None = 0
    kept_ids: frozenset[str] | None = field(default=None, repr=False)
    problem: Problem | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class SweptAt:
    """Newest audit times by named rating and chat id."""

    ratings: Mapping[str, datetime] = field(repr=False)
    chats: Mapping[str, datetime] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Coordinates:
    chat_id: str | None = field(repr=False)
    rating_marked: bool
    chat_marked: bool


def _id_shaped(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(value) is not None


def _bind(statement: str, payload: object) -> str:
    argument = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    argument = argument.replace("\\", "\\\\").replace("'", "''")
    return f"{statement}\\bind '{argument}'\n\\g\n"


def _rows(stdout: str, width: int) -> Iterator[list[object]]:
    for line in stdout.splitlines():
        row = json.loads(line)
        if not isinstance(row, list) or len(row) != width:
            raise ValueError
        yield row


def read_swept(
    host: Host, rendered_dir: PathLike, *, rating_ids: Set[str], chat_ids: Set[str],
) -> SweptAt | Problem:
    """Read audit evidence for the requested rating and chat ids."""

    if not rating_ids and not chat_ids:
        return SweptAt({}, {})
    fix = f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."
    if not all(_id_shaped(value) for ids in (rating_ids, chat_ids) for value in ids):
        return Problem("kept turn audit read refused invalid ids", fix)
    requested = {"ratings": rating_ids, "chats": chat_ids}
    argv = keptturns.psql_argv(
        rendered_dir, METRICS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
    )
    sql = _bind(_AUDIT_READ, {kind: sorted(ids) for kind, ids in requested.items()})
    result = keptturns.run_psql(host, argv, sql, "audit read", fix)
    if isinstance(result, Problem):
        return result
    found: dict[str, dict[str, datetime]] = {"ratings": {}, "chats": {}}
    try:
        for kind, identifier, stamp in _rows(result, 3):
            if (
                not isinstance(kind, str) or kind not in requested
                or not _id_shaped(identifier) or identifier not in requested[kind]
                or identifier in found[kind] or not isinstance(stamp, str)
            ):
                raise ValueError
            at = datetime.fromisoformat(stamp)
            if at.utcoffset() is None:
                raise ValueError
            found[kind][identifier] = at
    except (ValueError, RecursionError):
        return Problem("kept turn audit read returned invalid evidence", fix)
    return SweptAt(found["ratings"], found["chats"])


def _read_coordinates(host: Host, argv: Sequence[str], fix: str) -> dict[str, _Coordinates] | Problem:
    result = keptturns.run_psql(host, argv, _COORDINATES, "coordinates read", fix)
    if isinstance(result, Problem):
        return result
    copies: dict[str, _Coordinates] = {}
    try:
        for rating_id, chat_id, rating_marked, chat_marked in _rows(result, 4):
            if (
                not _id_shaped(rating_id) or rating_id in copies
                or (chat_id is not None and not _id_shaped(chat_id))
                or not isinstance(rating_marked, bool) or not isinstance(chat_marked, bool)
            ):
                raise ValueError
            copies[rating_id] = _Coordinates(chat_id, rating_marked, chat_marked)
    except (ValueError, RecursionError):
        return Problem("kept turn coordinates read returned invalid rows", fix)
    return copies


def _remove_or_mark(
    host: Host, argv: Sequence[str], sql: str, action: str, fix: str,
) -> int | Problem:
    result = keptturns.run_psql(host, argv, sql, action, fix)
    if isinstance(result, Problem):
        return result
    try:
        (count,) = map(int, result.splitlines())
        if count < 0:
            raise ValueError
    except ValueError:
        return Problem(f"kept turn {action} returned an invalid row count", fix)
    return count


def gone_chats(
    client: owui.Client, chat_ids: Set[str], rendered_dir: PathLike,
) -> tuple[set[str], Problem | None]:
    """Return only chats whose read answered not-found and whose later control read succeeded."""

    if not chat_ids:
        return set(), None
    fix = f"Run {stack.logs_fix(rendered_dir, 'open-webui')}, then retry."
    read_problem = Problem("Open WebUI kept turn chat read failed.", fix)
    gone: set[str] = set()
    problem: Problem | None = None
    for chat_id in sorted(chat_ids):
        try:
            response = client.request("GET", f"/api/v1/chats/{quote(chat_id, safe='')}")
        except (owui.OwuiError, OSError):
            problem = read_problem
            continue
        if response.status in owuiturn.NOT_FOUND_STATUSES:
            gone.add(chat_id)
        elif response.status != 200 or not isinstance(response.body, Mapping):
            problem = read_problem
    # A not-found response can also mean the administrator's session ended.
    try:
        client.users_all()
    except (owui.OwuiError, OSError):
        return set(), problem or Problem("Open WebUI kept turn control read failed.", fix)
    return gone, problem


def _remaining(host: Host, argv: Sequence[str], fix: str, exits: ExitsResult) -> ExitsResult:
    result = keptturns.run_psql(host, argv, _KEPT_IDS, "remaining ids read", fix)
    if isinstance(result, Problem):
        return replace(exits, problem=exits.problem or result)
    ids = result.splitlines()
    kept_ids = frozenset(ids)
    if len(ids) != len(kept_ids) or not all(_id_shaped(value) for value in ids):
        return replace(exits, problem=exits.problem or Problem(
            "kept turn remaining ids read returned invalid rows", fix,
        ))
    return replace(exits, kept=len(kept_ids), kept_ids=kept_ids)


def run(
    host: Host,
    rendered_dir: PathLike,
    client: owui.Client,
    *,
    boundary: int | None,
    capture: keptturns.CaptureResult,
    listed_chat_ids: Set[str],
    chats_complete: bool,
) -> ExitsResult:
    """Expire copies, then drop withdrawals based on complete reads."""

    argv = keptturns.psql_argv(
        rendered_dir, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
    )
    fix = f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."
    delete = _DROP_ALL if boundary is None else _bind(_EXPIRE, boundary)
    result = keptturns.run_psql(host, argv, delete + _COUNT_KEPT, "exits", fix)
    if isinstance(result, Problem):
        return ExitsResult(kept=None, problem=result)

    try:
        deleted, kept = map(int, result.splitlines())
        if min(deleted, kept) < 0:
            raise ValueError
    except ValueError:
        return ExitsResult(kept=None, problem=Problem("kept turn exits returned invalid row counts", fix))
    if boundary is None:
        return ExitsResult(dropped=deleted, kept=kept, kept_ids=frozenset() if kept == 0 else None)

    copies = _read_coordinates(host, argv, fix)
    if isinstance(copies, Problem):
        return ExitsResult(expired=deleted, kept=kept, problem=copies)
    missing_ratings = {
        rating_id for rating_id, copy in copies.items()
        if capture.complete and not copy.rating_marked
        and (rating_id not in capture.seen or rating_id in capture.unrated)
    }
    unlisted_chats = {
        rating_id: copy.chat_id for rating_id, copy in copies.items()
        if chats_complete and not copy.chat_marked and copy.chat_id is not None
        and copy.chat_id not in listed_chat_ids
    }
    unlisted_chat_ids = set(unlisted_chats.values())
    swept = read_swept(
        host, rendered_dir, rating_ids=missing_ratings, chat_ids=unlisted_chat_ids,
    )
    if isinstance(swept, Problem):
        return _remaining(host, argv, fix, ExitsResult(expired=deleted, kept=kept, problem=swept))

    rating_marks = {rating_id: swept.ratings[rating_id] for rating_id in missing_ratings & swept.ratings.keys()}
    chat_marks = {
        rating_id: swept.chats[chat_id] for rating_id, chat_id in unlisted_chats.items()
        if chat_id in swept.chats
    }
    marked = 0
    problem: Problem | None = None
    for column, marks in (("rating_swept_at", rating_marks), ("chat_swept_at", chat_marks)):
        if marks:
            payload = [{"rating_id": rating_id, "at": marks[rating_id].isoformat()} for rating_id in sorted(marks)]
            count = _remove_or_mark(host, argv, _bind(_MARK.format(column=column), payload), "mark write", fix)
            if isinstance(count, Problem):
                problem = problem or count
            else:
                marked += count

    gone, chat_problem = gone_chats(client, unlisted_chat_ids - swept.chats.keys(), rendered_dir)
    problem = problem or chat_problem
    withdrawals = missing_ratings - swept.ratings.keys()
    withdrawals.update(rating_id for rating_id, chat_id in unlisted_chats.items() if chat_id in gone)
    withdrawn = 0
    if withdrawals:
        count = _remove_or_mark(host, argv, _bind(_WITHDRAW, sorted(withdrawals)), "withdrawal delete", fix)
        if isinstance(count, Problem):
            problem = problem or count
        else:
            withdrawn = count
    return _remaining(
        host, argv, fix, ExitsResult(
            expired=deleted, withdrawn=withdrawn, marked=marked, kept=kept - withdrawn, problem=problem,
        ),
    )
