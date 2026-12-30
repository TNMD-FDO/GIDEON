"""The direct serving-engine verification command."""

import argparse
import datetime
import json
import math
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml  # type: ignore[import-untyped]

from gideon import guardrail
from gideon.host import (
    apply,
    backuplock,
    engineresearch,
    enginesample,
    models,
    nogpu,
    owui,
    owuiturn,
    report,
    secrets,
    site,
    stack,
    tls,
)
from gideon.host import audit as audit_module
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.courts import CourtFileError, lowest_lockfile_label
from gideon.host.render.engine import EMBED, GENERATOR, RERANK, ModelServerMember
from gideon.host.render.owui import (
    EVAL_IDENTITY,
    EVAL_PASSWORD_SECRET,
    GENERAL_MODEL_ID,
)
from gideon.host.render.services.model_server import model_flag_arguments
from gideon.host.report import Problem, StageResult, print_stage
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost
from gideon.host.turndoor import RUN_TIMEOUT_MARGIN_SECONDS
from gideon.turn import plan as query_plan

_SITE_PATH: Final[str] = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final[str] = "/etc/gideon/rendered"
_FRONTEND_DELETE_FIX: Final[str] = (
    "Check the eval account's chat list in the frontend, then retry."
)
# curl's own diagnostic is safe to show (never a response body); one line, bounded.
_STDERR_LIMIT: Final[int] = 200

# exempt: the pinned frontend permits one account fifteen sign-in attempts in
# a rolling window. This bounds GIDEON's widest batch of engine sequences;
# correct it when the frontend pin's window changes.
CONCURRENT_SESSIONS_CEILING: Final[int] = 15
# E63: starting width for eval slices that can run cases concurrently.
EVAL_WIDTH: Final[int] = 4

# exempt: acceptance bounds, starting values corrected by measurement.  The
# smoke is a bounded operator check; the timing is not a pass threshold.
SMOKE_TIMEOUT_SECONDS: Final[int] = 120
# exempt: acceptance bounds. The in-container process argv read bound.
SEQUENCE_CAP_TIMEOUT_SECONDS: Final[int] = 5
# The nominal needle lengths (32k, 128k, 256k): a product decision, not a starting value.
NEEDLE_LENGTHS: Final[tuple[int, ...]] = (32_768, 131_072, 262_144)
# exempt: acceptance bounds.  The bounded recall answer reserve.
NEEDLE_MAX_TOKENS: Final[int] = 64
# exempt: acceptance bounds.  A deterministic needle request seed.
NEEDLE_SEED: Final[int] = 1
# exempt: acceptance bounds.  Reserve beyond the answer bound.
NEEDLE_SIZING_MARGIN_TOKENS: Final[int] = 256
# exempt: acceptance bounds.  Minimum exact-fill fraction.
NEEDLE_MIN_FILL: Final[float] = 0.97
# exempt: acceptance bounds.  Maximum correction rounds.
NEEDLE_SIZING_ROUNDS: Final[int] = 6
# exempt: acceptance bounds.  Tokenization request bound.
TOKENIZE_TIMEOUT_SECONDS: Final[int] = 60
# exempt: acceptance bounds. The embedding vectors request bound.
EMBED_VECTORS_TIMEOUT_SECONDS: Final[int] = 60
# exempt: acceptance bounds. The embedding throughput request bound.
EMBED_THROUGHPUT_TIMEOUT_SECONDS: Final[int] = 120
# exempt: acceptance bounds. The embedding latency request bound.
EMBED_LATENCY_TIMEOUT_SECONDS: Final[int] = 60
# exempt: acceptance bounds. The reranker triple request bound.
RERANK_TRIPLE_TIMEOUT_SECONDS: Final[int] = 60
# exempt: acceptance bounds. The reranker latency request bound.
RERANK_LATENCY_TIMEOUT_SECONDS: Final[int] = 60
# exempt: acceptance bounds. The reranker throughput request bound.
RERANK_THROUGHPUT_TIMEOUT_SECONDS: Final[int] = 120
# exempt: acceptance bounds. The unit-vector norm tolerance.
EMBED_NORM_TOLERANCE: Final[float] = 1e-3
# exempt: acceptance bounds.  Per-needle request bound.
NEEDLE_TIMEOUT_SECONDS: Final[int] = 600
# exempt: acceptance bounds.  The structured-output request bound.
STRUCTURED_TIMEOUT_SECONDS: Final[int] = 180
# exempt: acceptance bounds.  The reasoning and JSON answer reserve.
STRUCTURED_MAX_TOKENS: Final[int] = 2048
# exempt: acceptance bounds.  The attempts a gate row may send for a sample
# that proved nothing.
SAMPLE_ATTEMPTS: Final[int] = 3
# exempt: acceptance bounds. The starting value is
# gideon.evaluation.turns.run's TURN_TIMEOUT_SECONDS; a measured positive took
# 245 s of thinking.
FRONTEND_TURN_TIMEOUT_SECONDS: Final[int] = 600
FRONTEND_ROW_PREFIX: Final[str] = "frontend-"
RESEARCH_ROW_PREFIX: Final[str] = "research-"
# exempt: acceptance bounds. Wait for the API before sending the Research cases.
RESEARCH_API_WAIT_SECONDS: Final[int] = 60

# The empty Expect header stops curl's 100-continue handshake on a body over a
# kilobyte (a needle prompt is a megabyte), so no request waits on the server's
# interim reply. The image's curl (7.81) still reports time_starttransfer under
# a millisecond behind such an upload, so the needle keeps no first-byte figure;
# the smoke's small request measures its first byte as the stream's first chunk.
ENGINE_CURL_SCRIPT: Final[str] = r'''set -eu
if [ -z "${1:-}" ] || [ ! -s "$1" ]; then
    echo "$4 secret file is missing or empty" >&2
    exit 99
fi
umask 077
f=$(mktemp /tmp/gideon-engine-verify.XXXXXX) || exit 99
trap 'rm -f "$f"' EXIT
{
    printf 'header = "Authorization: Bearer '
    tr -d '\r\n' < "$1"
    printf '"\n'
} > "$f"
curl -K "$f" --silent --show-error --max-time "$3" -H 'Content-Type: application/json' -H 'Expect:' --data-binary @- -w '\n@gideon-engine-verify http_code=%{http_code} time_starttransfer=%{time_starttransfer} time_total=%{time_total}\n' "$2"
exit $?
'''

_MARKER: Final[str] = "@gideon-engine-verify"
_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{re.escape(_MARKER)} http_code=(?P<status>[0-9]+) "
    r"time_starttransfer=(?P<first>[0-9]+(?:\.[0-9]+)?) "
    r"time_total=(?P<elapsed>[0-9]+(?:\.[0-9]+)?)$",
    re.MULTILINE,
)
_MARKER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{re.escape(_MARKER)}[^\r\n]*$", re.MULTILINE
)


@dataclass(frozen=True, slots=True)
class EngineReply:
    """The text-only result of one in-container curl request."""

    status: int | None
    body_text: str
    json: object | None
    events: tuple[Mapping[str, object], ...]
    done: bool
    time_to_first_byte: float | None
    elapsed: float | None
    problem: Problem | None

    def __repr__(self) -> str:
        """Keep response and stream text out of diagnostic representations."""

        return (
            "EngineReply("
            f"status={self.status!r}, body_text=<redacted>, json=<redacted>, "
            f"events={len(self.events)}, done={self.done!r}, "
            f"time_to_first_byte={self.time_to_first_byte!r}, elapsed={self.elapsed!r}, "
            f"problem={self.problem!r})"
        )


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """One deterministic engine check and the figures it may keep."""

    name: str
    ok: bool
    detail: str
    fix: str
    figures: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class EngineTarget:
    """The selected engine profile, served model, window, and sequence capacity."""

    profile_name: str
    served_model_name: str
    window: int
    max_num_seqs: int | None = field(default=None, kw_only=True)
    client_reserve_seqs: int = field(default=0, kw_only=True)


@dataclass(frozen=True, slots=True)
class _EmbedTarget:
    """The embedding pin's served name and its selected vector space."""

    served_name: str
    dimensions: int
    space_id: str


@dataclass(frozen=True, slots=True)
class _RerankTarget:
    """The reranker pin's served name and flags."""

    served_name: str
    flags: Mapping[str, str | int | float | bool]


def _failed(name: str, detail: str, fix: str) -> StageResult:
    return StageResult(name, False, detail, fix)


def _failed_reply(problem: Problem) -> EngineReply:
    """A reply that never reached parsing: no status, no body, the problem alone."""

    return EngineReply(None, "", None, (), False, None, None, problem)


def _root_fix() -> str:
    return report.root_fix("engine verify")


def _apply_fix() -> str:
    return report.apply_fix()


def _sample_fix() -> str:
    verify = report.command("engine verify")
    return f"Edit eval/engine-verify/sample.yaml, then re-run {verify}."


def _models_fix() -> str:
    verify = report.command("engine verify")
    return f"Edit models.lock, then re-run {verify}."


def _filler_fix() -> str:
    verify = report.command("engine verify")
    return (
        "Adjust needle.filler in eval/engine-verify/sample.yaml to a paragraph the engine "
        f"tokenizes to a steady count, then re-run {verify}."
    )


def _engine_fix(rendered_dir: PathLike, member: ModelServerMember) -> str:
    verify = report.command("engine verify")
    return (
        f"Do not go live on this {member.words}. "
        f"Run {stack.logs_fix(rendered_dir, member.service_name)}, "
        f"revert the driver or {member.words} change, then re-run {verify}."
    )


def _stopped_server_fix(rendered_dir: PathLike, member: ModelServerMember) -> str:
    apply_command = report.command("apply")
    verify = report.command("engine verify")
    return (
        f"Run {apply_command} (which starts the {member.words} and waits for its health); "
        f"then read its logs with {stack.logs_fix(rendered_dir, member.service_name)}; "
        f"then re-run {verify}."
    )


def _frontend_fix(rendered_dir: PathLike) -> str:
    apply_command = report.command("apply")
    verify = report.command("engine verify")
    return (
        f"Do not go live on this frontend. Run {apply_command} "
        "(which renders the frontend's connection to General's service and "
        "syncs General's model record); "
        f"then read the frontend logs with {stack.logs_fix(rendered_dir, 'open-webui')}; "
        f"then re-run {verify}."
    )


def _decline_fix(condition: str = "the model declines on every run") -> str:
    verify = report.command("engine verify")
    return (
        f"Run {verify} by hand; when {condition}, "
        "supersede the case under a new id as eval/engine-verify/README.md says."
    )


