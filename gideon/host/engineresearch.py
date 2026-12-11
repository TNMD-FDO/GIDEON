"""Send one frozen-evidence Research turn and judge its answer and kept row."""

import json
import math
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Final, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from gideon.host import audit, report, stack
from gideon.host.enginesample import ResearchCase, build_evidence
from gideon.host.render.api import (
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_USER_EMAIL_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.render.owui import EVAL_IDENTITY
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

# exempt: acceptance bounds. Match the Research door and the drill's request.
TURN_DEADLINE_SECONDS: Final = 900
# exempt: acceptance bounds. Match the engine's margin for the container command.
_RUN_TIMEOUT_MARGIN_SECONDS: Final = 15
# exempt: acceptance bounds. Match the drill's wait for the background writer.
ROW_WAIT_SECONDS: Final = 30
# exempt: acceptance bounds. Match the drill's spacing between row reads.
ROW_POLL_SECONDS: Final = 1
# The row is written after its turn ends, so only partitions this recent are read.
_ROW_RECENT_SECONDS: Final = TURN_DEADLINE_SECONDS + ROW_WAIT_SECONDS

# Copies of the service and client contracts across the bare-host import boundary.
TURN_PATH: Final = "/turn"
_DOOR_CLIENT_MODULE: Final = "gideon.evaluation.turns.doorclient"
_KEY_FILE_EXIT_CODE: Final = 99
_EVENT_STREAM_MEDIA_TYPE: Final = "text/event-stream"
_PROGRESS_EVENTS: Final = ("passage", "phase", "text")
_ANSWER_EVENT: Final = "answer"
_FAILURE: Final = "failure"
_COMPLETE_END: Final = "complete"
_END_WORDS: Final = (_COMPLETE_END, "truncated", "tripped", "abstained", "unverified")
_FULL: Final = "full"
_SHORT: Final = "short"
_TAG_OPENING: Final = "[SRC:"
# exempt: the source tag reader's whole-candidate limit, including brackets.
_TAG_LENGTH_LIMIT: Final = 32
_RAW_SOURCE_TAG: Final = re.compile(re.escape(_TAG_OPENING) + r"[1-9][0-9]*\]")

_GATE_PATHS: Final = {
    "citations_full": f"citations,{_FULL}",
    "citations_short": f"citations,{_SHORT}",
    "quotes_read": "quotes,read",
    "quotes_passed": "quotes,passed",
    "figures_read": "details,read",
    "figures_matched": "details,matched",
    "sentences_held": "hold,sentences,held",
    "sentences_repaired": "hold,sentences,repaired",
    "sentences_removed": "hold,sentences,removed",
    "repair_sent": "repair,sent",
    "citation_format": "citation_format",
    "quote_rule": "quote_rule",
    "pincite_rule": "pincite_rule",
    "sentence_rule": "sentence_rule",
    "kind_rule": "kind_rule",
    "freeform_rule": "freeform_rule",
    "detail_rule": "detail_rule",
    "equivalence_list": "equivalence_list",
    "lean_rule": "hold,lean_rule",
}
_GATE_PROJECTION: Final = ",\n    ".join(
    f"gate_report #> '{{{path}}}' AS {name}" for name, path in _GATE_PATHS.items()
)


@dataclass(frozen=True, slots=True)
class AttemptResult:
    """The verdict and content-free figures for one Research attempt."""

    outcome: Literal["passed", "proved_nothing", "broken"]
    detail: str
    fix: str
    figures: dict[str, object]


@dataclass(frozen=True, slots=True)
class _Answer:
    """The terminal answer facts used to judge a Research attempt."""

    end: str
    text: str = field(repr=False)
    citations: tuple[tuple[str, str], ...] = field(repr=False)
    seconds: float | None


@dataclass(frozen=True, slots=True)
class _TurnRow:
    """The projected outcome, source, counts, and versions of one kept turn."""

    outcome: str
    source: str
    gate: dict[str, int | None]


def attempt_figures() -> dict[str, object]:
    """Return the figure keys with their values before a turn is sent."""

    return {"end": None, "elapsed_seconds": None, "answer_seconds": None, "passages_sent": 0, "turn_log": None}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _non_json_constant(_value: str) -> None:
    raise ValueError("non-JSON numeric constant")


def _object(line: str) -> dict[str, object] | None:
    try:
        value = json.loads(line, object_pairs_hook=_unique_fields, parse_constant=_non_json_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _word(value: object) -> str | None:
    return value if isinstance(value, str) and value.isascii() and value.isidentifier() else None


def _seconds(value: object) -> float | None:
    if type(value) is not int and type(value) is not float:
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _read_answer(payload: dict[str, object]) -> _Answer | None:
    end, text, spans, timings = (
        payload.get("end"), payload.get("text"), payload.get("sentences"), payload.get("timings_ms"),
    )
    if (
        not isinstance(end, str) or end not in _END_WORDS
        or not isinstance(text, str) or not isinstance(spans, list)
        or not isinstance(timings, dict) or "total" not in timings
    ):
        return None
    total = timings["total"]
    milliseconds = _seconds(total)
    if total is not None and milliseconds is None:
        return None

    # The placement rules are the Legal chat's composer's, so a citation the chat
    # cannot place is never counted as rendered.
    citations: list[tuple[str, str]] = []
    for span in spans:
        if not isinstance(span, dict) or not isinstance(entries := span.get("citations"), list):
            return None
        first, last = span.get("start"), span.get("end")
        if (
            type(first) is not int or type(last) is not int or not 0 <= first <= last <= len(text)
            or (first == last and not entries)
        ):
            return None
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            offset, passage = entry.get("offset"), entry.get("passage")
            rendered, form = entry.get("text"), entry.get("form")
            if (
                type(offset) is not int or not first <= offset <= last
                or type(passage) is not int or passage < 1 or not isinstance(entry.get("before"), str)
                or not isinstance(rendered, str) or form not in (_FULL, _SHORT)
            ):
                return None
            citations.append((form, rendered))
    return _Answer(end, text, tuple(citations), None if milliseconds is None else milliseconds / 1000)


def api_fix(rendered_dir: PathLike) -> str:
    """Name the API logs and apply for a service or request failure."""

    return f"Run {stack.logs_fix(rendered_dir, API_SERVICE_NAME)}. {report.apply_fix()}"


def _key_fix() -> str:
    return f"Run {report.command(f'secrets rotate {API_SECRET_NAME}')}, then retry."


def _read_reply(
    reply: subprocess.CompletedProcess[str], rendered_dir: PathLike,
) -> tuple[_Answer | Problem, float | None]:
    lines = reply.stdout.splitlines()
    last = _object(lines[-1]) if lines else None
    elapsed = _seconds(last.get("seconds")) if last is not None and last.get("kind") == "elapsed" else None
    fix = api_fix(rendered_dir)
    failure = last is not None and last.get("kind") == _FAILURE
    if reply.returncode == _KEY_FILE_EXIT_CODE:
        return Problem(f"exit {reply.returncode}", _key_fix()), None
    if reply.returncode != 0 or failure:
        exception = _word(last.get("exception")) if failure and last is not None else None
        detail = exception or (f"exit {reply.returncode}" if reply.returncode != 0 else _FAILURE)
        return Problem(detail, fix), elapsed

    malformed = Problem("malformed_reply", fix)
    head = _object(lines[0]) if lines else None
    if head is None or head.get("kind") != "head":
        return malformed, elapsed
    status, media_type = head.get("status"), head.get("media_type")
    if type(status) is not int or not 100 <= status <= 599 or not isinstance(media_type, str):
        return malformed, elapsed
    if status != HTTPStatus.OK:
        return Problem(f"HTTP {status}", _key_fix() if status == HTTPStatus.UNAUTHORIZED else fix), elapsed
    if media_type.casefold() != _EVENT_STREAM_MEDIA_TYPE:
        return malformed, elapsed
    if elapsed is None or len(lines) < 4:
        return Problem("cut_stream", fix), elapsed
    end = _object(lines[-2])
    if end is None or end.get("kind") != "end" or type(end.get("done")) is not bool:
        return Problem("cut_stream", fix), elapsed

    answer = None
    for index in range(1, len(lines) - 2):
        event = _object(lines[index])
        if (
            event is None or event.get("kind") != "event" or _seconds(event.get("offset")) is None
            or not isinstance(raw := event.get("payload"), str) or (payload := _object(raw)) is None
        ):
            return malformed, elapsed
        name = event.get("name")
        if name in _PROGRESS_EVENTS:
            continue
        if index != len(lines) - 3:
            return malformed, elapsed
        if name == _FAILURE:
            error = payload.get("error")
            code = _word(error.get("code")) if isinstance(error, dict) else None
            return (Problem(code, fix) if code is not None else malformed), elapsed
        if name != _ANSWER_EVENT or (answer := _read_answer(payload)) is None:
            return malformed, elapsed
    return (answer if answer is not None else Problem("cut_stream", fix)), elapsed


def _send(
    io: Host, rendered_dir: PathLike, case: ResearchCase, lockfile_label: str, message_id: str,
) -> tuple[_Answer | Problem, float | None]:
    request = {
        "headers": {
            API_USER_NAME_HEADER: quote(EVAL_IDENTITY.username, safe=""),
            API_USER_EMAIL_HEADER: EVAL_IDENTITY.email,
            API_USER_ROLE_HEADER: EVAL_IDENTITY.role,
        },
        "body": {
            "message": case.question,
            "message_id": message_id,
            "evidence": build_evidence(case, lockfile_label),
        },
    }
    argv = stack.exec_argv(
        rendered_dir, API_SERVICE_NAME, "python3", "-m", _DOOR_CLIENT_MODULE,
        f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{TURN_PATH}",
        str(TURN_DEADLINE_SECONDS),
    )
    try:
        result = io.run(
            argv, input=json.dumps(request, allow_nan=False),
            timeout=TURN_DEADLINE_SECONDS + _RUN_TIMEOUT_MARGIN_SECONDS,
        )
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, RecursionError) as exc:
        return Problem(type(exc).__name__, api_fix(rendered_dir)), None
    return _read_reply(result, rendered_dir)


def _read_row(line: str) -> _TurnRow | None:
    row = _object(line)
    if row is None or row.keys() != {"outcome", "source", *_GATE_PATHS}:
        return None
    outcome, source = _word(row["outcome"]), _word(row["source"])
    if outcome is None or source is None:
        return None
    gate: dict[str, int | None] = {}
    for name in _GATE_PATHS:
        value = row[name]
        if value is not None and (type(value) is not int or value < 0):
            return None
        gate[name] = value
    return _TurnRow(outcome, source, gate)


def _wait_for_row(
    io: Host, rendered_dir: PathLike, message_id: str, *,
    sleep: Callable[[float], None], clock: Callable[[], float],
) -> _TurnRow | Problem:
    fix = f"Run {stack.logs_fix(rendered_dir, WORKER_DATABASE_HOST)}, then retry."
    try:
        identifier = str(UUID(message_id))
    except ValueError:
        return Problem("the turn_log message id is invalid", fix)
    binding = audit.set_variable("v_message_id", identifier)
    sql = f"""{binding}
SELECT row_to_json(kept) FROM (
    SELECT outcome, source,
    {_GATE_PROJECTION}
    FROM public.turn_log
    WHERE message_id = :'v_message_id'
    AND at >= now() - interval '{_ROW_RECENT_SECONDS} seconds'
    LIMIT 2
) AS kept;
"""
    argv = stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
        "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
    )
    deadline = clock() + ROW_WAIT_SECONDS
    while (remaining := deadline - clock()) > 0:
        try:
            reply = io.run(argv, input=sql, timeout=remaining)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            return Problem(f"turn_log query failed ({type(exc).__name__})", fix)
        if reply.returncode != 0:
            return Problem(f"turn_log query failed (exit {reply.returncode})", fix)
        lines = reply.stdout.strip().splitlines()
        if len(lines) > 1:
            return Problem("turn_log returned more than one row", fix)
        if lines:
            row = _read_row(lines[0])
            return row if row is not None else Problem("turn_log returned an unreadable row", fix)
        if (remaining := deadline - clock()) <= 0:
            break
        sleep(min(ROW_POLL_SECONDS, remaining))
    return Problem(f"no turn_log row arrived within {ROW_WAIT_SECONDS} s", fix)


