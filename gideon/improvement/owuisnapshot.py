"""The snapshot adapter that reads rated turns from the pinned Open WebUI.

It runs one statement as the database superuser over the Postgres container's
socket and projects each rating's direction, ids, time, and stored reason,
plus the rated message and its parent from the row's chat snapshot. Comments,
tags, raters, and other chat messages stay outside the projection. The reader
withholds psql diagnostics, which can quote a row.
"""

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from gideon.evaluation import record
from gideon.host import owuifeedbackshapes, report, stack
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.improvement import owuifeedback
from gideon.improvement.feedback import FeedbackRecord
from gideon.improvement.snapshot import RatedTurn, SnapshotReading, SnapshotSource

POSTGRES_SERVICE: Final[str] = record.POSTGRES_SERVICE
SUPERUSER: Final[str] = "postgres"
FRONTEND_DATABASE: Final[str] = "openwebui"


def _stack_fix() -> str:
    return f"Check the stack with {report.command('status')}, then retry."


def _read_fix() -> str:
    candidates = report.command("eval candidates --out <dir>")
    return f"Run {candidates} as root with the stack up, then retry."


def statement(start: int, end: int) -> str:
    """Build the one-row-per-rating query for the requested time window."""

    return owuifeedbackshapes.snapshot_statement(start, end)


def argv(rendered_dir: PathLike) -> list[str]:
    """Build the local socket command that reads the frontend database."""

    return stack.exec_argv(
        rendered_dir,
        POSTGRES_SERVICE,
        "psql",
        "-U",
        SUPERUSER,
        "-d",
        FRONTEND_DATABASE,
        "-v",
        "ON_ERROR_STOP=1",
        "-tA",
        "-f",
        "-",
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _decode_line(line: str) -> RatedTurn | None:
    try:
        row = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(row, Mapping):
        return None
    rating_value = row.get(owuifeedbackshapes.RATING_KEY)
    rating = owuifeedback.decode_rating(rating_value)
    created_at = row.get(owuifeedbackshapes.CREATED_AT_KEY)
    feedback_id = row.get(owuifeedbackshapes.ID_KEY)
    chat_id = row.get(owuifeedbackshapes.CHAT_ID_KEY)
    message_id = row.get(owuifeedbackshapes.MESSAGE_ID_KEY)
    model_id = row.get(owuifeedbackshapes.MODEL_ID_KEY)
    if (
        rating is None
        or isinstance(created_at, bool)
        or not isinstance(created_at, int)
        or not isinstance(feedback_id, str)
        or not feedback_id
        or not isinstance(chat_id, str)
        or not chat_id
        or not isinstance(message_id, str)
        or not message_id
        or not isinstance(model_id, str)
        or not model_id
    ):
        return None
    reason = owuifeedback.decode_reason(rating, row.get(owuifeedbackshapes.REASON_KEY))
    return RatedTurn(
        FeedbackRecord(rating, chat_id, message_id, model_id, created_at, reason),
        feedback_id,
        _text(row.get(owuifeedbackshapes.QUESTION_KEY)),
        _text(row.get(owuifeedbackshapes.ANSWER_KEY)),
        _text(row.get(owuifeedbackshapes.ANSWER_ROLE_KEY)),
    )


def decode_lines(lines: Sequence[str]) -> SnapshotReading:
    """Decode JSON output rows, counting rows that do not form a rating."""

    rows = tuple(line for line in lines if line.strip())
    turns = tuple(turn for line in rows if (turn := _decode_line(line)) is not None)
    return SnapshotReading(turns, len(rows) - len(turns))


def read(
    host: Host, rendered_dir: PathLike, start: int, end: int
) -> SnapshotReading | Problem:
    """Run one bounded database read and return only the projected fields."""

    sql = statement(start, end)
    try:
        result = host.run(argv(rendered_dir), input=sql)
    except (OSError, subprocess.SubprocessError):
        return Problem("snapshot reader command could not run", _stack_fix())
    if result.returncode != 0:
        return Problem(f"snapshot reader failed with exit code {result.returncode}", _read_fix())
    return decode_lines(result.stdout.splitlines())


@dataclass(frozen=True, slots=True)
class _BoundSource:
    host: Host
    rendered_dir: PathLike

    def read(self, start: int, end: int) -> SnapshotReading | Problem:
        return read(self.host, self.rendered_dir, start, end)


def source(host: Host, rendered_dir: PathLike) -> SnapshotSource:
    """Bind the database read; no command runs until its read method is called."""

    return _BoundSource(host, rendered_dir)