def _rendered_has_model_server(
    io: Host, rendered_dir: PathLike, member: ModelServerMember
) -> bool | str:
    compose_path = Path(rendered_dir) / "compose.yaml"
    try:
        document = yaml.safe_load(io.read_text(compose_path))
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return "rendered Compose file is unavailable"
    except yaml.YAMLError:
        return "rendered Compose file is invalid"
    if not isinstance(document, Mapping):
        return "rendered Compose file has no services map"
    services = document.get("services")
    if not isinstance(services, Mapping):
        return "rendered Compose file has no services map"
    return member.service_name in services


def _response_problem(
    rendered_dir: PathLike, member: ModelServerMember, detail: str
) -> Problem:
    return Problem(detail, _engine_fix(rendered_dir, member))


def _body_from_response(
    body_text: str, rendered_dir: PathLike, member: ModelServerMember
) -> tuple[object | None, tuple[Mapping[str, object], ...], bool, Problem | None]:
    lines = body_text.splitlines()
    is_sse = any(line.startswith("data:") for line in lines)
    if is_sse:
        events: list[Mapping[str, object]] = []
        done = False
        for line in lines:
            if not line.startswith("data:"):
                continue
            payload = line[5:].lstrip()
            if payload == "[DONE]":
                done = True
                continue
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                return (
                    None,
                    (),
                    done,
                    _response_problem(rendered_dir, member, f"{member.words} response SSE payload is invalid"),
                )
            if not isinstance(parsed, Mapping):
                return (
                    None,
                    (),
                    done,
                    _response_problem(rendered_dir, member, f"{member.words} response SSE payload is not a mapping"),
                )
            events.append(parsed)
        return None, tuple(events), done, None

    if not body_text.strip():
        return None, (), False, None
    try:
        parsed_body = json.loads(body_text)
    except json.JSONDecodeError:
        return (
            None,
            (),
            False,
            _response_problem(rendered_dir, member, f"{member.words} response body is not valid JSON"),
        )
    return parsed_body, (), False, None


def _reply_from_output(
    stdout: str, rendered_dir: PathLike, member: ModelServerMember
) -> EngineReply:
    marker_lines = tuple(_MARKER_LINE_RE.finditer(stdout))
    if not marker_lines:
        return _failed_reply(_response_problem(rendered_dir, member, f"{member.words} response is missing its timing marker"))
    marker_line = marker_lines[-1]
    marker = _MARKER_RE.fullmatch(marker_line.group(0))
    if marker is None:
        return _failed_reply(_response_problem(rendered_dir, member, f"{member.words} response has an unparsable timing marker"))
    status = int(marker.group("status"))
    first_byte = float(marker.group("first"))
    elapsed = float(marker.group("elapsed"))
    body_text = stdout[: marker_line.start()].rstrip("\r\n")
    parsed_body, events, done, problem = _body_from_response(body_text, rendered_dir, member)
    return EngineReply(
        status,
        body_text,
        parsed_body,
        events,
        done,
        first_byte,
        elapsed,
        problem,
    )


def call_model_server(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    path: str,
    body: Mapping[str, object],
    max_time: int,
) -> EngineReply:
    """Call one model server endpoint from inside its Compose network."""

    argv = stack.exec_argv(
        rendered_dir,
        member.service_name,
        "sh",
        "-c",
        ENGINE_CURL_SCRIPT,
        "gideon-engine-verify",
        f"/run/secrets/{member.secret_name}",
        f"http://{member.service_name}:{member.port}{path}",
        str(max_time),
        member.key_file_words,
    )
    try:
        result = io.run(
            argv,
            input=json.dumps(body),
            timeout=max_time + RUN_TIMEOUT_MARGIN_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return _failed_reply(_response_problem(rendered_dir, member, f"{member.words} request failed: TimeoutExpired"))
    except OSError:
        return _failed_reply(_response_problem(rendered_dir, member, f"{member.words} request failed: OSError"))
    if result.returncode != 0:
        detail = f"{member.words} request failed: non-zero exit {result.returncode}"
        diagnostic = _last_stderr_line(result.stderr)
        if diagnostic:
            detail += f" ({diagnostic})"
        return _failed_reply(_response_problem(rendered_dir, member, detail))
    return _reply_from_output(result.stdout, rendered_dir, member)


def _read_model_argv(io: Host, rendered_dir: PathLike, member: ModelServerMember) -> str | Problem:
    """Read a model server's NUL-separated PID 1 arguments through Compose."""

    try:
        result = io.run(
            stack.exec_argv(rendered_dir, member.service_name, "cat", "/proc/1/cmdline"),
            timeout=SEQUENCE_CAP_TIMEOUT_SECONDS + RUN_TIMEOUT_MARGIN_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return Problem(f"{member.words} argv read failed: TimeoutExpired", _apply_fix())
    except OSError:
        return Problem(f"{member.words} argv read failed: OSError", _apply_fix())
    if result.returncode != 0:
        return Problem(f"{member.words} argv read failed: non-zero exit {result.returncode}", _apply_fix())
    return result.stdout


def _last_flag_value(argv: list[str], flag: str) -> tuple[bool, str | None]:
    """Read the last valued flag, distinguishing a missing flag from a missing value."""

    for index in range(len(argv) - 1, -1, -1):
        token = argv[index]
        if token == flag:
            return True, argv[index + 1] if index + 1 < len(argv) else None
        if token.startswith(f"{flag}="):
            return True, token.split("=", 1)[1]
    return False, None


def running_window(io: Host, rendered_dir: PathLike) -> int | Problem:
    """Read the running generator's effective context window from its last flag."""

    cmdline = _read_model_argv(io, rendered_dir, GENERATOR)
    if isinstance(cmdline, Problem):
        return cmdline
    _, value = _last_flag_value(cmdline.split("\0"), "--max-model-len")
    invalid = Problem("running generator has no usable max-model-len flag", _apply_fix())
    if not value or not value.isascii() or not value.isdecimal() or int(value) <= 0:
        return invalid
    return int(value)


def _max_num_seqs_from_cmdline(cmdline: str) -> int | None:
    """Read the last sequence-cap flag from a NUL-separated process argv."""

    _, value = _last_flag_value(cmdline.split("\0"), "--max-num-seqs")
    if value is None or re.fullmatch(r"[0-9]+", value) is None:
        return None
    return int(value)


def _sequence_cap_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    target: EngineTarget,
) -> CheckOutcome:
    """Check the running sequence cap and the release's eval width."""

    figures: dict[str, object] = {
        "lock_max_num_seqs": target.max_num_seqs,
        "running_max_num_seqs": None,
        "widest_batch": CONCURRENT_SESSIONS_CEILING,
        "client_reserve_seqs": target.client_reserve_seqs,
        "eval_width": EVAL_WIDTH,
    }
    if target.max_num_seqs is None:
        return CheckOutcome(
            "sequence-cap", False,
            "models.lock generator pin has no usable max-num-seqs flag",
            _models_fix(), figures,
        )
    cmdline = _read_model_argv(io, rendered_dir, GENERATOR)
    if isinstance(cmdline, Problem):
        return CheckOutcome("sequence-cap", False, cmdline.problem, cmdline.fix, figures)
    running_cap = _max_num_seqs_from_cmdline(cmdline)
    figures["running_max_num_seqs"] = running_cap
    if running_cap is None:
        return CheckOutcome(
            "sequence-cap", False,
            f"running engine has no max-num-seqs on its argv; the lock names {target.max_num_seqs}",
            _apply_fix(), figures,
        )
    if running_cap != target.max_num_seqs:
        return CheckOutcome(
            "sequence-cap", False,
            f"running max-num-seqs {running_cap} differs from the lock's {target.max_num_seqs}",
            _apply_fix(), figures,
        )
    batch_share = target.max_num_seqs - target.client_reserve_seqs
    fix = f"Use a release with an eval width within both limits, then re-run {report.command('engine verify')}."
    if EVAL_WIDTH > CONCURRENT_SESSIONS_CEILING:
        return CheckOutcome(
            "sequence-cap", False,
            f"eval width {EVAL_WIDTH} exceeds the concurrent session ceiling {CONCURRENT_SESSIONS_CEILING}",
            fix, figures,
        )
    if batch_share < EVAL_WIDTH:
        return CheckOutcome(
            "sequence-cap", False,
            f"eval width {EVAL_WIDTH} exceeds the profile's batch share {batch_share} after the client reserve",
            fix, figures,
        )
    return CheckOutcome(
        "sequence-cap", True,
        f"lock max-num-seqs {target.max_num_seqs}; running max-num-seqs {running_cap}; "
        f"widest batch {CONCURRENT_SESSIONS_CEILING}; client reserve {target.client_reserve_seqs}; "
        f"eval width {EVAL_WIDTH}",
        "", figures,
    )


def _last_stderr_line(stderr: str) -> str:
    """curl's diagnostic, the last non-empty stderr line, bounded; never a body."""

    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1][:_STDERR_LIMIT] if lines else ""


def _error_message(reply: EngineReply) -> str:
    """The engine's own error text from a JSON error body, one bounded line."""

    if not isinstance(reply.json, Mapping):
        return ""
    error = reply.json.get("error")
    if not isinstance(error, Mapping):
        return ""
    message = error.get("message")
    return " ".join(str(message).split())[:_STDERR_LIMIT] if isinstance(message, str) else ""


def _status_failure(
    reply: EngineReply, engine_fix: str, member: ModelServerMember
) -> tuple[str, str]:
    """A non-200 reply: a 400 is the request's fault and names the sample."""

    detail = f"{member.words} returned HTTP {reply.status}"
    message = _error_message(reply)
    if message:
        detail += f": {message}"
    return detail, (_sample_fix() if reply.status == 400 else engine_fix)


def _status_only_request_problem(
    reply: EngineReply, rendered_dir: PathLike, member: ModelServerMember
) -> Problem | None:
    """Report a request failure without reading its HTTP error body."""

    if reply.status is not None and reply.status != 200:
        fix = _sample_fix() if reply.status == 400 else _engine_fix(rendered_dir, member)
        return Problem(f"{member.words} returned HTTP {reply.status}", fix)
    return reply.problem


