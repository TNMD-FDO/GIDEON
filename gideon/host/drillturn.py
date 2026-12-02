"""Send the backup drill's Legal turn and read its content-free result."""

import json
import math
import subprocess
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from gideon.host import report, stack, stages
from gideon.host.engine import RUN_TIMEOUT_MARGIN_SECONDS
from gideon.host.render.api import (
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_USER_EMAIL_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.host.render.drill import DRILL_ROOT
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.render.owui import EVAL_IDENTITY
from gideon.host.report import Problem
from gideon.host.sysio import Host

QUESTION: Final = "What must a defendant show to establish ineffective assistance of counsel?"
# The corresponding turn service values are held equal in the client tests.
NO_LIVE_GENERATION: Final = "no_live_generation"
SEARCH_UNAVAILABLE: Final = "Legal's search is unavailable right now. Try again later."
COMPLETE_END: Final = "complete"
_ANSWER_END_WORDS: Final = frozenset({COMPLETE_END, "truncated", "tripped", "abstained", "unverified"})
TURN_PATH: Final = "/turn"
# exempt: use the full Research request bound so a stalled turn ends before the unit does.
TURN_DEADLINE_SECONDS: Final = 900
# exempt: the record writer runs after the response, so allow its insert to arrive.
ROW_WAIT_SECONDS: Final = 30


@dataclass(frozen=True, slots=True)
class TurnReply:
    """The codes, passage count, and timing retained from one reply."""

    kind: Literal["unavailable", "answered", "failed"]
    status: int | None = None
    code: str | int | None = None
    end: str | None = None
    passage_count: int = 0
    elapsed: float | None = None


@dataclass(frozen=True, slots=True)
class TurnRow:
    """The persisted outcome, failure code, and count of rendered citations."""

    outcome: str
    failure_state: str | None
    citation_count: int


def _object(text: str) -> dict[str, object] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _code(value: object) -> str | None:
    if isinstance(value, str) and value.isascii() and value.isidentifier():
        return value
    return None


def _seconds(value: object) -> float | None:
    if type(value) is not int and type(value) is not float:
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _status(head: dict[str, object] | None) -> int | None:
    status = head.get("status") if head is not None and head.get("kind") == "head" else None
    return status if type(status) is int and 100 <= status <= 599 else None


def _error(payload: dict[str, object] | None) -> dict[str, object]:
    error = payload.get("error") if payload is not None else None
    return error if isinstance(error, dict) else {}


def _malformed(status: int | None = None) -> TurnReply:
    return TurnReply("failed", status, "malformed_reply")


def _read_body(status: int, records: list[dict[str, object]], elapsed: float | None) -> TurnReply:
    if elapsed is None or len(records) != 1 or records[0].get("kind") != "body":
        return _malformed(status)
    text = records[0].get("text")
    if not isinstance(text, str) or status == HTTPStatus.OK:
        return _malformed(status)
    error = _error(_object(text))
    code = _code(error.get("code"))
    if (
        status == HTTPStatus.SERVICE_UNAVAILABLE and code == NO_LIVE_GENERATION
        and error.get("message") == SEARCH_UNAVAILABLE
    ):
        return TurnReply("unavailable", status, code, elapsed=elapsed)
    return TurnReply("failed", status, code, elapsed=elapsed)


def _read_stream(status: int, records: list[dict[str, object]], elapsed: float | None) -> TurnReply:
    ended = bool(records) and records[-1].get("kind") == "end"
    if ended:
        if type(records[-1].get("done")) is not bool:
            return _malformed(status)
        records = records[:-1]

    passage_count = 0
    end = None
    failure = None
    for index, record in enumerate(records, start=1):
        name = record.get("name")
        raw = record.get("payload")
        if record.get("kind") != "event" or _seconds(record.get("offset")) is None or not isinstance(raw, str):
            return _malformed(status)
        payload = _object(raw)
        if payload is None:
            return _malformed(status)
        match name:
            case "passage":
                passage_count += 1
            case "phase" | "text":
                pass
            case "answer" if index == len(records):
                end = _code(payload.get("end"))
                if end not in _ANSWER_END_WORDS or not isinstance(payload.get("text"), str):
                    return _malformed(status)
            case "failure" if index == len(records):
                failure = _code(_error(payload).get("code"))
                if failure is None:
                    return _malformed(status)
            case _:
                return _malformed(status)

    if not ended or elapsed is None or (end is None and failure is None):
        return TurnReply("failed", status, "cut_stream", elapsed=elapsed)
    if status != HTTPStatus.OK or failure is not None:
        return TurnReply("failed", status, failure, elapsed=elapsed)
    return TurnReply("answered", status, end=end, passage_count=passage_count, elapsed=elapsed)


def _read_reply(result: subprocess.CompletedProcess[str]) -> TurnReply:
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    head = _object(lines[0]) if lines else None
    status = _status(head)
    if result.returncode != 0:
        last = _object(lines[-1]) if lines else None
        exception = _code(last.get("exception")) if last is not None and last.get("kind") == "failure" else None
        return TurnReply("failed", status, exception if exception is not None else result.returncode)
    if head is None or status is None or not isinstance(media_type := head.get("media_type"), str):
        return _malformed(status)

    records: list[dict[str, object]] = []
    for line in lines[1:]:
        record = _object(line)
        if record is None:
            return _malformed(status)
        records.append(record)
    elapsed = None
    if records and records[-1].get("kind") == "elapsed":
        elapsed = _seconds(records.pop().get("seconds"))
        if elapsed is None:
            return _malformed(status)
    if media_type.casefold() == "text/event-stream":
        return _read_stream(status, records, elapsed)
    return _read_body(status, records, elapsed)


def send(io: Host) -> tuple[str, TurnReply]:
    """Send one fixed turn and return its fresh message id and retained reply."""

    message_id = str(uuid4())
    request = {
        "headers": {
            API_USER_NAME_HEADER: quote(EVAL_IDENTITY.username, safe=""),
            API_USER_EMAIL_HEADER: EVAL_IDENTITY.email,
            API_USER_ROLE_HEADER: EVAL_IDENTITY.role,
        },
        "body": {"message": QUESTION, "message_id": message_id},
    }
    argv = stack.exec_argv(
        DRILL_ROOT, API_SERVICE_NAME, "python3", "-m", "gideon.evaluation.turns.doorclient",
        f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{TURN_PATH}",
        str(TURN_DEADLINE_SECONDS),
    )
    try:
        result = io.run(argv, input=json.dumps(request), timeout=TURN_DEADLINE_SECONDS + RUN_TIMEOUT_MARGIN_SECONDS)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return message_id, TurnReply("failed", code=type(exc).__name__)
    return message_id, _read_reply(result)


def read_turn_row(io: Host, message_id: str) -> TurnRow | None | Problem:
    """Read the projected row for the sent id, or return None while it is absent."""

    try:
        identifier = UUID(message_id)
    except ValueError:
        return Problem(
            "the drill turn message id is invalid",
            f"Run {report.command('backup drill')} again to send a fresh turn.",
        )

    # UUID canonicalization above makes the interpolated value safe for SQL.
    statement = (
        "SELECT json_build_object('outcome', outcome, 'failure_state', failure_state, "
        "'citation_count', COALESCE((gate_report #>> '{citations,full}')::bigint, 0) + "
        "COALESCE((gate_report #>> '{citations,short}')::bigint, 0)) "
        f"FROM public.turn_log WHERE message_id = '{identifier}' LIMIT 2;\n"
    )
    fix = stack.logs_fix(DRILL_ROOT, "postgres")
    try:
        result = io.run(stages.psql_argv(DRILL_ROOT, "gideon", on_error_stop=True), input=statement)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return Problem(f"drill turn row query failed: {type(exc).__name__}", fix)
    if result.returncode != 0:
        return Problem(f"drill turn row query failed (exit {result.returncode})", fix)

    output = result.stdout.strip()
    if not output:
        return None
    row = _object(output)
    if row is not None and set(row) == {"outcome", "failure_state", "citation_count"}:
        outcome = _code(row["outcome"])
        failure_state = _code(row["failure_state"])
        count = row["citation_count"]
        if (
            outcome is not None and (row["failure_state"] is None or failure_state is not None)
            and type(count) is int and count >= 0
        ):
            return TurnRow(outcome, failure_state, count)
    return Problem("the drill turn row query returned an invalid result", fix)
