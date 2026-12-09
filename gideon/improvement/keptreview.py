"""Read the rated-turn review queue and record verdicts and adopted blocks."""

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Final, TypeGuard

from gideon.host import keptturns, owuifeedbackshapes, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

VERDICTS: Final = ("accepted", "edited", "rejected")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")


class WaitReason(StrEnum):
    NEVER_REVIEWED = "never_reviewed"
    CONTENT_CHANGED = "content_changed"
    MISSING_BLOCK = "missing_block"


class VerdictResult(StrEnum):
    RECORDED = "recorded"
    NOT_RECORDED = "not_recorded"


@dataclass(frozen=True, slots=True, repr=False)
class WaitingTurn:
    """One rated turn and the record version the reviewer was shown."""

    rating_id: str
    thumb: str
    reason: str | None
    question: str | None
    answer: str | None
    created_at: int
    message_id: str | None
    chat_id: str | None
    content_changed_at: str
    review: str | None
    reviewed_at: str | None
    wait_reason: WaitReason

    def __repr__(self) -> str:
        return type(self).__name__


@dataclass(frozen=True, slots=True)
class QueueReading:
    turns: tuple[WaitingTurn, ...]
    unreadable: int


@dataclass(frozen=True, slots=True)
class MissingBlock:
    block_id: str
    adopted_on: date


def _utc_projection(column: str) -> str:
    return f"""to_char({column} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')"""


_CONTENT_STAMP = _utc_projection("kept.content_changed_at")
_REVIEW_STAMP = _utc_projection("kept.reviewed_at")

# The bound JSON array contains the IDs present in the file. A missing block
# takes precedence so it stays visible when the turn's content also changed.
_QUEUE_STATEMENT = f"""SELECT json_build_object(
    'rating_id', kept.rating_id, 'thumb', kept.thumb, 'reason', kept.reason,
    'question', kept.question, 'answer', kept.answer, 'created_at', kept.created_at,
    'message_id', kept.message_id, 'chat_id', kept.chat_id,
    'content_changed_at', {_CONTENT_STAMP},
    'review', kept.review, 'reviewed_at', {_REVIEW_STAMP}, 'wait_reason', waiting.reason
)::text
FROM public.{keptturns.KEPT_TURNS_TABLE} AS kept
CROSS JOIN LATERAL (
    SELECT CASE
        WHEN kept.review_block IS NOT NULL AND NOT ($1::jsonb ? kept.review_block)
            THEN '{WaitReason.MISSING_BLOCK}'
        WHEN kept.reviewed_at IS NULL THEN '{WaitReason.NEVER_REVIEWED}'
        WHEN kept.content_changed_at IS DISTINCT FROM kept.reviewed_content_at
            THEN '{WaitReason.CONTENT_CHANGED}'
    END AS reason
) AS waiting
WHERE waiting.reason IS NOT NULL
ORDER BY kept.created_at, kept.rating_id"""

_VERDICT_STATEMENT = f"""UPDATE public.{keptturns.KEPT_TURNS_TABLE} AS kept
SET reviewed_at = clock_timestamp(), review = verdict.review,
    reviewed_content_at = kept.content_changed_at, review_block = verdict.review_block
FROM jsonb_to_record($1::jsonb) AS verdict (
    rating_id text, review text, review_block text, content_changed_at text, reviewed_at text
)
WHERE kept.rating_id = verdict.rating_id
  AND {_CONTENT_STAMP} = verdict.content_changed_at
  AND {_REVIEW_STAMP} IS NOT DISTINCT FROM verdict.reviewed_at
RETURNING kept.rating_id"""

_INSERT_BLOCK_STATEMENT = """INSERT INTO public.adopted_blocks (block_id)
VALUES ($1::jsonb ->> 'block_id')"""

_MISSING_BLOCKS_STATEMENT = """SELECT json_build_object(
    'block_id', block_id,
    'adopted_on', to_char(adopted_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')
)::text
FROM public.adopted_blocks
WHERE NOT ($1::jsonb ? block_id)
ORDER BY adopted_at, block_id"""

_DELETE_BLOCKS_STATEMENT = """DELETE FROM public.adopted_blocks
WHERE $1::jsonb ? block_id"""


def _logs_fix(rendered_dir: PathLike) -> str:
    return f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."


def _run_statement(
    host: Host, rendered_dir: PathLike, statement: str, values: object, action: str,
) -> str | Problem:
    payload = json.dumps(values, ensure_ascii=True, separators=(",", ":"))
    argument = payload.replace("\\", "\\\\").replace("'", "''")
    script = f"{statement}\n\\bind '{argument}'\n\\g\n"
    argv = keptturns.psql_argv(rendered_dir, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE)
    return keptturns.run_psql(host, argv, script, action, _logs_fix(rendered_dir))


def _lines(output: str) -> list[str]:
    # JSON escapes line feeds inside strings, but other line separators can arrive raw.
    return output.removesuffix("\n").split("\n") if output else []


def _json_object(line: str) -> Mapping[str, object] | None:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(value) is not None