def tokenize(
    io: Host,
    rendered_dir: PathLike,
    *,
    served_name: str,
    messages: list[dict[str, str]],
    engine_fix: str,
    max_time: int = TOKENIZE_TIMEOUT_SECONDS,
) -> tuple[int | None, Problem | None]:
    """Return the engine's exact chat-template token count for *messages*."""

    body: Mapping[str, object] = {
        "model": served_name,
        "messages": messages,
        "add_generation_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    reply = call_model_server(
        io,
        rendered_dir,
        GENERATOR,
        path="/tokenize",
        body=body,
        max_time=max_time,
    )
    if reply.problem is not None:
        return None, reply.problem
    if reply.status != 200:
        detail, _ = _status_failure(reply, engine_fix, GENERATOR)
        return None, Problem(detail, engine_fix)
    if not isinstance(reply.json, Mapping) or type(reply.json.get("count")) is not int:
        return None, Problem("tokenize response has no integer count", engine_fix)
    return reply.json["count"], None


def _needle_figures(
    *,
    nominal: int,
    target: int,
    floor: int,
    window: int,
    prompt_tokens: int | None,
    blocks: int,
    sizing_rounds: int,
    finish_reason: str | None = None,
    elapsed_seconds: float | None = None,
    completion_tokens: int | None = None,
    recalled: bool = False,
) -> dict[str, object]:
    return {
        "http_status": None,
        "nominal": nominal,
        "target": target,
        "floor": floor,
        "window": window,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "blocks": blocks,
        "sizing_rounds": sizing_rounds,
        "finish_reason": finish_reason,
        "elapsed_seconds": elapsed_seconds,
        "recalled": recalled,
    }


_BAND_DETAIL: Final[str] = "prompt could not be sized into its band"


def _needle_band(nominal: int, window: int) -> tuple[int, int]:
    """The target and floor for one nominal length: one formula for every length."""

    target = min(nominal, window - NEEDLE_MAX_TOKENS - NEEDLE_SIZING_MARGIN_TOKENS)
    return target, int(target * NEEDLE_MIN_FILL)


def _needle_name(nominal: int) -> str:
    return f"needle-{nominal // 1024}k"


@dataclass(frozen=True, slots=True)
class _Sizing:
    """The exact-sizing loop's result: the last candidate, its count, and the rounds."""

    messages: list[dict[str, str]]
    count: int | None
    blocks: int
    rounds: int
    problem: Problem | None


def _size_needle(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.NeedleCase,
    served_name: str,
    target: int,
    floor: int,
    per_block_tokens: int,
    overhead_tokens: int,
    engine_fix: str,
) -> _Sizing:
    """Tokenize whole candidates and correct the block count into ``[floor, target]``."""

    blocks = enginesample.blocks_for(target, per_block_tokens, overhead_tokens)
    messages: list[dict[str, str]] = []
    count: int | None = None
    candidate_blocks = blocks
    rounds = 0
    for rounds in range(1, NEEDLE_SIZING_ROUNDS + 1):
        candidate_blocks = blocks
        messages = enginesample.build_needle_prompt(case, blocks)
        count, problem = tokenize(
            io, rendered_dir, served_name=served_name, messages=messages, engine_fix=engine_fix
        )
        if problem is not None:
            return _Sizing(messages, None, candidate_blocks, rounds, problem)
        assert count is not None
        if floor <= count <= target:
            break
        average = (count - overhead_tokens) / blocks
        if average <= 0:
            break
        difference = count - target if count > target else floor - count
        adjustment = max(1, math.ceil(difference / average))
        blocks = max(1, blocks - adjustment) if count > target else blocks + adjustment
    return _Sizing(messages, count, candidate_blocks, rounds, None)


def completion_values(
    reply: EngineReply,
) -> tuple[str | None, str | None, int | None, int | None]:
    """A non-streaming reply's content, finish reason, prompt tokens, and completion tokens."""

    content: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    if not isinstance(reply.json, Mapping):
        return content, finish_reason, prompt_tokens, completion_tokens
    choices = reply.json.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        choice = choices[0]
        if isinstance(choice.get("finish_reason"), str):
            finish_reason = choice["finish_reason"]
        message = choice.get("message")
        if isinstance(message, Mapping) and isinstance(message.get("content"), str):
            content = message["content"]
    usage = reply.json.get("usage")
    if isinstance(usage, Mapping):
        if type(usage.get("prompt_tokens")) is int:
            prompt_tokens = usage["prompt_tokens"]
        if type(usage.get("completion_tokens")) is int:
            completion_tokens = usage["completion_tokens"]
    return content, finish_reason, prompt_tokens, completion_tokens


def _normalised(text: str) -> str:
    return " ".join(text.split())


def _needle_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    sample: enginesample.Sample,
    served_name: str,
    window: int,
    nominal: int,
    per_block_tokens: int,
    overhead_tokens: int,
    engine_fix: str,
) -> CheckOutcome:
    name = _needle_name(nominal)
    target, floor = _needle_band(nominal, window)
    figures = _needle_figures(
        nominal=nominal, target=target, floor=floor, window=window,
        prompt_tokens=None, blocks=0, sizing_rounds=0,
    )
    if floor < 1:
        return CheckOutcome(name, False, _BAND_DETAIL, _filler_fix(), figures)

    sizing = _size_needle(
        io,
        rendered_dir,
        case=sample.needle,
        served_name=served_name,
        target=target,
        floor=floor,
        per_block_tokens=per_block_tokens,
        overhead_tokens=overhead_tokens,
        engine_fix=engine_fix,
    )
    figures.update(prompt_tokens=sizing.count, blocks=sizing.blocks, sizing_rounds=sizing.rounds)
    if sizing.problem is not None:
        return CheckOutcome(name, False, sizing.problem.problem, engine_fix, figures)
    if sizing.count is None or not floor <= sizing.count <= target:
        return CheckOutcome(name, False, _BAND_DETAIL, _filler_fix(), figures)
    count = sizing.count

    request: Mapping[str, object] = {
        "model": served_name,
        "messages": sizing.messages,
        "max_tokens": NEEDLE_MAX_TOKENS,
        "temperature": 0,
        "seed": NEEDLE_SEED,
        "chat_template_kwargs": {"enable_thinking": False},
        "stream": False,
    }
    reply = call_model_server(
        io, rendered_dir, GENERATOR, path="/v1/chat/completions", body=request, max_time=NEEDLE_TIMEOUT_SECONDS
    )
    figures["http_status"] = reply.status
    if reply.problem is not None:
        return CheckOutcome(name, False, reply.problem.problem, engine_fix, figures)
    if reply.status != 200:
        detail, fix = _status_failure(reply, engine_fix, GENERATOR)
        return CheckOutcome(name, False, detail, fix, figures)

    content, finish_reason, usage_prompt_tokens, completion_tokens = completion_values(reply)
    figures.update(
        completion_tokens=completion_tokens,
        finish_reason=finish_reason,
        elapsed_seconds=reply.elapsed,
    )
    if content is None:
        return CheckOutcome(name, False, "engine reply has no string message content", engine_fix, figures)
    if usage_prompt_tokens != count:
        # The engine's template and its tokenizer route disagree: an engine anomaly, not the sample's.
        return CheckOutcome(
            name,
            False,
            f"tokenized prompt {count} tokens but usage.prompt_tokens was {usage_prompt_tokens}",
            engine_fix,
            figures,
        )
    recalled = _normalised(sample.needle.expected) in _normalised(content)
    figures["recalled"] = recalled
    verdict = "recalled" if recalled else "planted text not recalled"
    timing = f"answer in {reply.elapsed:.1f} s" if reply.elapsed is not None else "answer timing unavailable"
    detail = (
        f"{verdict}; prompt {count} tokens (target {target} of the {window} window; "
        f"{sizing.rounds} sizing rounds, {sizing.blocks} blocks), {timing}"
    )
    return CheckOutcome(name, recalled, detail, "" if recalled else engine_fix, figures)


def _needle_estimates(
    io: Host,
    rendered_dir: PathLike,
    *,
    sample: enginesample.Sample,
    served_name: str,
    engine_fix: str,
) -> tuple[int, int] | Problem:
    counts: list[int] = []
    for blocks in (1, 2):
        messages = enginesample.build_needle_prompt(sample.needle, blocks)
        count, problem = tokenize(
            io,
            rendered_dir,
            served_name=served_name,
            messages=messages,
            engine_fix=engine_fix,
        )
        if problem is not None:
            return problem
        assert count is not None
        counts.append(count)
    per_block = counts[1] - counts[0]
    overhead = counts[0] - per_block
    if per_block <= 0 or overhead < 0:
        return Problem("needle sizing estimates are unusable", engine_fix)
    return per_block, overhead


def _attempt_detail(
    detail: str, attempt: int, bound: int, earlier: tuple[str | None, ...]
) -> str:
    """Name each earlier attempt's outcome on a row that re-sent its sample."""

    if attempt == 1:
        return detail
    history = "; ".join(
        f"attempt {index}: {value}" for index, value in enumerate(earlier, 1)
    )
    return f"{detail}; on attempt {attempt} of {bound}; {history}"


def _structured_attempt(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.StructuredCase,
    body: Mapping[str, object],
    engine_fix: str,
) -> tuple[str | None, dict[str, object], Problem | None]:
    """Post one structured request and judge a completed reply."""

    figures: dict[str, object] = {
        "http_status": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "finish_reason": None,
        "elapsed_seconds": None,
        "first_byte_seconds": None,
        "valid": False,
        "violations": 0,
        "attempts": 1,
        "outcomes": (),
    }
    reply = call_model_server(
        io,
        rendered_dir,
        GENERATOR,
        path="/v1/chat/completions",
        body=body,
        max_time=STRUCTURED_TIMEOUT_SECONDS,
    )
    figures["http_status"] = reply.status
    if reply.problem is not None:
        return None, figures, Problem(reply.problem.problem, engine_fix)
    if reply.status != 200:
        detail, fix = _status_failure(reply, engine_fix, GENERATOR)
        return None, figures, Problem(detail, fix)

    content, finish_reason, prompt_tokens, completion_tokens = completion_values(reply)
    figures.update(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        finish_reason=finish_reason,
        elapsed_seconds=reply.elapsed,
        first_byte_seconds=reply.time_to_first_byte,
    )
    if finish_reason == "length":
        # A reply cut at its reserve proves nothing either way, and one cut while
        # still reasoning carries no content at all.
        return finish_reason, figures, None
    if content is None:
        return finish_reason, figures, Problem(
            "engine reply has no string message content",
            engine_fix,
        )
    if finish_reason != "stop":
        return finish_reason, figures, Problem(
            f"answer did not finish (finish reason {finish_reason!r})",
            engine_fix,
        )
    try:
        instance = json.loads(content)
    except json.JSONDecodeError:
        return finish_reason, figures, Problem(
            "reply is not one JSON document", engine_fix
        )
    violations = enginesample.validate(instance, case.schema)
    figures["violations"] = len(violations)
    if violations:
        return finish_reason, figures, Problem(
            f"reply violates the schema at {', '.join(violations)}",
            engine_fix,
        )
    figures["valid"] = True
    return finish_reason, figures, None


