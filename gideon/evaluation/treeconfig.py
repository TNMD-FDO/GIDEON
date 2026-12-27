"""Read the configuration hash, plan word, or override refusal from a selected tree."""

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, Protocol

from gideon.host import stack
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.report import Problem
from gideon.host.sysio import BoundedOutputHost, PathLike
from gideon.turn.config import OverrideRefusal
from gideon.turn.configread import answer
from gideon.turn.research import ThinkingArm

# exempt: guards against a reply or child that does not end, never tuned.
MAX_REPLY_BYTES: Final = 128
TIMEOUT_SECONDS: Final = 15.0
_FIX: Final = "Rebase an older checkout onto main, converge the CI sibling from the selected checkout, then retry."
_SUCCESS: Final = re.compile(rb"([0-9a-f]{64}) (on|off)\n")
type RefusalState = Literal["override_not_allowed", "override_invalid"]


def _mapping_value(value: object) -> dict[object, object]:
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"{type(value).__name__} is not a JSON value")


@dataclass(frozen=True, slots=True)
class Request:
    overrides: Mapping[str, object] | None = field(repr=False)
    reranker: bool
    thinking_budget: ThinkingArm = None
    sampling: str | None = None
    instruction: str | None = None


@dataclass(frozen=True, slots=True)
class Answer:
    config_hash: str
    query_plan: Literal["on", "off"]


type Reading = Answer | RefusalState | Problem


class Reader(Protocol):
    def read(self, request: Request) -> Reading: ...


class InProcessReader:
    def read(self, request: Request) -> Reading:
        value = answer(
            request.overrides, reranker=request.reranker, thinking_budget=request.thinking_budget,
            sampling=request.sampling, instruction=request.instruction,
        )
        return value.state if isinstance(value, OverrideRefusal) else Answer(*value)


IN_PROCESS: Final[Reader] = InProcessReader()


class SiblingReader:
    """Ask the mounted API tree once per request during a run."""

    def __init__(self, host: BoundedOutputHost, rendered_dir: PathLike) -> None:
        self.host = host
        self.rendered_dir = rendered_dir
        self._answers: dict[bytes, Reading] = {}

    def read(self, request: Request) -> Reading:
        payload: dict[str, object] = {
            "overrides": request.overrides, "reranker": request.reranker,
            "thinking_budget": request.thinking_budget, "sampling": request.sampling,
        }
        if request.instruction is not None:
            payload["instruction"] = request.instruction
        try:
            wire = json.dumps(payload, default=_mapping_value, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            return Problem("the turn configuration request could not be encoded", _FIX)
        if wire not in self._answers:
            self._answers[wire] = self._read(wire)
        return self._answers[wire]

    def _read(self, wire: bytes) -> Reading:
        argv = stack.exec_argv(self.rendered_dir, API_SERVICE_NAME, "python3", "-m", "gideon.turn.configread")
        try:
            result = self.host.run_bounded(argv, input=wire, limit=MAX_REPLY_BYTES, timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return Problem("the sibling's turn configuration read timed out", _FIX)
        except (OSError, subprocess.SubprocessError, ValueError):
            return Problem("the sibling's turn configuration could not be read within its bound", _FIX)
        if result.returncode != 0:
            return Problem(f"the sibling's turn configuration read exited {result.returncode}", _FIX)
        reply = result.stdout
        if len(reply) <= MAX_REPLY_BYTES:
            if matched := _SUCCESS.fullmatch(reply):
                return Answer(matched[1].decode("ascii"), "on" if matched[2] == b"on" else "off")
            if reply == b"refused override_not_allowed\n":
                return "override_not_allowed"
            if reply == b"refused override_invalid\n":
                return "override_invalid"
        return Problem("the sibling's turn configuration reply is invalid", _FIX)