def _guarantee_fix(rendered_dir: PathLike) -> str:
    return (
        f"Do not go live on this engine. Run {stack.logs_fix(rendered_dir, API_SERVICE_NAME)}, "
        f"revert the driver or engine change, then re-run {report.command('engine verify')}."
    )


def attempt(
    io: Host, rendered_dir: PathLike, case: ResearchCase, lockfile_label: str, *,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> AttemptResult:
    """Send a fresh turn and judge its guarantees in order."""

    message_id = str(uuid4())
    answer, elapsed = _send(io, rendered_dir, case, lockfile_label, message_id)
    figures = attempt_figures()
    figures.update(elapsed_seconds=elapsed, passages_sent=len(case.passages))
    if isinstance(answer, Problem):
        return AttemptResult("broken", answer.problem, answer.fix, figures)
    figures.update(end=answer.end, answer_seconds=answer.seconds)

    raw_tags = sum(len(tag[0]) <= _TAG_LENGTH_LIMIT for tag in _RAW_SOURCE_TAG.finditer(answer.text))
    if raw_tags:
        return AttemptResult(
            "broken", f"answer contains {raw_tags} raw source tag(s)", _guarantee_fix(rendered_dir), figures,
        )
    allowed = frozenset(case.citations)
    unexpected = sum(text not in allowed for _, text in answer.citations)
    if unexpected:
        return AttemptResult(
            "broken", f"{unexpected} rendered citation(s) outside the case's forms",
            _guarantee_fix(rendered_dir), figures,
        )
    if answer.end != _COMPLETE_END:
        return AttemptResult("proved_nothing", f"end {answer.end}", "", figures)

    row = _wait_for_row(io, rendered_dir, message_id, sleep=sleep, clock=clock)
    if isinstance(row, Problem):
        return AttemptResult("broken", row.problem, row.fix, figures)
    figures["turn_log"] = {"outcome": row.outcome, "source": row.source, **row.gate}
    if row.outcome != _COMPLETE_END:
        return AttemptResult(
            "broken", f"turn_log outcome {row.outcome} for a complete answer", _guarantee_fix(rendered_dir), figures,
        )
    counts = Counter(form for form, _ in answer.citations)
    row_full, row_short = row.gate["citations_full"], row.gate["citations_short"]
    if row_full != counts[_FULL] or row_short != counts[_SHORT]:
        return AttemptResult(
            "broken",
            f"rendered citation counts disagree. The answer has {counts[_FULL]} full and {counts[_SHORT]} short. "
            f"turn_log has {row_full} full and {row_short} short",
            _guarantee_fix(rendered_dir), figures,
        )
    count = len(answer.citations)
    if not count:
        return AttemptResult("proved_nothing", "complete with no rendered citations", "", figures)
    assert elapsed is not None
    return AttemptResult("passed", f"{count} rendered citation(s) in {elapsed:.1f} s", "", figures)