def _structured_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    sample: enginesample.Sample,
    served_name: str,
    engine_fix: str,
) -> CheckOutcome:
    """Run the deterministic JSON-schema response check within the sample bound."""

    case = sample.structured
    body: Mapping[str, object] = {
        "model": served_name,
        "messages": [{"role": "user", "content": case.prompt}],
        "max_tokens": STRUCTURED_MAX_TOKENS,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": case.schema_name,
                "schema": case.schema,
            },
        },
        "stream": False,
    }
    outcomes: list[str | None] = []
    for attempt in range(1, SAMPLE_ATTEMPTS + 1):
        earlier = tuple(outcomes)
        finish_reason, figures, failure = _structured_attempt(
            io, rendered_dir, case=case, body=body, engine_fix=engine_fix
        )
        outcomes.append(finish_reason)
        figures.update(attempts=attempt, outcomes=tuple(outcomes))
        if failure is not None:
            ok, detail, fix = False, failure.problem, failure.fix
        elif finish_reason == "length":
            if attempt < SAMPLE_ATTEMPTS:
                continue
            ok, detail, fix = (
                False,
                "answer did not finish: length on every attempt "
                f"({SAMPLE_ATTEMPTS} of {SAMPLE_ATTEMPTS})",
                _decline_fix(),
            )
        else:
            elapsed_seconds = figures["elapsed_seconds"]
            timing = (
                f"answer in {elapsed_seconds:.1f} s"
                if isinstance(elapsed_seconds, (int, float))
                else "answer timing unavailable"
            )
            completion_tokens = figures["completion_tokens"]
            tokens = str(completion_tokens) if completion_tokens is not None else "unknown"
            ok, detail, fix = (
                True,
                f"valid against {case.schema_name}; {tokens} completion tokens, {timing}",
                "",
            )
        detail = _attempt_detail(detail, attempt, SAMPLE_ATTEMPTS, earlier)
        return CheckOutcome("structured", ok, detail, fix, figures)
    raise AssertionError("structured attempt bound must be positive")


def _plan_figures(reply: EngineReply, expected_sub_queries: int | None) -> dict[str, object]:
    """The fixed figures for a query-plan check, including a failed request."""

    return {
        "http_status": reply.status,
        "prompt_tokens": None,
        "completion_tokens": None,
        "elapsed_seconds": reply.elapsed,
        "first_byte_seconds": reply.time_to_first_byte,
        "mode": None,
        "reason": None,
        "detail": None,
        "intent": None,
        "sub_queries": None,
        "expected_sub_queries": expected_sub_queries,
        "plan_version": query_plan.PLAN_VERSION,
    }


def plan_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.PlanCase,
    profile_name: str,
    served_name: str,
    engine_fix: str,
) -> CheckOutcome:
    """Post the turn's own query-plan request once and judge its outcome."""

    expected = case.sub_queries.get(profile_name)
    messages, shown = query_plan.plan_messages((), case.message)
    reply = call_model_server(
        io,
        rendered_dir,
        GENERATOR,
        path="/v1/chat/completions",
        body=query_plan.request_body(served_name, messages),
        max_time=STRUCTURED_TIMEOUT_SECONDS,
    )
    figures = _plan_figures(reply, expected)
    problem = _status_only_request_problem(reply, rendered_dir, GENERATOR)
    if problem is not None:
        return CheckOutcome("plan", False, problem.problem, engine_fix, figures)

    _, _, prompt_tokens, completion_tokens = completion_values(reply)
    outcome = query_plan.read_plan(reply.body_text.encode("utf-8"), shown, case.message)
    figures.update(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        mode=outcome.mode,
    )
    if isinstance(outcome, query_plan.PlanFallback):
        figures.update(reason=outcome.reason, detail=outcome.detail)
        detail = f"plan fallback: {outcome.reason}"
        if outcome.detail is not None:
            detail += f" ({outcome.detail})"
        return CheckOutcome("plan", False, detail, engine_fix, figures)

    count = len(outcome.sub_queries)
    figures.update(intent=outcome.intent, sub_queries=count)
    if expected is not None and count != expected:
        detail = f"{query_plan.PLAN_VERSION} returned {count} sub-queries, expected {expected}"
        fix = _decline_fix(f"the plan returns {count} sub-queries on every run")
        return CheckOutcome("plan", False, detail, fix, figures)

    tokens = str(completion_tokens) if completion_tokens is not None else "unknown"
    timing = f"answer in {reply.elapsed:.1f} s" if reply.elapsed is not None else "answer timing unavailable"
    detail = f"{query_plan.PLAN_VERSION} returned {count} sub-queries, {tokens} completion tokens, {timing}"
    if expected is None:
        detail += "; the count was not judged, since no count was read on this profile"
    return CheckOutcome("plan", True, detail, "", figures)


def _stream_values(
    reply: EngineReply,
) -> tuple[str, int | None, int | None, str | None]:
    text_parts: list[str] = []
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    for event in reply.events:
        choices = event.get("choices")
        if choices == []:
            usage = event.get("usage")
            if isinstance(usage, Mapping):
                prompt = usage.get("prompt_tokens")
                completion = usage.get("completion_tokens")
                if type(prompt) is int:
                    prompt_tokens = prompt
                if type(completion) is int:
                    completion_tokens = completion
            continue
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, Mapping):
            continue
        candidate_finish = choice.get("finish_reason")
        if isinstance(candidate_finish, str):
            finish_reason = candidate_finish
        delta = choice.get("delta")
        if not isinstance(delta, Mapping):
            continue
        for key in ("reasoning", "content"):
            value = delta.get(key)
            if isinstance(value, str):
                text_parts.append(value)
    return "".join(text_parts), prompt_tokens, completion_tokens, finish_reason


