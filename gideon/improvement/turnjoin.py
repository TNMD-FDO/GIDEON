"""Read the IDs and outcome that join a rating to its logged turn.

The refusal reading lives here so every reader of a rated turn's record, the
feedback section and the review among them, decides a refusal the same way.
The decoder checks the family against the guardrail's list so every reader
prints only a checked family or a fixed word.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import batched
from typing import Final

from gideon.evaluation.pool_coordinates import BATCH_SIZE
from gideon.evaluation.record import reader_logs_fix
from gideon.guardrail.families import REFUSAL_BY_FAMILY
from gideon.guardrail.writer import bounded_id
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind
from gideon.improvement.sections import parse_lines, read_rows

TRIPPED_OUTCOME: Final = "tripped"
UNNAMED_FAMILY: Final = "unnamed"
UNLISTED_FAMILY: Final = "unlisted"

_STATEMENT: Final = """WITH newest AS (
    SELECT DISTINCT ON (message_id) message_id, chat_id, outcome, trip_family, evidence
    FROM public.turn_log
    WHERE message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY message_id, at DESC, id DESC
)
SELECT json_build_object(
    'message_id', message_id, 'chat_id', chat_id, 'outcome', outcome, 'trip_family', trip_family,
    'chunk_ids', CASE
        WHEN evidence IS NULL OR evidence = 'null'::jsonb THEN '[]'::jsonb
        WHEN jsonb_typeof(evidence) = 'array' THEN COALESCE((
            SELECT jsonb_agg(entry -> 'chunk_id' ORDER BY evidence_position)
            FROM jsonb_array_elements(evidence) WITH ORDINALITY AS item(entry, evidence_position)
        ), '[]'::jsonb)
    END
)::text
FROM newest;"""


@dataclass(frozen=True, slots=True)
class TurnRecord:
    """The latest turn outcome and its evidence IDs in their original order.

    The trip family is a listed family, ``unlisted``, or null.
    """

    message_id: str
    chat_id: str | None
    outcome: str
    trip_family: str | None
    chunk_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RefusalReading:
    """Whether a turn joined and its refusal family, including ``unnamed`` and ``unlisted``."""

    joined: bool
    family: str | None


def _word(value: object) -> str | None:
    word = bounded_id(value)
    return word if word is not None and word[0].isalpha() and word.islower() else None


def _decode(line: str) -> TurnRecord | None:
    try:
        row = json.loads(line)
        if not isinstance(row, dict):
            return None
        raw_chat, raw_family = row["chat_id"], row["trip_family"]
        message_id = bounded_id(row["message_id"])
        chat_id = bounded_id(raw_chat)
        outcome = _word(row["outcome"])
        trip_family = _word(raw_family)
        chunks = row["chunk_ids"]
    except (ValueError, RecursionError, KeyError):
        return None
    if (
        message_id is None or outcome is None
        or (raw_chat is not None and chat_id is None)
        or (raw_family is not None and trip_family is None)
        or not isinstance(chunks, list)
    ):
        return None
    if trip_family is not None and trip_family not in REFUSAL_BY_FAMILY:
        trip_family = UNLISTED_FAMILY
    chunk_ids: dict[str, None] = {}
    for chunk in chunks:
        if chunk is not None:
            chunk_id = bounded_id(chunk)
            if chunk_id is None:
                return None
            chunk_ids[chunk_id] = None
    return TurnRecord(message_id, chat_id, outcome, trip_family, tuple(chunk_ids))


def read_records(host: Host, rendered_dir: PathLike, message_ids: Iterable[str]) -> dict[str, TurnRecord] | Problem:
    """Read the newest turn per message in one metrics-reader invocation."""

    ids: set[str] = set()
    for message_id in message_ids:
        checked = bounded_id(message_id)
        if checked is None:
            return Problem("turn record read has an invalid message ID", reader_logs_fix(rendered_dir))
        ids.add(checked)
    if not ids:
        return {}

    script = "\n".join(
        f"{bind('v_ids', json.dumps(batch, separators=(',', ':')))}\n{_STATEMENT}"
        for batch in batched(sorted(ids), BATCH_SIZE)
    ) + "\n"
    try:
        lines = read_rows(host, rendered_dir, script)
    except UnicodeError:
        return Problem("metrics reader returned invalid text", reader_logs_fix(rendered_dir))
    if isinstance(lines, Problem):
        return Problem(lines.problem, reader_logs_fix(rendered_dir))

    def decode_requested(line: str) -> TurnRecord | None:
        record = _decode(line)
        if record is None or record.message_id not in ids:
            return None
        ids.remove(record.message_id)
        return record

    records = parse_lines(lines, decode_requested, "metrics reader returned {count} unreadable turn record rows")
    if isinstance(records, Problem):
        return Problem(records.problem, reader_logs_fix(rendered_dir))
    return {record.message_id: record for record in records}


def match_record(
    records: Mapping[str, TurnRecord], message_id: str | None, chat_id: str | None,
) -> TurnRecord | None:
    """Match a message and require agreement when both sides name a chat."""

    if message_id is None:
        return None
    record = records.get(message_id)
    if record is not None and chat_id is not None and record.chat_id is not None and chat_id != record.chat_id:
        return None
    return record


def read_refusal(record: TurnRecord | None) -> RefusalReading:
    """Read a refusal as its listed family, ``unnamed`` for null, or ``unlisted`` for any other word."""

    if record is None:
        return RefusalReading(False, None)
    if record.outcome == TRIPPED_OUTCOME:
        family = UNNAMED_FAMILY if record.trip_family is None else record.trip_family
        return RefusalReading(True, family)
    return RefusalReading(True, None)
