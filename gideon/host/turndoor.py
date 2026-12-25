"""Send a Research turn as the eval identity and poll for its kept row."""

import json
import math
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from gideon.host import audit, stack
from gideon.host.render.api import (
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_USER_EMAIL_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.render.owui import EVAL_IDENTITY
from gideon.host.sysio import Host, PathLike

# exempt: service contract across the bare-host import boundary.
TURN_PATH: Final = "/turn"
# exempt: client contract across the bare-host import boundary.
_DOOR_CLIENT_MODULE: Final = "gideon.evaluation.turns.doorclient"
# exempt: acceptance bounds. Match the Research door and the drill's request.
TURN_DEADLINE_SECONDS: Final = 900
# exempt: acceptance bounds.  Host.run must outlive curl's bound.
RUN_TIMEOUT_MARGIN_SECONDS: Final[int] = 15
# exempt: acceptance bounds. Allow the background writer's insert to arrive.
ROW_WAIT_SECONDS: Final = 30
# exempt: acceptance bounds. Spacing between row reads.
ROW_POLL_SECONDS: Final = 1
# exempt: acceptance bounds. The row is written after its turn ends, so only
# partitions this recent are read.
_ROW_RECENT_SECONDS: Final = TURN_DEADLINE_SECONDS + ROW_WAIT_SECONDS


@dataclass(frozen=True, slots=True)
class SendFailure:
    """The class name of the exception that stopped the client from running."""

    exception: str


@dataclass(frozen=True, slots=True)
class RowFailure:
    """The kind and content-free detail of a failed row read."""

    kind: Literal["invalid_id", "could_not_run", "nonzero_exit", "multiple_rows", "unreadable_row"]
    detail: str | int | None = None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _non_json_constant(_value: str) -> None:
    raise ValueError("non-JSON numeric constant")


def read_object(line: str) -> dict[str, object] | None:
    """Read a JSON object, refusing duplicate fields and non-JSON constants."""

    try:
        value = json.loads(line, object_pairs_hook=_unique_fields, parse_constant=_non_json_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read_word(value: object) -> str | None:
    """Read an ASCII identifier word."""

    return value if isinstance(value, str) and value.isascii() and value.isidentifier() else None


def read_seconds(value: object) -> float | None:
    """Read a finite, non-negative number of seconds."""

    if type(value) is not int and type(value) is not float:
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def send(
    io: Host, rendered_dir: PathLike, message: str, evidence: dict[str, object] | None = None,
) -> tuple[str, subprocess.CompletedProcess[str] | SendFailure]:
    """Mint a message id and run the API's door client with the request on stdin."""

    message_id = str(uuid4())
    body: dict[str, object] = {"message": message, "message_id": message_id}
    if evidence is not None:
        body["evidence"] = evidence
    request = {
        "headers": {
            API_USER_NAME_HEADER: quote(EVAL_IDENTITY.username, safe=""),
            API_USER_EMAIL_HEADER: EVAL_IDENTITY.email,
            API_USER_ROLE_HEADER: EVAL_IDENTITY.role,
        },
        "body": body,
    }
    argv = stack.exec_argv(
        rendered_dir, API_SERVICE_NAME, "python3", "-m", _DOOR_CLIENT_MODULE,
        f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{TURN_PATH}",
        str(TURN_DEADLINE_SECONDS),
    )
    try:
        result = io.run(
            argv, input=json.dumps(request, allow_nan=False),
            timeout=TURN_DEADLINE_SECONDS + RUN_TIMEOUT_MARGIN_SECONDS,
        )
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, RecursionError) as exc:
        return message_id, SendFailure(type(exc).__name__)
    return message_id, result


def read_row(
    io: Host, argv: list[str], message_id: str, columns: str, timeout: float | None = None,
) -> dict[str, object] | RowFailure | None:
    """Read one recent turn_log row over the caller's constant SQL projection."""

    try:
        identifier = str(UUID(message_id))
    except ValueError:
        return RowFailure("invalid_id")
    binding = audit.set_variable("v_message_id", identifier)
    sql = f"""{binding}
SELECT row_to_json(kept) FROM (
    SELECT {columns}
    FROM public.turn_log
    WHERE message_id = :'v_message_id'
    AND at >= now() - interval '{_ROW_RECENT_SECONDS} seconds'
    LIMIT 2
) AS kept;
"""
    try:
        reply = io.run(argv, input=sql, timeout=timeout)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return RowFailure("could_not_run", type(exc).__name__)
    if reply.returncode != 0:
        return RowFailure("nonzero_exit", reply.returncode)
    lines = reply.stdout.strip().splitlines()
    if len(lines) > 1:
        return RowFailure("multiple_rows")
    if not lines:
        return None
    row = read_object(lines[0])
    return row if row is not None else RowFailure("unreadable_row")


def poll[T](
    read: Callable[[float], T], sleep: Callable[[float], None], clock: Callable[[], float],
) -> T | None:
    """Poll for the first row or failure, bounding every read by the time left."""

    deadline = clock() + ROW_WAIT_SECONDS
    while (remaining := deadline - clock()) > 0:
        result = read(remaining)
        if result is not None:
            return result
        if (remaining := deadline - clock()) <= 0:
            break
        sleep(min(ROW_POLL_SECONDS, remaining))
    return None