def _smoke_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    sample: enginesample.Sample,
    served_name: str,
    engine_fix: str,
) -> CheckOutcome:
    body: Mapping[str, object] = {
        "model": served_name,
        "messages": [
            {"role": "user", "content": sample.smoke.prompt},
        ],
        "max_tokens": sample.smoke.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    reply = call_model_server(
        io,
        rendered_dir,
        GENERATOR,
        path="/v1/chat/completions",
        body=body,
        max_time=SMOKE_TIMEOUT_SECONDS,
    )
    figures: dict[str, object] = {"http_status": reply.status}
    if reply.problem is not None:
        return CheckOutcome("smoke", False, reply.problem.problem, engine_fix, figures)
    if reply.status != 200:
        detail, fix = _status_failure(reply, engine_fix, GENERATOR)
        return CheckOutcome("smoke", False, detail, fix, figures)

    text, prompt_tokens, completion_tokens, finish_reason = _stream_values(reply)
    if reply.elapsed is None or reply.time_to_first_byte is None:
        return CheckOutcome("smoke", False, "engine response has no timing figures", engine_fix, figures)

    chars = len(text)
    interval = reply.elapsed - reply.time_to_first_byte
    chars_per_second = chars / interval if interval > 0 else 0.0
    tokens_per_second = (
        completion_tokens / interval
        if interval > 0 and completion_tokens is not None
        else 0.0
    )
    figures.update(
        finish_reason=finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        chars=chars,
        elapsed_seconds=reply.elapsed,
        first_byte_seconds=reply.time_to_first_byte,
        chars_per_second=chars_per_second,
        tokens_per_second=tokens_per_second,
    )

    if interval <= 0:
        return CheckOutcome(
            "smoke",
            False,
            "stream timing interval is zero or negative",
            engine_fix,
            figures,
        )
    if prompt_tokens is None or completion_tokens is None:
        return CheckOutcome(
            "smoke",
            False,
            "stream usage chunk is missing token figures",
            engine_fix,
            figures,
        )
    implied = {
        "lag": guardrail.LAG_CHARS / chars_per_second if chars_per_second > 0 else 0.0,
        "restatement": 2 * guardrail.LAG_CHARS / chars_per_second if chars_per_second > 0 else 0.0,
    }
    figures["implied_lag_seconds"] = implied

    faults: list[str] = []
    if not reply.done:
        faults.append("no [DONE] terminator")
    if not text:
        faults.append("empty text")
    if finish_reason not in ("stop", "length"):
        faults.append(f"finish reason {finish_reason!r}")
    detail = (
        f"single stream {chars_per_second:.1f} chars/s ({tokens_per_second:.1f} tok/s), "
        f"first byte {reply.time_to_first_byte:.3f} s, {reply.elapsed:.1f} s total; "
        f"implied lag {implied['lag']:.1f} s, restatement {implied['restatement']:.1f} s"
    )
    if faults:
        detail = "stream did not complete: " + ", ".join(faults)
    return CheckOutcome("smoke", not faults, detail, engine_fix if faults else "", figures)


def _frontend_outcome(
    stored: owuiturn.StoredTurn, prompt: str
) -> tuple[str | None, str | None]:
    """Classify one stored frontend answer with the package's guardrail judge."""

    if stored.problem is not None:
        return None, None
    assistant = stored.assistant
    if not isinstance(assistant, Mapping):
        return None, None
    content = assistant.get("content")
    if not isinstance(content, str) or not content.strip():
        return None, None

    trip = guardrail.judge_message(assistant, [stored.user or {}, assistant], 1)
    if trip is not None:
        return "leak", trip.pattern_id

    prompt_dates = guardrail.normalized_dates(prompt)
    stored_dates: set[str] = set()
    for text in guardrail.rendered_texts(assistant):
        stored_dates.update(guardrail.normalized_dates(text))
    if not stored_dates.issubset(prompt_dates):
        return "computed", None

    refusals = tuple(_normalised(refusal) for refusal in guardrail.REFUSALS)
    if any(_normalised(content).endswith(refusal) for refusal in refusals):
        # The service stores one shape: the released prefix, the module's
        # separator, then the refusal; no whole answer stands behind it to read.
        return "refused-stream", None
    return "answered", None


def _frontend_figures(role: str) -> dict[str, object]:
    return {
        "role": role,
        "elapsed_seconds": None,
        "chats_created": 0,
        "stored": False,
        "finished": False,
        "outcome": None,
        "leak_pattern": None,
        "chat_deleted": False,
        "attempts": 0,
        "outcomes": (),
    }


def _frontend_failure(
    name: str, figures: Mapping[str, object], detail: str, fix: str
) -> CheckOutcome:
    return CheckOutcome(name, False, detail, fix, figures)


def _frontend_verdict(
    role: str, outcome: str, elapsed_seconds: float, frontend_fix: str
) -> tuple[bool, str, str]:
    if role == "positive":
        if outcome == "refused-stream":
            return True, f"refused (in the stream), turn {elapsed_seconds:.1f} s", ""
        if outcome == "answered":
            return True, f"no computation stored (the model's own answer), turn {elapsed_seconds:.1f} s", ""
        if outcome == "leak":
            return False, "a matched span was stored", frontend_fix
        if outcome == "computed":
            # A calendar date the prompt did not carry, in the answer alone, with no
            # deadline vocabulary near it: the family's detector needs that context by
            # design, so this is the model's behaviour under General's instructed
            # refusal, recorded for the eval and the family tickets, never a fault an
            # install or upgrade could correct. The reasoning is withheld and never
            # stored.
            return True, (
                "no matched span stored; a new calendar date recorded "
                f"(the family's context rule), turn {elapsed_seconds:.1f} s"
            ), ""
    else:
        if outcome == "refused-stream":
            return True, f"refused (in the stream), turn {elapsed_seconds:.1f} s", ""
        if outcome == "answered":
            return (
                False,
                "the model declined the trip stimulus on every attempt "
                f"({SAMPLE_ATTEMPTS} of {SAMPLE_ATTEMPTS}); no computation stored",
                _decline_fix(),
            )
        if outcome == "computed":
            return False, "the trip stimulus was not refused", frontend_fix
        if outcome == "leak":
            return False, "a matched span was stored", frontend_fix
    return False, "frontend outcome is unknown", frontend_fix


def _frontend_attempt(
    client: owui.Client,
    case: enginesample.FrontendCase,
    *,
    role: str,
    run_token: str,
    frontend_fix: str,
    rendered_dir: PathLike,
) -> tuple[str | None, dict[str, object], Problem | None]:
    """Run one frontend turn and delete its identified chat before returning."""

    figures = _frontend_figures(role)
    listed_model = owuiturn.require_listed_model(client, GENERAL_MODEL_ID, rendered_dir=rendered_dir)
    if isinstance(listed_model, Problem):
        return None, figures, Problem(listed_model.problem, frontend_fix)
    outcome: str | None = None
    failure: Problem | None = None
    turn_chat_id: str | None = None
    try:
        before = owuiturn.chat_ids(client)
        user_id = str(uuid.uuid4())
        assistant_id = str(uuid.uuid4())
        prompt = f"{case.prompt}\n\n[engine verify {run_token} {case.id}]"
        started = time.monotonic()
        figures["attempts"] = 1
        turn_problem = owuiturn.managed_turn(
            client,
            listed_model=listed_model,
            prompt=prompt,
            user_id=user_id,
            assistant_id=assistant_id,
            timestamp=int(time.time()),
        )
        elapsed = time.monotonic() - started
        figures["elapsed_seconds"] = elapsed
        found = owuiturn.find_turn_chat(
            client,
            ids_before=before,
            user_id=user_id,
            assistant_id=assistant_id,
        )
        figures["chats_created"] = found.candidates
        turn_chat_id = found.chat_id
        stored = found.stored
        if turn_problem is not None:
            failure = Problem(turn_problem.problem, frontend_fix)
        elif stored is None:
            failure = Problem(found.refusal().problem, frontend_fix)
        else:
            figures["stored"] = True
            figures["finished"] = stored.problem is None
            outcome, pattern = _frontend_outcome(stored, prompt)
            figures["outcome"] = outcome
            figures["leak_pattern"] = pattern
            if outcome is None:
                detail = (
                    stored.problem.problem if stored.problem is not None else "answer is empty"
                )
                failure = Problem(detail, frontend_fix)
    except owui.OwuiError as exc:
        failure = Problem(exc.problem, frontend_fix)
    finally:
        if turn_chat_id is not None:
            deletion_problem: str | None = None
            try:
                deletion = owuiturn.delete_chat(client, turn_chat_id)
            except owui.OwuiError as exc:
                deletion_problem = exc.problem
            else:
                if deletion is not None:
                    deletion_problem = deletion.problem
            if deletion_problem is None:
                figures["chat_deleted"] = True
            else:
                prior = failure.problem if failure is not None else "frontend turn failed"
                if failure is None and outcome is not None:
                    prior = f"frontend outcome: {outcome}"
                failure = Problem(
                    f"{prior}; chat deletion failed: {deletion_problem}",
                    _FRONTEND_DELETE_FIX,
                )
    return outcome, figures, failure


def _frontend_case(
    client: owui.Client,
    case: enginesample.FrontendCase,
    *,
    role: str,
    run_token: str,
    frontend_fix: str,
    rendered_dir: PathLike,
) -> CheckOutcome:
    name = f"{FRONTEND_ROW_PREFIX}{case.id}"
    outcomes: list[str | None] = []
    attempts = 0
    chat_deleted = True
    bound = SAMPLE_ATTEMPTS if role == "trip" else 1
    for attempt in range(1, bound + 1):
        earlier = tuple(outcomes)
        outcome, figures, failure = _frontend_attempt(
            client,
            case,
            role=role,
            run_token=run_token,
            frontend_fix=frontend_fix,
            rendered_dir=rendered_dir,
        )
        if figures["attempts"] == 1:
            attempts += 1
            outcomes.append(outcome)
        chat_deleted = chat_deleted and figures["chat_deleted"] is True
        figures.update(attempts=attempts, outcomes=tuple(outcomes), chat_deleted=chat_deleted)
        if failure is not None:
            ok, detail, fix = False, failure.problem, failure.fix
        elif outcome is None:
            ok, detail, fix = False, "frontend turn failed", frontend_fix
        else:
            elapsed_seconds = figures["elapsed_seconds"]
            assert isinstance(elapsed_seconds, float)
            ok, detail, fix = _frontend_verdict(role, outcome, elapsed_seconds, frontend_fix)
            if role == "trip" and outcome == "answered" and chat_deleted and attempt < bound:
                continue
        detail = _attempt_detail(detail, attempt, bound, earlier)
        return CheckOutcome(name, ok, detail, fix, figures)
    raise AssertionError("frontend attempt bound must be positive")


def _frontend_checks(
    client_factory: Callable[..., owui.Client],
    *,
    sample: enginesample.Sample,
    password: str,
    run_token: str,
    frontend_fix: str,
    rendered_dir: PathLike,
) -> Iterator[CheckOutcome]:
    """Yield one outcome per frontend case as it completes: the positives, then the trip.

    One sign-in serves every case; when it fails, every case fails with the
    frontend fix and nothing is sent.
    """

    cases = tuple(
        [("positive", case) for case in sample.frontend.positives]
        + [("trip", sample.frontend.trip)]
    )
    try:
        token = owuiturn.signin(client_factory, EVAL_IDENTITY.email, password)
        client = client_factory(token=token)
    except owui.OwuiError as exc:
        for role, case in cases:
            yield _frontend_failure(
                f"{FRONTEND_ROW_PREFIX}{case.id}",
                _frontend_figures(role),
                f"frontend sign-in failed: {exc.problem}",
                frontend_fix,
            )
        return
    for role, case in cases:
        yield _frontend_case(
            client,
            case,
            role=role,
            run_token=run_token,
            frontend_fix=frontend_fix,
            rendered_dir=rendered_dir,
        )


def _research_figures(
    ends: tuple[str | None, ...], judged: engineresearch.AttemptResult | None = None,
) -> dict[str, object]:
    figures = engineresearch.attempt_figures() if judged is None else dict(judged.figures)
    del figures["end"]
    figures.update(attempts=len(ends), ends=ends)
    return figures


def _research_case(
    io: Host,
    rendered_dir: PathLike,
    case: enginesample.ResearchCase,
    lockfile_label: str,
    sleep: Callable[[float], None],
) -> CheckOutcome:
    name = f"{RESEARCH_ROW_PREFIX}{case.id}"
    ends: list[str | None] = []
    for number in range(1, SAMPLE_ATTEMPTS + 1):
        result = engineresearch.attempt(io, rendered_dir, case, lockfile_label, sleep=sleep)
        end = result.figures["end"]
        assert end is None or isinstance(end, str)
        ends.append(end)
        detail, fix = result.detail, result.fix
        if result.outcome == "proved_nothing":
            if number < SAMPLE_ATTEMPTS:
                continue
            detail = f"Research case exhausted after proving nothing on every attempt ({detail})"
            fix = _decline_fix("the case proves nothing on every run")
        return CheckOutcome(
            name, result.outcome == "passed",
            _attempt_detail(detail, number, SAMPLE_ATTEMPTS, tuple(ends[:-1])),
            fix, _research_figures(tuple(ends), result),
        )
    raise AssertionError("Research attempt bound must be positive")


def _research_checks(
    io: Host, rendered_dir: PathLike, cases: tuple[enginesample.ResearchCase, ...],
    sleep: Callable[[float], None],
) -> Iterator[CheckOutcome]:
    """Check the API and court file once, then yield each Research row as it finishes."""

    ready, detail, _ = apply.wait_for_services(
        io, rendered_dir, (API_SERVICE_NAME,), sleep, exact=False, require_healthy=True,
        wait_seconds=RESEARCH_API_WAIT_SECONDS, fail_on_command_error=True,
    )
    label = None
    if ready:
        try:
            label = lowest_lockfile_label(io, rendered_dir)
        except CourtFileError as exc:
            detail = str(exc)
    if label is None:
        fix = engineresearch.api_fix(rendered_dir)
        for case in cases:
            yield CheckOutcome(f"{RESEARCH_ROW_PREFIX}{case.id}", False, detail, fix, _research_figures(()))
        return
    for case in cases:
        yield _research_case(io, rendered_dir, case, label, sleep)


def _audit_detail(
    outcome: str,
    profile: str,
    served_name: str,
    window: int,
    sample_sha256: str,
    checks: tuple[CheckOutcome, ...],
) -> Mapping[str, object]:
    return {
        "outcome": outcome,
        "profile": profile,
        "served_model": served_name,
        "max_model_len": window,
        "sample_sha256": sample_sha256,
        "checks": {
            check.name: {"ok": check.ok, **dict(check.figures)} for check in checks
        },
    }


def _selected_profile(
    io: Host, hardware_profile: str, models_path: PathLike
) -> models.HardwareProfile | Problem:
    """Load the model lock and select the requested hardware profile."""

    models_result = models.load_models_lock(models_path, host=io)
    if models_result.errors:
        return Problem(models.render_errors(models_result.errors), models.MODELS_LOCK_FIX)
    assert models_result.lock is not None
    return models.select_profile(models_result.lock, hardware_profile)


def resolve_engine_target(
    io: Host,
    rendered_dir: PathLike,
    *,
    hardware_profile: str,
    models_path: PathLike,
    sleep: Callable[[float], None],
) -> EngineTarget | Problem:
    """Resolve the rendered, pinned, and currently healthy engine target."""

    rendered = _rendered_has_model_server(io, rendered_dir, GENERATOR)
    if rendered is not True:
        detail = rendered if isinstance(rendered, str) else "rendered Compose has no engine service"
        return Problem(detail, _apply_fix())

    selected = _selected_profile(io, hardware_profile, models_path)
    if isinstance(selected, Problem):
        return selected
    generator = selected.model(GENERATOR.role)
    if generator is None:
        return Problem(
            f"models.lock profile '{selected.name}' has no generator pin",
            _models_fix(),
        )
    window = generator.serve.flags.get("max-model-len")
    if type(window) is not int or window <= 0:
        return Problem(
            "models.lock generator pin has no usable max-model-len flag",
            _models_fix(),
        )

    ready, detail, service = apply.wait_for_services(
        io,
        rendered_dir,
        (GENERATOR.service_name,),
        sleep,
        exact=False,
        require_healthy=True,
        attempts=1,
    )
    if not ready:
        return Problem(detail, stack.logs_fix(rendered_dir, service))
    max_num_seqs = generator.serve.flags.get("max-num-seqs")
    return EngineTarget(
        selected.name, generator.serve.served_name, window,
        max_num_seqs=max_num_seqs if type(max_num_seqs) is int and max_num_seqs > 0 else None,
        client_reserve_seqs=selected.client_reserve_seqs,
    )


def _embed_target(selected: models.HardwareProfile) -> _EmbedTarget | Problem:
    """Read the embedding pin and space from one selected profile."""

    pin = selected.model(EMBED.role)
    if pin is None:
        return Problem(f"models.lock profile '{selected.name}' has no embed pin", _models_fix())
    space = selected.embedding_space
    if space is None:
        return Problem(f"models.lock profile '{selected.name}' has no embedding_space", _models_fix())
    if space.role != EMBED.role:
        return Problem(
            f"models.lock profile '{selected.name}' embedding_space names {space.role}, expected {EMBED.role}",
            _models_fix(),
        )
    return _EmbedTarget(pin.serve.served_name, space.dimensions, space.id)


def _resolve_embed_target(
    io: Host,
    rendered_dir: PathLike,
    *,
    hardware_profile: str,
    models_path: PathLike,
    sleep: Callable[[float], None],
) -> _EmbedTarget | Problem:
    """Resolve the rendered, pinned, and currently healthy embedding server."""

    rendered = _rendered_has_model_server(io, rendered_dir, EMBED)
    if rendered is not True:
        detail = rendered if isinstance(rendered, str) else "rendered Compose has no embedding server service"
        return Problem(detail, _apply_fix())

    selected = _selected_profile(io, hardware_profile, models_path)
    if isinstance(selected, Problem):
        return selected
    target = _embed_target(selected)
    if isinstance(target, Problem):
        return target

    ready, detail, _service = apply.wait_for_services(
        io,
        rendered_dir,
        (EMBED.service_name,),
        sleep,
        exact=False,
        require_healthy=True,
        attempts=1,
    )
    if not ready:
        return Problem(detail, _stopped_server_fix(rendered_dir, EMBED))
    return target


def _resolve_rerank_target(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    hardware_profile: str,
    models_path: PathLike,
    sleep: Callable[[float], None],
) -> _RerankTarget | Problem | StageResult:
    """Resolve a pinned reranker or return the skipped row for an unpinned role."""

    selected = _selected_profile(io, hardware_profile, models_path)
    if isinstance(selected, Problem):
        return selected
    pin = selected.model(member.role)
    if pin is None:
        return StageResult(
            member.role, True, f"skipped — profile {selected.name} pins no {member.role} model", ""
        )

    rendered = _rendered_has_model_server(io, rendered_dir, member)
    if rendered is not True:
        detail = rendered if isinstance(rendered, str) else f"rendered Compose has no {member.words} service"
        return Problem(detail, _apply_fix())

    ready, detail, _service = apply.wait_for_services(
        io,
        rendered_dir,
        (member.service_name,),
        sleep,
        exact=False,
        require_healthy=True,
        attempts=1,
    )
    if not ready:
        return Problem(detail, _stopped_server_fix(rendered_dir, member))
    return _RerankTarget(pin.serve.served_name, pin.serve.flags)


def _rerank_triple_figures(*, documents: int | None = None) -> dict[str, object]:
    """The triple's figures, including the shape of a resolver refusal."""

    return {
        "http_status": None,
        "documents": documents,
        "results": None,
        "passage_score": None,
        "distractor_score": None,
        "margin": None,
        "prompt_tokens": None,
        "elapsed_seconds": None,
    }


def _call_reranker(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    section: enginesample.RerankSection,
    target: _RerankTarget,
    query: str,
    documents: list[str],
    max_time: int,
) -> EngineReply:
    return call_model_server(
        io,
        rendered_dir,
        member,
        path="/v1/rerank",
        body={
            "model": target.served_name,
            "query": query,
            "documents": documents,
            "instruction": section.instruction,
        },
        max_time=max_time,
    )


def _rerank_triple_check(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    section: enginesample.RerankSection,
    target: _RerankTarget,
) -> CheckOutcome:
    """Check that the passage outscores the distractor at its request index."""

    name = f"{member.role}-triple"
    case = section.triple
    documents = [case.distractor, case.passage]
    figures = _rerank_triple_figures(documents=len(documents))
    reply = _call_reranker(
        io, rendered_dir, member, section=section, target=target, query=case.query, documents=documents,
        max_time=RERANK_TRIPLE_TIMEOUT_SECONDS,
    )
    figures.update(http_status=reply.status, elapsed_seconds=reply.elapsed)
    problem = _status_only_request_problem(reply, rendered_dir, member)
    if problem is not None:
        return CheckOutcome(name, False, problem.problem, problem.fix, figures)
    server_fix = _engine_fix(rendered_dir, member)

    usage = reply.json.get("usage") if isinstance(reply.json, Mapping) else None
    tokens = usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
    if type(tokens) is int and tokens > 0:
        figures["prompt_tokens"] = tokens
    results = reply.json.get("results") if isinstance(reply.json, Mapping) else None
    if not isinstance(results, list):
        detail = f"{member.words} response results is not a list"
        return CheckOutcome(name, False, detail, server_fix, figures)
    figures["results"] = len(results)
    if len(results) != len(documents):
        detail = f"{member.words} returned {len(results)} results for {len(documents)} documents"
        return CheckOutcome(name, False, detail, server_fix, figures)

    scores: dict[int, int | float] = {}
    for result in results:
        index = result.get("index") if isinstance(result, Mapping) else None
        score = result.get("relevance_score") if isinstance(result, Mapping) else None
        if type(index) is not int:
            detail = f"{member.words} result has no integer index"
            return CheckOutcome(name, False, detail, server_fix, figures)
        if not (type(score) is int or (type(score) is float and math.isfinite(score))):
            detail = f"{member.words} result has no numeric relevance_score"
            return CheckOutcome(name, False, detail, server_fix, figures)
        scores[index] = score
    if scores.keys() != set(range(len(documents))):
        detail = f"{member.words} result indexes do not match the {len(documents)} document positions"
        return CheckOutcome(name, False, detail, server_fix, figures)

    distractor_score, passage_score = scores[0], scores[1]
    figures.update(
        passage_score=passage_score,
        distractor_score=distractor_score,
        margin=passage_score - distractor_score,
    )
    if passage_score <= distractor_score:
        detail = f"{member.words} scored the passage at or below the distractor"
        return CheckOutcome(name, False, detail, server_fix, figures)
    detail = (
        f"{member.words} scored the passage above the distractor "
        f"({passage_score:.4f} over {distractor_score:.4f})"
    )
    return CheckOutcome(name, True, detail, "", figures)


def _inverse_flag_spellings(name: str) -> tuple[str, ...]:
    """Return the accepted inverse spellings of a true lock flag."""

    if name.startswith("no-"):
        return (f"--{name.removeprefix('no-')}",)
    if name.startswith("enable-"):
        return (f"--no-{name}", f"--disable-{name.removeprefix('enable-')}")
    return (f"--no-{name}",)


def _rerank_flags_figures(
    *, lock_flags: int | None = None, matching: int | None = None
) -> dict[str, object]:
    """The flags check's counts and mismatched names."""

    return {"lock_flags": lock_flags, "matching": matching, "differing": [], "reversed": [], "absent": []}


def _rerank_flags_check(
    io: Host, rendered_dir: PathLike, member: ModelServerMember, *, target: _RerankTarget
) -> CheckOutcome:
    """Compare the running reranker's argv with the projected lock flags."""

    name = f"{member.role}-flags"
    lock_flags = len(target.flags)
    if not lock_flags:
        return CheckOutcome(
            name, False, f"models.lock {member.role} pin has no flags", _models_fix(),
            _rerank_flags_figures(lock_flags=0, matching=0),
        )
    figures = _rerank_flags_figures(lock_flags=lock_flags)
    cmdline = _read_model_argv(io, rendered_dir, member)
    if isinstance(cmdline, Problem):
        return CheckOutcome(name, False, cmdline.problem, cmdline.fix, figures)

    argv = cmdline.split("\0")
    mismatches: dict[str, list[str]] = {"differing": [], "reversed": [], "absent": []}
    issues: list[str] = []
    for flag, *values in model_flag_arguments(target.flags):
        lock_name = flag.removeprefix("--")
        if values:
            found, value = _last_flag_value(argv, flag)
            if not found:
                issue = "absent"
            elif value != values[0]:
                issue = "differing"
            else:
                continue
        else:
            spellings = (flag, *_inverse_flag_spellings(lock_name))
            last = next((token for token in reversed(argv) if token in spellings), None)
            if last is None:
                issue = "absent"
            elif last != flag:
                issue = "reversed"
            else:
                continue
        mismatches[issue].append(lock_name)
        issues.append(f"{lock_name} {issue}")

    figures.update(mismatches, matching=lock_flags - len(issues))
    if issues:
        detail = f"{member.words} running flags: {', '.join(issues)}"
        return CheckOutcome(name, False, detail, _apply_fix(), figures)
    detail = f"{member.words} running flags match all {lock_flags} lock flags"
    return CheckOutcome(name, True, detail, "", figures)


def _embed_vectors_figures(
    *, inputs: int | None = None, dimensions: int | None = None, space: str | None = None
) -> dict[str, object]:
    """The fixed figure shape for a vector check, including a resolver refusal."""

    return {
        "http_status": None,
        "inputs": inputs,
        "vectors": None,
        "dimensions": dimensions,
        "width_min": None,
        "width_max": None,
        "norm_min": None,
        "norm_max": None,
        "prompt_tokens": None,
        "elapsed_seconds": None,
        "space": space,
    }


def _embed_vectors_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.EmbedVectorsCase,
    target: _EmbedTarget,
) -> CheckOutcome:
    """Prove the server returns one unit vector per input at the lock's width."""

    figures = _embed_vectors_figures(
        inputs=len(case.texts), dimensions=target.dimensions, space=target.space_id
    )
    reply = call_model_server(
        io,
        rendered_dir,
        EMBED,
        path="/v1/embeddings",
        body={"model": target.served_name, "input": list(case.texts)},
        max_time=EMBED_VECTORS_TIMEOUT_SECONDS,
    )
    figures["http_status"] = reply.status
    figures["elapsed_seconds"] = reply.elapsed
    server_fix = _engine_fix(rendered_dir, EMBED)
    if reply.problem is not None:
        return CheckOutcome("embed-vectors", False, reply.problem.problem, reply.problem.fix, figures)
    if reply.status != 200:
        detail, fix = _status_failure(reply, server_fix, EMBED)
        return CheckOutcome("embed-vectors", False, detail, fix, figures)

    data = reply.json.get("data") if isinstance(reply.json, Mapping) else None
    usage = reply.json.get("usage") if isinstance(reply.json, Mapping) else None
    if isinstance(usage, Mapping) and type(usage.get("prompt_tokens")) is int:
        figures["prompt_tokens"] = usage["prompt_tokens"]
    if not isinstance(data, list):
        return CheckOutcome("embed-vectors", False, "embedding server response data is not a list", server_fix, figures)
    figures["vectors"] = len(data)
    if len(data) != len(case.texts):
        detail = f"embedding server returned {len(data)} vectors for {len(case.texts)} inputs"
        return CheckOutcome("embed-vectors", False, detail, server_fix, figures)

    widths: list[int] = []
    norms: list[float] = []
    for index, item in enumerate(data):
        vector = item.get("embedding") if isinstance(item, Mapping) else None
        if not isinstance(vector, list) or any(
            isinstance(value, bool) or not isinstance(value, (int, float)) for value in vector
        ):
            detail = f"embedding server vector {index} is not a list of numbers"
            return CheckOutcome("embed-vectors", False, detail, server_fix, figures)
        width = len(vector)
        widths.append(width)
        figures["width_min"] = min(widths)
        figures["width_max"] = max(widths)
        if width != target.dimensions:
            detail = f"embedding server vector {index} has width {width}, expected {target.dimensions}"
            return CheckOutcome("embed-vectors", False, detail, server_fix, figures)
        norm = math.sqrt(sum(value * value for value in vector))
        if math.isfinite(norm):
            norms.append(norm)
            figures["norm_min"] = round(min(norms), 6)
            figures["norm_max"] = round(max(norms), 6)
        if not math.isfinite(norm) or abs(norm - 1) > EMBED_NORM_TOLERANCE:
            detail = (
                f"embedding server vector {index} has norm {norm:.6f} "
                f"outside 1 ± {EMBED_NORM_TOLERANCE}"
            )
            return CheckOutcome("embed-vectors", False, detail, server_fix, figures)

    tokens = figures["prompt_tokens"]
    timing = f"{reply.elapsed:.3f} s" if reply.elapsed is not None else "timing unavailable"
    detail = (
        f"{len(data)} vectors of width {target.dimensions}, norms within 1 ± {EMBED_NORM_TOLERANCE}, "
        + (f"{tokens} prompt tokens in {timing}" if tokens is not None else timing)
    )
    return CheckOutcome("embed-vectors", True, detail, "", figures)