def _is_text_or_none(value: object) -> TypeGuard[str | None]:
    return value is None or isinstance(value, str)


def _is_stamp(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or _STAMP.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _decode_turn(line: str) -> WaitingTurn | None:
    row = _json_object(line)
    if row is None:
        return None
    rating_id = row.get("rating_id")
    thumb = row.get("thumb")
    reason = row.get("reason")
    question = row.get("question")
    answer = row.get("answer")
    created_at = row.get("created_at")
    message_id = row.get("message_id")
    chat_id = row.get("chat_id")
    content_changed_at = row.get("content_changed_at")
    review = row.get("review")
    reviewed_at = row.get("reviewed_at")
    reason_code = row.get("wait_reason")
    if (
        not _is_id(rating_id)
        or not isinstance(thumb, str) or thumb not in owuifeedbackshapes.RATING_VALUES.values()
        or not _is_text_or_none(reason)
        or not _is_text_or_none(question)
        or not _is_text_or_none(answer)
        or not isinstance(created_at, int) or isinstance(created_at, bool)
        or (message_id is not None and not _is_id(message_id))
        or (chat_id is not None and not _is_id(chat_id))
        or not _is_stamp(content_changed_at)
        or not _is_text_or_none(review) or (review is not None and review not in VERDICTS)
        or (reviewed_at is not None and not _is_stamp(reviewed_at))
        or not isinstance(reason_code, str)
    ):
        return None
    try:
        wait_reason = WaitReason(reason_code)
        datetime.fromtimestamp(created_at, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return WaitingTurn(
        rating_id=rating_id, thumb=thumb, reason=reason, question=question, answer=answer,
        created_at=created_at, message_id=message_id, chat_id=chat_id, content_changed_at=content_changed_at,
        review=review, reviewed_at=reviewed_at, wait_reason=wait_reason,
    )


def read_queue(host: Host, rendered_dir: PathLike, file_block_ids: Collection[str]) -> QueueReading | Problem:
    """Return the waiting turns and the number of unreadable rows."""

    result = _run_statement(host, rendered_dir, _QUEUE_STATEMENT, sorted(file_block_ids), "queue read")
    if isinstance(result, Problem):
        return result
    lines = _lines(result)
    turns = tuple(turn for line in lines if (turn := _decode_turn(line)) is not None)
    return QueueReading(turns, len(lines) - len(turns))


def write_verdict(
    host: Host, rendered_dir: PathLike, turn: WaitingTurn, verdict: str, *, block_id: str | None = None,
) -> VerdictResult | Problem:
    """Record a verdict only if the row still matches the reviewer's snapshot."""

    if verdict not in VERDICTS:
        return Problem("the review verdict is invalid", f"Use one of {', '.join(VERDICTS)}.")
    values = {
        "rating_id": turn.rating_id, "review": verdict,
        "review_block": None if verdict == "rejected" else block_id,
        "content_changed_at": turn.content_changed_at, "reviewed_at": turn.reviewed_at,
    }
    result = _run_statement(host, rendered_dir, _VERDICT_STATEMENT, values, "verdict write")
    if isinstance(result, Problem):
        return result
    if not result:
        return VerdictResult.NOT_RECORDED
    if result.removesuffix("\n") == turn.rating_id:
        return VerdictResult.RECORDED
    return Problem("the kept turn verdict write returned an invalid result", _logs_fix(rendered_dir))


def record_adopted_block(host: Host, rendered_dir: PathLike, block_id: str) -> Problem | None:
    """Record a block in the ledger before appending it to the file."""

    result = _run_statement(host, rendered_dir, _INSERT_BLOCK_STATEMENT, {"block_id": block_id}, "block ledger write")
    return result if isinstance(result, Problem) else None


def read_missing_blocks(
    host: Host, rendered_dir: PathLike, file_block_ids: Collection[str],
) -> tuple[MissingBlock, ...] | Problem:
    """Read adoption dates for ledger blocks absent from the file."""

    result = _run_statement(host, rendered_dir, _MISSING_BLOCKS_STATEMENT, sorted(file_block_ids), "block ledger read")
    if isinstance(result, Problem):
        return result
    missing: list[MissingBlock] = []
    for line in _lines(result):
        row = _json_object(line)
        if row is None:
            break
        block_id, adopted_on = row.get("block_id"), row.get("adopted_on")
        if not _is_id(block_id) or not isinstance(adopted_on, str):
            break
        try:
            missing.append(MissingBlock(block_id, date.fromisoformat(adopted_on)))
        except ValueError:
            break
    else:
        return tuple(missing)
    return Problem("the kept turn block ledger returned an unreadable row", _logs_fix(rendered_dir))


def remove_adopted_blocks(host: Host, rendered_dir: PathLike, block_ids: Collection[str]) -> Problem | None:
    """Remove a failed append's ledger row or acknowledge missing blocks."""

    result = _run_statement(host, rendered_dir, _DELETE_BLOCKS_STATEMENT, sorted(block_ids), "block ledger removal")
    return result if isinstance(result, Problem) else None