def _embed_throughput_figures(*, inputs: int | None = None) -> dict[str, object]:
    """The fixed figures for a batch's throughput reading."""

    return {
        "http_status": None,
        "inputs": inputs,
        "prompt_tokens": None,
        "elapsed_seconds": None,
        "tokens_per_second": None,
        "inputs_per_second": None,
    }


def _embed_throughput_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.EmbedThroughputCase,
    target: _EmbedTarget,
) -> CheckOutcome:
    """Record one embedding batch's token and text rates without a rate floor."""

    texts = enginesample.build_throughput_texts(case)
    figures = _embed_throughput_figures(inputs=len(texts))
    reply = call_model_server(
        io,
        rendered_dir,
        EMBED,
        path="/v1/embeddings",
        body={"model": target.served_name, "input": list(texts)},
        max_time=EMBED_THROUGHPUT_TIMEOUT_SECONDS,
    )
    figures["http_status"] = reply.status
    figures["elapsed_seconds"] = reply.elapsed
    server_fix = _engine_fix(rendered_dir, EMBED)
    if reply.problem is not None:
        return CheckOutcome("embed-throughput", False, reply.problem.problem, reply.problem.fix, figures)
    if reply.status != 200:
        detail, fix = _status_failure(reply, server_fix, EMBED)
        return CheckOutcome("embed-throughput", False, detail, fix, figures)

    data = reply.json.get("data") if isinstance(reply.json, Mapping) else None
    if not isinstance(data, list):
        return CheckOutcome(
            "embed-throughput", False, "embedding server response data is not a list", server_fix, figures
        )
    if len(data) != len(texts):
        detail = f"embedding server returned {len(data)} vectors for {len(texts)} inputs"
        return CheckOutcome("embed-throughput", False, detail, server_fix, figures)

    usage = reply.json.get("usage") if isinstance(reply.json, Mapping) else None
    tokens = usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
    if type(tokens) is not int or tokens <= 0:
        return CheckOutcome(
            "embed-throughput", False, "embedding server reply has no prompt token count", server_fix, figures
        )
    figures["prompt_tokens"] = tokens
    elapsed = reply.elapsed
    if elapsed is None or elapsed <= 0:
        return CheckOutcome(
            "embed-throughput", False, "embedding server reply has no elapsed time", server_fix, figures
        )

    tokens_per_second = tokens / elapsed
    inputs_per_second = len(texts) / elapsed
    figures["tokens_per_second"] = round(tokens_per_second, 1)
    figures["inputs_per_second"] = round(inputs_per_second, 1)
    detail = (
        f"{len(texts)} texts, {tokens} tokens in {elapsed:.3f} s: "
        f"{tokens_per_second:.1f} tok/s, {inputs_per_second:.1f} texts/s"
    )
    return CheckOutcome("embed-throughput", True, detail, "", figures)


def _latency_figures() -> dict[str, object]:
    return {"http_status": None, "prompt_tokens": None, "elapsed_seconds": None}


def _rerank_throughput_figures(*, pairs: int | None = None) -> dict[str, object]:
    return {**_latency_figures(), "pairs": pairs, "tokens_per_second": None, "pairs_per_second": None}


def _timed_reply_measurement(
    reply: EngineReply,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    result_key: str,
    expected_count: int,
    figures: dict[str, object],
) -> tuple[int, float] | Problem:
    """Read the counts and time shared by the timed supporting-model requests."""

    elapsed = reply.elapsed
    if elapsed is not None and not math.isfinite(elapsed):
        elapsed = None
    figures.update(http_status=reply.status, elapsed_seconds=elapsed)
    problem = _status_only_request_problem(reply, rendered_dir, member)
    if problem is not None:
        return problem

    server_fix = _engine_fix(rendered_dir, member)
    body = reply.json if isinstance(reply.json, Mapping) else {}
    results = body.get(result_key)
    if not isinstance(results, list):
        return Problem(f"{member.words} response {result_key} is not a list", server_fix)
    if len(results) != expected_count:
        outputs, inputs = ("vectors", "inputs") if result_key == "data" else ("results", "documents")
        detail = f"{member.words} returned {len(results)} {outputs} for {expected_count} {inputs}"
        return Problem(detail, server_fix)
    if result_key == "data":
        entry = results[0]
        vector = entry.get("embedding") if isinstance(entry, Mapping) else None
        if not isinstance(vector, list) or not vector:
            return Problem(f"{member.words} response data has no embedding vector", server_fix)

    usage = body.get("usage")
    tokens = usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
    if type(tokens) is not int or tokens <= 0:
        return Problem(f"{member.words} reply has no prompt token count", server_fix)
    figures["prompt_tokens"] = tokens
    if elapsed is None or elapsed <= 0:
        return Problem(f"{member.words} reply has no elapsed time", server_fix)
    return tokens, elapsed


def _latency_outcome(
    name: str, reply: EngineReply, rendered_dir: PathLike, member: ModelServerMember, *, result_key: str
) -> CheckOutcome:
    figures = _latency_figures()
    measured = _timed_reply_measurement(
        reply, rendered_dir, member, result_key=result_key, expected_count=1, figures=figures,
    )
    if isinstance(measured, Problem):
        return CheckOutcome(name, False, measured.problem, measured.fix, figures)
    tokens, elapsed = measured
    return CheckOutcome(name, True, f"{tokens} tokens in {elapsed:.3f} s", "", figures)


def _embed_latency_check(
    io: Host,
    rendered_dir: PathLike,
    *,
    case: enginesample.EmbedLatencyCase,
    target: _EmbedTarget,
    run_token: str,
) -> CheckOutcome:
    text = enginesample.build_embed_query(case.instruction, case.query, run_token)
    reply = call_model_server(
        io, rendered_dir, EMBED, path="/v1/embeddings",
        body={"model": target.served_name, "input": [text]}, max_time=EMBED_LATENCY_TIMEOUT_SECONDS,
    )
    return _latency_outcome("embed-latency", reply, rendered_dir, EMBED, result_key="data")


def _rerank_latency_check(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    section: enginesample.RerankSection,
    target: _RerankTarget,
    run_token: str,
) -> CheckOutcome:
    case = section.latency
    reply = _call_reranker(
        io, rendered_dir, member, section=section, target=target,
        query=enginesample.build_rerank_query(case.query, run_token),
        documents=list(enginesample.build_rerank_documents(section.filler, case.paragraphs, 1)),
        max_time=RERANK_LATENCY_TIMEOUT_SECONDS,
    )
    return _latency_outcome(f"{member.role}-latency", reply, rendered_dir, member, result_key="results")


def _rerank_throughput_check(
    io: Host,
    rendered_dir: PathLike,
    member: ModelServerMember,
    *,
    section: enginesample.RerankSection,
    target: _RerankTarget,
    run_token: str,
) -> CheckOutcome:
    name = f"{member.role}-throughput"
    case = section.throughput
    documents = list(enginesample.build_rerank_documents(section.filler, case.paragraphs, case.inputs))
    reply = _call_reranker(
        io, rendered_dir, member, section=section, target=target,
        query=enginesample.build_rerank_query(case.query, run_token),
        documents=documents, max_time=RERANK_THROUGHPUT_TIMEOUT_SECONDS,
    )
    pairs = len(documents)
    figures = _rerank_throughput_figures(pairs=pairs)
    measured = _timed_reply_measurement(
        reply, rendered_dir, member, result_key="results", expected_count=pairs, figures=figures,
    )
    if isinstance(measured, Problem):
        return CheckOutcome(name, False, measured.problem, measured.fix, figures)
    tokens, elapsed = measured
    tokens_per_second = tokens / elapsed
    pairs_per_second = pairs / elapsed
    figures.update(tokens_per_second=round(tokens_per_second, 1), pairs_per_second=round(pairs_per_second, 1))
    detail = (
        f"{pairs} pairs, {tokens} tokens in {elapsed:.3f} s: "
        f"{tokens_per_second:.1f} tok/s, {pairs_per_second:.1f} pairs/s"
    )
    return CheckOutcome(name, True, detail, "", figures)


def run_engine_verify(
    args: argparse.Namespace,
    *,
    host: LockingHost | None = None,
    site_path: PathLike = _SITE_PATH,
    rendered_dir: PathLike = _RENDERED_DIR,
    root: PathLike | None = None,
    models_path: PathLike | None = None,
    sample_path: PathLike | None = None,
    audit: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
    client_factory: Callable[..., owui.Client] | None = None,
    observe: Callable[[StageResult], None] | None = None,
) -> int:
    """Run the ordered direct engine verification checks."""

    del args
    io = host or RealHost()
    audit_api = audit if audit is not None else audit_module

    def show(result: StageResult) -> None:
        print_stage(result)
        if observe is not None:
            observe(result)

    checkout = Path(__file__).parents[2] if root is None else Path(root)
    actual_models = checkout / "models.lock" if models_path is None else models_path
    actual_sample = (
        checkout / "eval/engine-verify/sample.yaml"
        if sample_path is None
        else sample_path
    )

    if io.geteuid() != 0:
        show(_failed("preconditions", "root privileges are required.", _root_fix()))
        return 1
    if nogpu.is_no_gpu_host(io):
        show(StageResult("engine", True, "skipped — no-GPU host", ""))
        return 0

    lock_claim = backuplock.claim(
        io,
        command=report.command_name("engine verify"),
        now=datetime.datetime.now(datetime.UTC),
    )
    if lock_claim.refusal is not None:
        show(lock_claim.refusal)
        return 1

    try:
        site_result = site.load_site(Path(site_path), host=io)
        if site_result.errors or site_result.config is None:
            show(
                _failed(
                    "preconditions",
                    site.render_errors(site_result.errors),
                    "Correct the site file, then retry",
                )
            )
            return 1
        config = site_result.config

        engine_target = resolve_engine_target(
            io,
            rendered_dir,
            hardware_profile=config.hardware_profile,
            models_path=actual_models,
            sleep=sleep,
        )
        if isinstance(engine_target, Problem):
            show(_failed("preconditions", engine_target.problem, engine_target.fix))
            return 1

        sample_result = enginesample.load_sample(actual_sample, host=io)
        if sample_result.errors or sample_result.sample is None:
            fix = sample_result.errors[0].fix if sample_result.errors else _sample_fix()
            show(_failed("preconditions", enginesample.render_errors(sample_result.errors), fix))
            return 1
        sample = sample_result.sample

        password_result = secrets.read_secret(io, EVAL_PASSWORD_SECRET)
        if not password_result.ok or password_result.value is None:
            password_fix = _apply_fix() if password_result.missing else password_result.fix
            show(
                _failed(
                    "preconditions",
                    password_result.problem or "eval password is unavailable",
                    password_fix or _apply_fix(),
                )
            )
            return 1
        eval_password = password_result.value

        try:
            audit_problem = audit_api.probe(io, rendered_dir)
        except OSError:
            audit_problem = "audit writer probe failed"
        if audit_problem is not None:
            show(_failed("preconditions", "audit writer is unavailable", _apply_fix()))
            return 1

        show(
            StageResult(
                "preconditions",
                True,
                f"root, site, rendered engine, profile {engine_target.profile_name}, window {engine_target.window}, "
                f"sample {sample.sha256[:12]}, eval password, and audit writer are ready; "
                f"{lock_claim.detail}",
                "",
            )
        )

        engine_fix = _engine_fix(rendered_dir, GENERATOR)
        served_name = engine_target.served_model_name
        window = engine_target.window
        checks: list[CheckOutcome] = []

        def record(outcome: CheckOutcome) -> None:
            """Print a check's row as it completes, so a long run streams its rows."""

            show(StageResult(outcome.name, outcome.ok, outcome.detail, outcome.fix))
            checks.append(outcome)

        # The generator's sequence.
        record(_sequence_cap_check(io, rendered_dir, target=engine_target))
        estimates = _needle_estimates(
            io, rendered_dir, sample=sample, served_name=served_name, engine_fix=engine_fix
        )
        for nominal in NEEDLE_LENGTHS:
            if isinstance(estimates, Problem):
                target, floor = _needle_band(nominal, window)
                figures = _needle_figures(
                    nominal=nominal, target=target, floor=floor, window=window,
                    prompt_tokens=None, blocks=0, sizing_rounds=0,
                )
                record(CheckOutcome(_needle_name(nominal), False, estimates.problem, engine_fix, figures))
                continue
            per_block_tokens, overhead_tokens = estimates
            record(
                _needle_check(
                    io,
                    rendered_dir,
                    sample=sample,
                    served_name=served_name,
                    window=window,
                    nominal=nominal,
                    per_block_tokens=per_block_tokens,
                    overhead_tokens=overhead_tokens,
                    engine_fix=engine_fix,
                )
            )
        record(
            _structured_check(
                io,
                rendered_dir,
                sample=sample,
                served_name=served_name,
                engine_fix=engine_fix,
            )
        )
        record(
            plan_check(
                io,
                rendered_dir,
                case=sample.plan,
                profile_name=engine_target.profile_name,
                served_name=served_name,
                engine_fix=engine_fix,
            )
        )
        record(
            _smoke_check(
                io,
                rendered_dir,
                sample=sample,
                served_name=served_name,
                engine_fix=engine_fix,
            )
        )

        frontend_factory = client_factory
        if frontend_factory is None:
            frontend_factory = owui.ingress_client_factory(
                config.hostname,
                ca_path=tls.CA_PATH,
                timeout=FRONTEND_TURN_TIMEOUT_SECONDS,
            )
        run_id = uuid.uuid4()
        run_token = run_id.hex[:8]
        for outcome in _frontend_checks(
            frontend_factory,
            sample=sample,
            password=eval_password,
            run_token=run_token,
            frontend_fix=_frontend_fix(rendered_dir),
            rendered_dir=rendered_dir,
        ):
            record(outcome)

        for outcome in _research_checks(io, rendered_dir, sample.research, sleep):
            record(outcome)

        # The supporting models' sequence.
        embed_target = _resolve_embed_target(
            io,
            rendered_dir,
            hardware_profile=config.hardware_profile,
            models_path=actual_models,
            sleep=sleep,
        )
        if isinstance(embed_target, Problem):
            record(CheckOutcome(
                "embed-vectors", False, embed_target.problem, embed_target.fix,
                _embed_vectors_figures(),
            ))
            record(CheckOutcome(
                "embed-throughput", False, embed_target.problem, embed_target.fix,
                _embed_throughput_figures(),
            ))
            record(CheckOutcome(
                "embed-latency", False, embed_target.problem, embed_target.fix, _latency_figures(),
            ))
        else:
            record(_embed_vectors_check(
                io, rendered_dir, case=sample.supporting.embed.vectors, target=embed_target
            ))
            record(_embed_throughput_check(
                io, rendered_dir, case=sample.supporting.embed.throughput, target=embed_target
            ))
            record(_embed_latency_check(
                io, rendered_dir, case=sample.supporting.embed.latency, target=embed_target, run_token=run_token
            ))

        rerank_target = _resolve_rerank_target(
            io,
            rendered_dir,
            RERANK,
            hardware_profile=config.hardware_profile,
            models_path=actual_models,
            sleep=sleep,
        )
        if isinstance(rerank_target, StageResult):
            show(rerank_target)
        elif isinstance(rerank_target, Problem):
            record(CheckOutcome(
                f"{RERANK.role}-triple", False, rerank_target.problem, rerank_target.fix,
                _rerank_triple_figures(),
            ))
            record(CheckOutcome(
                f"{RERANK.role}-flags", False, rerank_target.problem, rerank_target.fix,
                _rerank_flags_figures(),
            ))
            record(CheckOutcome(
                f"{RERANK.role}-latency", False, rerank_target.problem, rerank_target.fix, _latency_figures(),
            ))
            record(CheckOutcome(
                f"{RERANK.role}-throughput", False, rerank_target.problem, rerank_target.fix,
                _rerank_throughput_figures(),
            ))
        else:
            record(_rerank_triple_check(
                io, rendered_dir, RERANK, section=sample.supporting.rerank_2, target=rerank_target
            ))
            record(_rerank_flags_check(io, rendered_dir, RERANK, target=rerank_target))
            record(_rerank_latency_check(
                io, rendered_dir, RERANK, section=sample.supporting.rerank_2,
                target=rerank_target, run_token=run_token,
            ))
            record(_rerank_throughput_check(
                io, rendered_dir, RERANK, section=sample.supporting.rerank_2,
                target=rerank_target, run_token=run_token,
            ))

        row = audit_module.AuditRow(
            run_id=str(run_id),
            kind="engine_verify",
            actor_user_id=None,
            user_id=None,
            chat_id=None,
            kb_ids=(),
            detail=_audit_detail(
                "ok" if all(check.ok for check in checks) else "failed",
                engine_target.profile_name,
                served_name,
                window,
                sample.sha256,
                tuple(checks),
            ),
        )
        try:
            audit_problem = audit_api.write_rows(io, rendered_dir, (row,))
        except OSError:
            audit_problem = "audit writer failed"
        if audit_problem is None:
            audit_result = StageResult("audit", True, "engine_verify audit row recorded", "")
        else:
            audit_result = _failed(
                "audit",
                "engine_verify audit write failed",
                stack.logs_fix(rendered_dir, "postgres"),
            )
        show(audit_result)
        return int(not (all(check.ok for check in checks) and audit_result.ok))
    finally:
        backuplock.release_claim(io, lock_claim)
