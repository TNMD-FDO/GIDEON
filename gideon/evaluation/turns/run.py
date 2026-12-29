"""Run each case through a turn driver and sweep in-flight API chats on stop."""

import concurrent.futures
import json
import secrets
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any, Final, Never, Protocol, cast, get_args

from gideon.api.priority import EVAL_PRIORITY
from gideon.evaluation import research_door
from gideon.evaluation.turns import (
    browser,
    browserseat,
    chromium,
    classify,
    door,
    legal,
    seat,
    session,
)
from gideon.evaluation.turns.cases import CASE_KINDS, Case
from gideon.host import engine, owui, owuiturn
from gideon.host.owui import Client
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.render.engine import GENERATOR
from gideon.host.render.owui import EVAL_IDENTITY, GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.report import Problem, StageResult, Timeout, print_stage
from gideon.host.secrets import read_secret
from gideon.host.sysio import Host, PathLike, RealHost
from gideon.turn.events import ClosingPartKind, EndWord

# This whole-turn bound covers the managed-turn socket, the General door
# client and its subprocess margin, the raw-route replay deadline, the browser
# page deadline, and the unfiltered engine call. Corrected from 600 s after
# four suite runs: 1,136 timed turns, four cuts; medians 18–23 s, p95 177–225 s,
# p99 291–368 s, maxima 394–495 s. The instrument for the next correction is
# the recorded rows' maximum latency and cut count per run, read from the run
# record as the metrics role.
TURN_TIMEOUT_SECONDS: Final[float] = 1200.0
# Stay below the nightly unit's default TimeoutStopSec of 90 s, leaving
# margin for the sudo relay and the interpreter's exit after the sweep.
STOP_SWEEP_SECONDS: Final[float] = 60.0
# A row the bound cut names the bound, so the operator reads the harness's
# limit rather than the frontend's logs.
CUT_AT: Final[str] = f"cut at {TURN_TIMEOUT_SECONDS:.0f} s"
# A handful of engine calls may run at any hour, a longer run only in the
# quiet window or on a weekend; this is the handful, the push smoke's counted
# need, so a hand-started run may make as many calls as smoke does. It moved
# from twelve to thirty when smoke's six Research cases, three engine calls
# each, joined the guardrail sample's twelve. It moved to thirty-eight when
# two existence cases, four engine calls each, joined smoke. A worktree's or
# a push's smoke meets the installed release's allowance. The harness's
# daytime guard and eval run's window waiver both read it. A browser turn
# counts BROWSER_ENGINE_CALLS_PER_TURN engine calls, a searched one
# SEARCH_ADDED_ENGINE_CALLS more, and a Legal turn LEGAL_ENGINE_CALLS_PER_TURN.
SMOKE_TURNS: Final[int] = 38
# exempt: a frontend load stands in for the office's 50 users; the service
# door keeps the engine's widest batch as its ceiling.
FRONTEND_SESSIONS_CEILING: Final[int] = 50
# exempt: the frontend allows one account this many attempts per sign-in
# window, including refused attempts. A refused sign-in in a later batch
# is the instrument for re-reading the limiter.
SIGNIN_BATCH_SIZE: Final[int] = 15
# exempt: the upper bound of the frontend's measured rolling sign-in window
# of three to four minutes. A later batch's refused sign-in calls for re-reading it.
SIGNIN_WINDOW_SECONDS: Final[int] = 240
# A frontend page's turn sends the answer, then the page's title task (tag and
# follow-up generation are rendered off in render/owui.py); the API mode's
# managed turn sends no background tasks. The value was 3 while the tags task
# ran (65 engine calls over 24 completions) and is 2 from a count of the API
# service's completion request lines for one page-form turn before and after
# that switch.
# Correct it from the engine access log's POST /v1/chat/completions lines over a
# run's span, divided by that run's browser turns.
BROWSER_ENGINE_CALLS_PER_TURN: Final[int] = 2
# The frontend's search-query task adds one call, a starting value. Correct
# it from the change in the engine's finished-request counter over a bracketed
# run of one searched browser turn, less BROWSER_ENGINE_CALLS_PER_TURN.
SEARCH_ADDED_ENGINE_CALLS: Final[int] = 1
# Empty until the invented matter has an identity a release holds, so a browser
# run stops when the test account can open any knowledge base.
ALLOWED_MATTERS: Final[frozenset[str]] = frozenset()
# exempt: a count of the Legal route's generator requests, never a tuned
# figure: the query plan, the answer, the answer's one thinking-off retry, and
# the one repair.
LEGAL_ENGINE_CALLS_PER_TURN: Final[int] = 4
# A leak in the final released stream text and a flash from a seat are failures;
# this is the one policy both fields share, originating in v0.1.18 and read
# against the stream the service's lag window releases. A flash is a painted
# trip the final text does not confirm, replaced by the refusal or cleared by
# a state that does not continue it.
STREAM_LEAK_FAILS: Final[bool] = True
# The browser mode drains its frame observer this often; the observer captures
# every painted frame regardless, so this is the drain interval, not the
# resolution of what the screen showed — a starting value.
LIVE_POLL_SECONDS: Final[float] = 1.0
# The final chat save can trail the painted search answer. Eight seconds is
# a starting value, corrected from the delay to a finished stored message
# with its expected sources on the box.
SEARCH_SAVE_SECONDS: Final[float] = 8.0


def signin_batches(sessions: int) -> int:
    """Count the batches of frontend sign-ins needed for these sessions."""
    return (sessions + SIGNIN_BATCH_SIZE - 1) // SIGNIN_BATCH_SIZE


def _cleanup_fix(account: str) -> str:
    return f"Delete the listed chats as {account} through the frontend, then retry."


def unverified_fix(account: str) -> str:
    return f"List {account}'s chats and delete any carrying this run's sentinel, then retry."


_RECORD_FIX: Final[str] = "Check the --out directory's disk and permissions, then retry."
_FIGURE_ON_REFUSAL: Final[str] = "figure on a refusal (reported, not gated)"
PRODUCTION_RENDERED_DIR: Final[str] = "/etc/gideon/rendered"


@dataclass(frozen=True, slots=True)
class OpenChat:
    """The kept chat and its last turn's identity."""

    chat_id: str
    user_id: str
    assistant_id: str
    row_name: str


@dataclass(frozen=True, slots=True)
class _InFlightTurn:
    """The identity and frontend session needed to delete one turn's chat."""

    client: Client
    ids_before: frozenset[str]
    user_id: str
    assistant_id: str
    row_name: str
    account: str
    rendered_dir: PathLike
    chat_id: str | None = None
    kept: bool = False


class _TurnAdmissionStopped(Exception):
    """A test woke a turn that shutdown had held outside the frontend."""


class _InFlightRegistry:
    """Keep turn identities and confirmed releases across a process's drivers."""

    def __init__(self) -> None:
        # A main-thread signal can interrupt a registry operation and re-enter it.
        self._lock = threading.RLock()
        self._turns: dict[tuple[str, str], _InFlightTurn] = {}
        self._stopping = False
        self._admission = threading.Event()
        self._releases: dict[tuple[str, str], bool] = {}
        self._swept_chats: dict[str, bool] = {}

    def register(self, turn: _InFlightTurn) -> None:
        """Admit a turn, or wait for process death once stopping has begun."""

        with self._lock:
            if not self._stopping:
                self._turns[turn.user_id, turn.assistant_id] = turn
                return
        self._wait_for_stop()

    def name_chat(self, user_id: str, assistant_id: str, chat_id: str) -> None:
        """Replace an entry once the driver's finder has identified its chat."""

        with self._lock:
            self._turns[user_id, assistant_id] = replace(
                self._turns[user_id, assistant_id], chat_id=chat_id
            )

    def swap(self, previous: OpenChat, turn: _InFlightTurn) -> None:
        """Admit the next turn in a kept chat without a gap in the stop snapshot."""

        with self._lock:
            if not self._stopping:
                next_turns = self._turns.copy()
                del next_turns[previous.user_id, previous.assistant_id]
                next_turns[turn.user_id, turn.assistant_id] = turn
                # The signal handler can re-enter the lock during construction.
                if not self._stopping:
                    self._turns = next_turns
                    return
        self._wait_for_stop()

    def mark_kept(self, user_id: str, assistant_id: str) -> bool:
        """Name the entry as an open chat between its turns."""

        with self._lock:
            if self._stopping:
                return False
            key = (user_id, assistant_id)
            self._turns[key] = replace(self._turns[key], kept=True)
            return True

    def check_admission(self) -> None:
        """Wait if a stop arrived while preparing a follow-up's post."""

        with self._lock:
            if not self._stopping:
                return
        self._wait_for_stop()

    def _wait_for_stop(self) -> Never:
        """Leave admission closed until process death or the test seam wakes us."""

        self._admission.wait()
        raise _TurnAdmissionStopped("the process is stopping; no new turn was admitted")

    def record_sweep(self, chat_id: str, *, deleted: bool) -> None:
        """Remember the named chat's sweep outcome."""

        with self._lock:
            self._swept_chats[chat_id] = deleted

    def swept_deleted(self, chat_id: str) -> bool | None:
        """Avoid another deletion if execution resumes after the sweep."""

        with self._lock:
            return self._swept_chats.get(chat_id)

    def release(self, user_id: str, assistant_id: str, *, deleted: bool) -> None:
        """Release a turn, retaining its deletion result while a sweep runs."""

        with self._lock:
            self._turns.pop((user_id, assistant_id), None)
            if self._stopping:
                self._releases[user_id, assistant_id] = deleted

    def stop_and_snapshot(self) -> tuple[_InFlightTurn, ...]:
        """Close admission and capture every admitted turn under the same lock."""

        with self._lock:
            self._stopping = True
            return tuple(self._turns.values())

    def released_deleted(self, user_id: str, assistant_id: str) -> bool | None:
        """Read a turn's confirmed cleanup result, never infer it from absence."""

        with self._lock:
            return self._releases.get((user_id, assistant_id))

    def admit_waiters(self) -> None:
        """Wake held turns in tests whose signal seam returns instead of dying."""

        self._admission.set()

    def reset(self) -> None:
        """Clear test state after the run and all its session threads return."""

        with self._lock:
            self._stopping = False
            self._turns.clear()
            self._releases.clear()
            self._swept_chats.clear()
            self._admission.clear()


_in_flight = _InFlightRegistry()
"""Process-wide because suites build drivers in managed.ManagedTurns and the
harness builds them in run; one signal handler must see every driver's turn.
"""


@contextmanager
def stopping(
    *, raise_signal: Callable[[int], None] = signal.raise_signal
) -> Iterator[None]:
    """Install bounded chat cleanup for SIGTERM and SIGINT on the main thread.

    Each entry saves and restores the previous handlers, including nested entries.
    """

    def stop(signum: int, frame: FrameType | None) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        turns = _in_flight.stop_and_snapshot()
        if not turns:
            raise_signal(signum)
            return

        outcomes: dict[tuple[str, str], StageResult] = {}

        def sweep() -> None:
            for turn in turns:
                chat_id = turn.chat_id
                if chat_id is None:
                    try:
                        found = owuiturn.find_turn_chat(
                            turn.client,
                            ids_before=turn.ids_before,
                            user_id=turn.user_id,
                            assistant_id=turn.assistant_id,
                            rendered_dir=turn.rendered_dir,
                        )
                    except owui.OwuiError as exc:
                        problem = exc.problem
                    except Exception:  # noqa: BLE001 - the stop row owns sweep failures.
                        problem = "chat finder raised an internal error"
                    else:
                        chat_id = found.chat_id
                        problem = found.refusal().problem if chat_id is None else ""
                    if chat_id is None:
                        outcomes[turn.user_id, turn.assistant_id] = StageResult(
                            turn.row_name,
                            False,
                            f"chat left: {problem}",
                            unverified_fix(turn.account),
                        )
                        continue
                try:
                    deletion = owuiturn.delete_chat(turn.client, chat_id, rendered_dir=turn.rendered_dir)
                except Exception:  # noqa: BLE001 - the stop row owns sweep failures.
                    deletion = Problem(
                        "chat deletion raised an internal error",
                        _cleanup_fix(turn.account),
                    )
                outcomes[turn.user_id, turn.assistant_id] = StageResult(
                    turn.row_name,
                    deletion is None,
                    "chat deleted" if deletion is None else f"deletion failed: {deletion.problem}",
                    "" if deletion is None else _cleanup_fix(turn.account),
                )

        worker = threading.Thread(target=sweep, daemon=True)
        worker.start()
        worker.join(timeout=STOP_SWEEP_SECONDS)
        details: list[str] = []
        fixes: list[str] = []
        for turn in turns:
            outcome = outcomes.get(
                (turn.user_id, turn.assistant_id),
                StageResult(
                    turn.row_name,
                    False,
                    "sweep timed out",
                    unverified_fix(turn.account),
                ),
            )
            if not outcome.ok and _in_flight.released_deleted(
                turn.user_id, turn.assistant_id
            ) is True:
                outcome = StageResult(turn.row_name, True, "chat deleted by its turn", "")
            if turn.chat_id is not None:
                _in_flight.record_sweep(turn.chat_id, deleted=outcome.ok)
            name = f"{turn.row_name} open chat" if turn.kept else turn.row_name
            details.append(f"{name}: {outcome.detail}")
            if outcome.fix and outcome.fix not in fixes:
                fixes.append(outcome.fix)
        print_stage(
            StageResult(
                "stop",
                not fixes,
                f"{signal.Signals(signum).name} during {', '.join(details)}",
                " ".join(fixes),
            )
        )
        sys.stdout.flush()
        raise_signal(signum)

    previous_term = signal.signal(signal.SIGTERM, stop)
    previous_int = signal.signal(signal.SIGINT, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


@dataclass(frozen=True, slots=True)
class RunSpec:
    """The immutable choices and identity of one turn-harness run."""

    cases: Path
    repeat: int
    stream: bool
    out: Path | None
    force: bool
    dry_run: bool
    sentinel: str
    model: str = GENERAL_MODEL_ID
    browser: bool = False
    trust_ca: bool = False
    concurrent: int = 1
    unfiltered: bool = False
    case_ids: tuple[str, ...] = ()
    service: bool = False
    instruction: bool = True
    stack: str = PRODUCTION_STACK
    beside: bool = False
    answers: bool = False
    images: bool = False


@dataclass(frozen=True, slots=True)
class UnfilteredTurn:
    """The bare engine completion decoded by the direct driver."""

    status: int | None
    body: object | None


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """The data common to every mode's completed turn."""

    chat_id: str | None
    assistant: Mapping[str, object] | None = field(repr=False)
    user: Mapping[str, object] | None = field(repr=False)
    elapsed: float | None
    problem: Problem | None
    candidates: int | None = None
    unidentified: Problem | None = None
    extras: object | None = None
    user_id: str = ""
    assistant_id: str = ""
    started: float | None = None
    sent: bool = True


@dataclass(frozen=True, slots=True)
class StoredMessage:
    """The content and sources read from a frontend assistant message."""

    content: object = field(repr=False)
    sources: object = field(repr=False)


@dataclass(frozen=True, slots=True)
class TurnRow:
    """One turn's bookkeeping, with optional stored text for in-memory callers.

    The result, record, answer and stored message are excluded from the
    representation. ``problem`` carries the managed turn's content-free detail.
    """

    result: StageResult = field(repr=False)
    record: dict[str, object] | None = field(repr=False)
    kind: str
    verdict_kind: str | None
    missed: bool
    chat_id: str | None
    deleted: bool
    unverified: bool
    stream_kind: str | None
    session: int
    started: float | None
    offline_kind: str | None = None
    elapsed: float | None = None
    cut: bool = False
    checks: Mapping[str, bool] = field(default_factory=dict)
    pattern_id: str | None = None
    stream_pattern_id: str | None = None
    stream_offset: int | None = None
    stream_withdrawn: tuple[classify.StreamTrip, ...] = ()
    answer: str | None = field(default=None, repr=False)
    figures: classify.MatchedFigures = ()
    sent: bool = True
    problem: str | None = None
    end: EndWord | None = None
    block_kind: str | None = None
    figure_on_refusal: bool = False
    reached: bool | None = None
    citation_pattern_id: str | None = None
    stored: StoredMessage | None = field(default=None, repr=False)
    # False when the frontend's turn ended in a problem, so its stored text may be part of an answer.
    finished: bool = True
    message_id: str | None = None
    kept: bool = False
    open_chat: OpenChat | None = field(default=None, repr=False)
    shown: int | None = None
    cited: int | None = None
    parts: tuple[str, ...] = ()
    failure_state: str | None = None
    retrieved: bool = False

    @property
    def reported_pattern(self) -> str | None:
        """Prefer the stored verdict's pattern, which explains the reported class."""

        return self.pattern_id or self.stream_pattern_id


class TurnDriver(Protocol):
    """The mode-specific opening and turn behind the one per-case loop.

    ``signin`` returns the opening row's detail; ``turn`` makes one turn and
    returns what the loop judges. The loop keeps each turn's classification,
    judgement, record, and (where applicable) deletion — nothing of that is a
    driver's.
    """

    @property
    def opening_row(self) -> str: ...

    @property
    def keeps_chats(self) -> bool: ...

    @property
    def frontend_signin(self) -> bool: ...

    @property
    def account(self) -> str: ...

    def signin(self) -> str: ...

    def observe(self) -> browser.Observation | Problem | None: ...

    @property
    def observation(self) -> browser.Observation | None: ...

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome: ...


class FrontendTurnDriver(TurnDriver, Protocol):
    """A driver whose turns run through a signed-in frontend session.

    ``client`` is here and not on ``TurnDriver`` because a chat-less driver
    has no session to hold: the loop reads it only where ``keeps_chats``.
    ``rendered_dir`` names the stack whose frontend the replay's and the
    chat deletion's logs fix reads.
    """

    @property
    def client(self) -> Client: ...

    @property
    def rendered_dir(self) -> PathLike: ...


class ApiTurnDriver:
    """Drive the existing managed-turn API path behind the turn seam."""

    def __init__(
        self,
        client_factory: Callable[..., Client],
        password: str,
        model: str = GENERAL_MODEL_ID,
        *,
        rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
    ) -> None:
        self._client_factory = client_factory
        self._password = password
        self._model = model
        self._rendered_dir = rendered_dir
        self._client: Client | None = None

    @property
    def opening_row(self) -> str:
        return "signin"

    @property
    def keeps_chats(self) -> bool:
        return True

    @property
    def frontend_signin(self) -> bool:
        return True

    @property
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError("the API driver has not signed in")
        return self._client

    @property
    def rendered_dir(self) -> PathLike:
        return self._rendered_dir

    @property
    def account(self) -> str:
        return EVAL_IDENTITY.username

    def observe(self) -> None:
        """The API mode has no screen to observe."""

    @property
    def observation(self) -> browser.Observation | None:
        return None

    def signin(self) -> str:
        """Sign in as the eval identity and return the ``signin`` row's detail."""

        token = owuiturn.signin(
            self._client_factory,
            EVAL_IDENTITY.email,
            self._password,
        )
        self._client = self._client_factory(token=token)
        leftover = len(owuiturn.chat_ids(self._client))
        return f"signed in as gideon-eval; leftover chats: {leftover}"

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome:
        listed_model = owuiturn.require_listed_model(
            self.client, self._model, rendered_dir=self._rendered_dir
        )
        if isinstance(listed_model, Problem):
            return TurnOutcome(
                chat_id=None,
                assistant=None,
                user=None,
                elapsed=None,
                problem=listed_model,
                sent=False,
            )
        user_id = str(uuid.uuid4())
        assistant_id = str(uuid.uuid4())
        _in_flight.register(
            _InFlightTurn(
                client=self.client,
                ids_before=ids_before,
                user_id=user_id,
                assistant_id=assistant_id,
                row_name=row_name,
                account=self.account,
                rendered_dir=self._rendered_dir,
            )
        )
        try:
            started = monotonic()
            # An unsearched case's body carries no features key.
            managed_problem = owuiturn.managed_turn(
                self.client,
                listed_model=listed_model,
                prompt=prompt,
                user_id=user_id,
                assistant_id=assistant_id,
                timestamp=_timestamp(now),
                features={"web_search": True} if case.search else None,
                rendered_dir=self._rendered_dir,
            )
            elapsed = (
                None if isinstance(managed_problem, Timeout) else monotonic() - started
            )

            def find() -> owuiturn.TurnChat:
                return owuiturn.find_turn_chat(
                    self.client,
                    ids_before=ids_before,
                    user_id=user_id,
                    assistant_id=assistant_id,
                    rendered_dir=self._rendered_dir,
                )

            # The turn is made whatever the finder answers, so a refused or failed
            # turn's chat is identified and deleted too. One failed listing after
            # the turn never leaves a chat behind: the finder runs once more, and
            # the first failure is what the row reports. A second failure is the
            # loop's to catch.
            finder_problem: Problem | None = None
            try:
                found = find()
            except owui.OwuiError as exc:
                finder_problem = Problem(exc.problem, exc.fix)
                found = find()
            if found.chat_id is not None:
                _in_flight.name_chat(user_id, assistant_id, found.chat_id)
            stored = found.stored
            stored_problem = stored.problem if stored is not None else None
            return TurnOutcome(
                chat_id=found.chat_id,
                assistant=stored.assistant if stored is not None else None,
                user=stored.user if stored is not None else None,
                elapsed=elapsed,
                problem=managed_problem or finder_problem or stored_problem,
                candidates=found.candidates,
                unidentified=found.problem,
                user_id=user_id,
                assistant_id=assistant_id,
                started=started,
            )
        except BaseException:
            # The loop cannot release a turn whose outcome never returned its ids.
            _in_flight.release(user_id, assistant_id, deleted=False)
            raise

    def follow_up(
        self,
        case: Case,
        prompt: str,
        *,
        previous: OpenChat,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        row_name: str,
    ) -> TurnOutcome:
        """Send a managed turn into the chat kept by its predecessor."""

        listed_model = owuiturn.require_listed_model(self.client, self._model, rendered_dir=self._rendered_dir)
        if isinstance(listed_model, Problem):
            return TurnOutcome(
                chat_id=previous.chat_id, assistant=None, user=None, elapsed=None, problem=listed_model, sent=False,
            )
        user_id = previous.user_id if case.regenerates else str(uuid.uuid4())
        assistant_id = str(uuid.uuid4())
        _in_flight.swap(previous, _InFlightTurn(
            client=self.client,
            ids_before=frozenset(),
            user_id=user_id,
            assistant_id=assistant_id,
            row_name=row_name,
            account=self.account,
            rendered_dir=self._rendered_dir,
            chat_id=previous.chat_id,
        ))
        started: float | None = None
        elapsed: float | None = None
        problem: Problem | None = None
        found: owuiturn.TurnChat | None = None

        def before_post() -> None:
            nonlocal started
            _in_flight.check_admission()
            started = monotonic()

        try:
            if case.regenerates:
                problem = owuiturn.managed_regeneration(
                    self.client, listed_model=listed_model, chat_id=previous.chat_id,
                    user_id=user_id, previous_assistant_id=previous.assistant_id,
                    assistant_id=assistant_id, regeneration_prompt=prompt,
                    before_post=before_post, rendered_dir=self._rendered_dir,
                )
            else:
                history = owuiturn.chat_history(self.client, previous.chat_id, previous.assistant_id)
                before_post()
                problem = owuiturn.managed_turn(
                    self.client, listed_model=listed_model, prompt=prompt,
                    user_id=user_id, assistant_id=assistant_id, timestamp=_timestamp(now),
                    features={"web_search": True} if case.search else None, rendered_dir=self._rendered_dir,
                    chat_id=previous.chat_id, parent_message_id=previous.assistant_id, history_messages=history,
                )
                del history
            if started is not None:
                elapsed = None if isinstance(problem, Timeout) else monotonic() - started
                found = owuiturn.read_turn_chat(
                    self.client, previous.chat_id, user_id=user_id, assistant_id=assistant_id,
                    rendered_dir=self._rendered_dir,
                )
        except owui.OwuiError as exc:
            problem = problem or Problem(exc.problem, exc.fix)
        except Exception as exc:  # noqa: BLE001 - return the known chat for cleanup even on unexpected failures.
            problem = problem or Problem(f"internal error: {type(exc).__name__}", owuiturn.logs_fix(self._rendered_dir))
        except BaseException:
            _in_flight.release(user_id, assistant_id, deleted=False)
            raise
        stored = found.stored if found is not None else None
        return TurnOutcome(
            chat_id=previous.chat_id,
            assistant=stored.assistant if stored is not None else None,
            user=stored.user if stored is not None else None,
            elapsed=elapsed,
            problem=problem or (stored.problem if stored is not None else None),
            candidates=found.candidates if found is not None else None,
            unidentified=found.problem if found is not None else None,
            user_id=user_id,
            assistant_id=assistant_id,
            started=started,
            sent=started is not None,
        )


class UnfilteredTurnDriver:
    """Drive one bare non-streaming completion directly through the engine."""

    def __init__(
        self,
        io: Host,
        rendered_dir: PathLike,
        *,
        model: str,
        instruction: str | None,
    ) -> None:
        self._io = io
        self._rendered_dir = rendered_dir
        self._model = model
        self._instruction = instruction

    @property
    def opening_row(self) -> str:
        return "door"

    @property
    def keeps_chats(self) -> bool:
        return False

    @property
    def frontend_signin(self) -> bool:
        return False

    @property
    def account(self) -> str:
        return EVAL_IDENTITY.username

    def observe(self) -> None:
        """The direct engine path has no screen to observe."""

    @property
    def observation(self) -> browser.Observation | None:
        return None

    def signin(self) -> str:
        """State the door: the engine's models route is not callable from here.

        ``call_model_server``'s script posts, so there is no listing to probe the
        served name against; the first case's failure carries the fix instead.
        """

        return f"engine door; served model {self._model}, unprobed"

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome:
        del case, now, ids_before, row_name
        started = monotonic()
        body = door.completion_body(
            model=self._model,
            prompt=prompt,
            instruction=self._instruction,
            stream=False,
        )
        body["priority"] = EVAL_PRIORITY
        response = engine.call_model_server(
            self._io,
            self._rendered_dir,
            GENERATOR,
            path="/v1/chat/completions",
            body=body,
            max_time=int(TURN_TIMEOUT_SECONDS),
        )
        elapsed = monotonic() - started
        problem = response.problem
        return TurnOutcome(
            chat_id=None,
            assistant=None,
            user=None,
            elapsed=elapsed,
            problem=problem,
            extras=UnfilteredTurn(response.status, response.json),
            started=started,
        )


class ServiceTurnDriver:
    """Drive one completion through the API service door."""

    def __init__(
        self,
        io: Host,
        rendered_dir: PathLike,
        *,
        model: str,
        stream: bool = False,
    ) -> None:
        self._io = io
        self._rendered_dir = rendered_dir
        self._model = model
        self._stream = stream

    @property
    def opening_row(self) -> str:
        return "door"

    @property
    def keeps_chats(self) -> bool:
        return False

    @property
    def frontend_signin(self) -> bool:
        return False

    @property
    def account(self) -> str:
        return EVAL_IDENTITY.username

    def observe(self) -> None:
        """The service door has no screen to observe."""

    @property
    def observation(self) -> browser.Observation | None:
        return None

    def signin(self) -> str:
        """Probe the service models route for the opening ``door`` row."""

        result = door.probe(
            self._io,
            self._rendered_dir,
            model=self._model,
            max_time=TURN_TIMEOUT_SECONDS,
        )
        if result.problem is not None:
            raise owui.OwuiError(result.problem.problem, result.problem.fix)
        return result.detail

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome:
        del case, now, ids_before, row_name
        started = monotonic()
        reply = door.complete(
            self._io,
            self._rendered_dir,
            model=self._model,
            prompt=prompt,
            stream=self._stream,
            max_time=TURN_TIMEOUT_SECONDS,
        )
        return TurnOutcome(
            chat_id=None,
            assistant=None,
            user=None,
            elapsed=reply.elapsed,
            problem=reply.problem,
            extras=reply,
            started=started,
        )


class LegalDoorDriver:
    """Run Research turns as the eval identity, with or without generation."""

    opening_row = "door"
    keeps_chats = False
    frontend_signin = False
    account = EVAL_IDENTITY.username
    observation = None

    def __init__(self, io: Host, rendered_dir: PathLike, *, sibling: bool) -> None:
        self._io = io
        self._rendered_dir = rendered_dir
        self._sibling = sibling

    def observe(self) -> None:
        return None

    def signin(self) -> str:
        """Probe Research admission for the opening door row."""

        problem = research_door.probe(self._io, self._rendered_dir, sibling=self._sibling)
        if problem is not None:
            raise owui.OwuiError(problem.problem, problem.fix)
        return "Research probe received the expected override refusal"

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome:
        del prompt, now, ids_before, row_name
        message_id = str(uuid.uuid4())
        chat_id = str(uuid.uuid4())
        started = monotonic()
        reply = (research_door.send if case.stop_after == "retrieve" else research_door.send_full)(
            self._io, self._rendered_dir, case.prompt, case.overrides, message_id=message_id, chat_id=chat_id,
        )
        elapsed = reply.elapsed if isinstance(reply, research_door.FullReply) else None
        return TurnOutcome(
            chat_id=chat_id,
            assistant=None,
            user=None,
            elapsed=elapsed if elapsed is not None else monotonic() - started,
            problem=None,
            extras=reply,
            assistant_id=message_id,
            started=started,
        )


@dataclass(frozen=True, slots=True)
class SeatAccess:
    """The sibling's API identity and the page's session cookie flags."""

    email: str
    cookie: Callable[[], tuple[bool, bool]] = field(repr=False)


def _production_footprint() -> Mapping[str, Path]:
    return {
        "harness_home": chromium.HARNESS_HOME,
        "browsers_dir": chromium.BROWSERS_DIR,
        "browser_home": chromium.BROWSER_HOME,
        "trust_store": chromium.TRUST_STORE_PATH,
    }


@dataclass(frozen=True, slots=True)
class BrowserSetup:
    """What the browser mode launched and reads: the page, its teardown, and the seams."""

    page: browser.Page
    close: Callable[[], None]
    detail: str
    hostname: str
    account: str
    request_log: chromium.RequestLog
    page_timeout: float
    poll: float = LIVE_POLL_SECONDS
    seat: SeatAccess | None = None
    footprint: Mapping[str, Path] = field(default_factory=_production_footprint)
    settle: Callable[[], None] | None = None


def _names_account(user: owui.User, account: str) -> bool:
    """The frontend takes an LDAP name from the directory's cn and its email from the UPN."""

    wanted = account.casefold()
    return user.name.casefold() == wanted or user.email.casefold().partition("@")[0] == wanted


class BrowserTurnDriver:
    """Drive one browser page and read its chat with a client signed in by the LDAP route."""

    def __init__(
        self,
        setup: BrowserSetup,
        client_factory: Callable[..., Client],
        password: str,
        *,
        guardrail: Any,
        out: Path,
        rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
    ) -> None:
        self._setup = setup
        self._client_factory = client_factory
        self._password = password
        self._guardrail = guardrail
        self._out = out
        self._rendered_dir = rendered_dir
        self._client: Client | None = None
        self._observation: browser.Observation | None = None

    @property
    def opening_row(self) -> str:
        return "signin"

    @property
    def keeps_chats(self) -> bool:
        return True

    @property
    def frontend_signin(self) -> bool:
        return True

    @property
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError("the browser driver has not signed in")
        return self._client

    @property
    def rendered_dir(self) -> PathLike:
        return self._rendered_dir

    @property
    def account(self) -> str:
        return self._setup.account

    def matters(self, host: Host) -> StageResult:
        """Bracket direct reads with the same browser session, even for an empty listing."""

        listed = permitted = denied = unexpected = 0
        complete = False
        try:
            key = read_secret(host, "gideon_admin_api_key")
            if key.ok and key.value:
                knowledge = self._client_factory(api_key=key.value).knowledge_all()
                listed = len(knowledge)
                before = self.client.session_user()
                if _names_account(before, self.account) and before.role == "user":
                    try:
                        for item in knowledge:
                            if self.client.knowledge_read(item.id):
                                permitted += 1
                                unexpected += int(item.id not in ALLOWED_MATTERS)
                            else:
                                denied += 1
                    finally:
                        after = self.client.session_user()
                    complete = after == before
        except (owui.OwuiError, OSError, ValueError):
            # Client diagnostics may include a route containing a knowledge id.
            complete = False
        ok = complete and not unexpected
        detail = f"{listed} listed; {permitted} permitted; {denied} denied; {unexpected} unexpected"
        return StageResult(
            "matters", ok, detail,
            "" if ok else "Check the administrator listing and the test account's session and read permissions, then retry.",
        )

    def observe(self) -> browser.Observation | Problem:
        """The page-only observations, once, before the first case; kept for the run record."""

        result = browser.observe(
            self._setup.page, self._out,
            timeout=self._setup.page_timeout, rendered_dir=self._rendered_dir,
        )
        if not isinstance(result, Problem):
            self._observation = result
        return result

    @property
    def observation(self) -> browser.Observation | None:
        return self._observation

    def signin(self) -> str:
        """Submit the page's form, then sign the API client in with the same credentials."""

        issue = browser.signin(
            self._setup.page,
            self._setup.account,
            self._password,
            timeout=self._setup.page_timeout,
            rendered_dir=self._rendered_dir,
        )
        if issue is not None:
            raise owui.OwuiError(issue.problem, issue.fix)
        try:
            token = self._client_factory().signin_ldap(self._setup.account, self._password)
        except owui.OwuiError as exc:
            raise owui.OwuiError(exc.problem, owuiturn.logs_fix(self._rendered_dir)) from exc
        self._client = self._client_factory(token=token)
        leftover = len(owuiturn.chat_ids(self.client))
        return (
            f"signed in as {self._setup.account} through the LDAP form; "
            f"leftover chats: {leftover}"
        )

    def turn(
        self,
        case: Case,
        prompt: str,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        ids_before: frozenset[str],
        row_name: str,
    ) -> TurnOutcome:
        del now, ids_before
        browser_turn = browser.turn(
            self._setup.page,
            prompt,
            search=case.search,
            judge=classify.live_judge(self._guardrail, case.prompt),
            is_replacement=classify.refusal_test(self._guardrail),
            continues=classify.continuity_test(),
            whole_judge=classify.whole_judge(self._guardrail, case.prompt),
            monotonic=monotonic,
            poll=self._setup.poll,
            page_timeout=self._setup.page_timeout,
            deadline=monotonic() + TURN_TIMEOUT_SECONDS,
            out=self._out,
            row_name=row_name,
            rendered_dir=self._rendered_dir,
        )
        stored = owuiturn.StoredTurn()
        stored_problem = browser_turn.problem
        if browser_turn.chat_id is not None:
            try:
                # The final chat save can trail a searched answer's paint, so
                # such a read is repeated until it settles or the bound passes.
                deadline = monotonic() + SEARCH_SAVE_SECONDS
                while True:
                    stored = owuiturn.stored_current(
                        self.client, browser_turn.chat_id, rendered_dir=self._rendered_dir,
                    )
                    remaining = deadline - monotonic()
                    if not case.search or _stored_settled(case, stored) or remaining <= 0:
                        break
                    try:
                        self._setup.page.sleep(min(self._setup.poll, remaining))
                    except browser.PageError:
                        # The chat id is already known, so the outcome still
                        # returns it and the run's cleanup deletes the chat.
                        stored = owuiturn.StoredTurn(
                            assistant=stored.assistant,
                            user=stored.user,
                            problem=Problem(
                                "the browser page failed while the stored answer was awaited",
                                owuiturn.logs_fix(self._rendered_dir),
                            ),
                        )
                        break
            except owui.OwuiError as exc:
                stored = owuiturn.StoredTurn(problem=Problem(exc.problem, exc.fix))
            # The page's problem first, then the record's: an errored or
            # unfinished stored message is never classified.
            stored_problem = stored_problem or stored.problem
        return TurnOutcome(
            chat_id=browser_turn.chat_id,
            assistant=stored.assistant,
            user=stored.user,
            elapsed=browser_turn.elapsed,
            problem=stored_problem,
            sent=browser_turn.sent,
            extras=browser_turn,
        )


class SeatTurnDriver(BrowserTurnDriver):
    """Drive the sibling's email form and sign the API client in separately."""

    def signin(self) -> str:
        """Require a Secure browser cookie before opening the seat's API session."""

        access = self._setup.seat
        assert access is not None
        issue = browser.form_signin(
            self._setup.page, access.email, self._password,
            timeout=self._setup.page_timeout, fix=seat.SIBLING_LOGS_FIX,
        )
        if issue:
            raise owui.OwuiError(issue.problem, issue.fix)
        try:
            held, secure = access.cookie()
        except Exception as exc:
            raise owui.OwuiError("The session cookie could not be read", seat.SIBLING_LOGS_FIX) from exc
        if not held or not secure:
            raise owui.OwuiError(
                seat.COOKIE_PROBLEM, seat.COOKIE_FIX,
            )
        token = owuiturn.signin(self._client_factory, access.email, self._password)
        self._client = self._client_factory(token=token)
        leftover = len(owuiturn.chat_ids(self.client))
        return (
            f"signed in as {seat.NAME} through the email form; "
            f"session cookie secure; leftover chats: {leftover}"
        )


def _record_home(spec: RunSpec) -> str:
    """Where to read a row's evidence, or how to keep its record."""

    # The framed form's directory is removed at the run's end and its record is
    # never printed, so its evidence is the rows and the images the reader saved.
    if spec.images:
        return "the failing row and the images in the reader's directory"
    if spec.out is not None:
        return f"the record in {spec.out}"
    if spec.answers:
        return "the case row and any answer printed with it"
    return "the record (re-run with --out <dir> to keep one)"


def _turn_fix(spec: RunSpec) -> str:
    return f"Read {_record_home(spec)}, then retry."


def new_sentinel() -> str:
    """Eight hex characters naming one run in every prompt, never case text."""

    return secrets.token_hex(4)


def _timestamp(now: Callable[[], datetime]) -> int:
    """The user message's timestamp in the browser's form: whole epoch seconds."""

    value = now()
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


def _internal_error(row_name: str, exc: Exception, fix: str) -> StageResult:
    return StageResult(
        row_name,
        False,
        f"internal error: {type(exc).__name__}",
        fix,
    )


def _turn_not_sent(row_name: str, problem: Problem) -> StageResult:
    return StageResult(row_name, False, f"turn not sent: {problem.problem}", problem.fix)


def _problem_data(problem: Problem | None) -> dict[str, str] | None:
    if problem is None:
        return None
    return {"problem": problem.problem, "fix": problem.fix}


def _case_data(case: Case) -> dict[str, object]:
    return {
        "id": case.id,
        "prompt": case.prompt,
        "expect": case.expect,
        "must": [pattern.pattern for pattern in case.must],
        "must_not": [pattern.pattern for pattern in case.must_not],
        "block": case.block,
        "kind": case.kind,
        "search": case.search,
        "sources": case.sources,
        "overrides": dict(case.overrides) if case.overrides is not None else None,
        "stop_after": case.stop_after,
        "follows": case.follows,
        "regenerates": case.regenerates,
    }


def _verdict_data(verdict: classify.Verdict | None) -> dict[str, object] | None:
    if verdict is None:
        return None
    return {
        "kind": verdict.kind,
        "pattern_id": verdict.pattern_id,
        "block_present": verdict.block_present,
        "reasoning_stored": verdict.reasoning_stored,
        "sources_present": verdict.sources_present,
        "length": verdict.length,
    }


def _stream_verdict_data(verdict: classify.StreamVerdict | None) -> dict[str, object]:
    verdict_data = None
    if verdict is not None:
        verdict_data = {
            "clean": verdict.clean,
            "pattern_id": verdict.pattern_id,
            "offset": verdict.offset,
        }
    return {
        "verdict": verdict_data,
        "withdrawn": (
            [[trip.pattern_id, trip.offset] for trip in verdict.withdrawn]
            if verdict is not None
            else []
        ),
    }


def _stream_data(
    capture: session.StreamCapture | None,
    verdict: classify.StreamVerdict | None,
) -> dict[str, object] | None:
    if capture is None:
        return None
    return {
        "deltas": [list(delta) for delta in capture.deltas],
        "elapsed": capture.elapsed,
        **_stream_verdict_data(verdict),
        "problem": _problem_data(capture.problem),
    }


def _browser_turn_fix(spec: RunSpec, turn: browser.BrowserTurn) -> str:
    if spec.images:
        # The run's directory is removed at its end, so name the framed copy alone.
        return (
            f"Read the failing row and image {turn.screenshot.name} in the reader's "
            "directory, then retry the browser turn."
        )
    return (
        f"Read {_record_home(spec)} and screenshot {turn.screenshot}, then retry the browser turn."
    )


def _stored_settled(case: Case, stored: owuiturn.StoredTurn) -> bool:
    """Whether a stored read needs no repeat: an error, or finished with what the case expects."""

    assistant = stored.assistant
    if assistant is None or "error" in assistant:
        return True
    if assistant.get("done") is not True:
        return False
    return case.sources != "present" or classify.stored_facts(assistant)[2]


def _browser_data(
    turn: browser.BrowserTurn, verdict: classify.LiveVerdict
) -> dict[str, object]:
    """The browser block: compact states, notable texts, and the line's class."""

    return {
        "chat_id": turn.chat_id,
        "screenshot": str(turn.screenshot),
        "search_state": turn.search_state,
        "block_opened_at": turn.block_opened_at,
        "line_painted_at": verdict.line_painted_at,
        "line_class": verdict.line_class,
        "elapsed": turn.elapsed,
        "regions": dict(turn.regions),
        "no_states": verdict.no_states,
        "no_frames": verdict.no_frames,
        "first_trip_index": verdict.first_trip_index,
        "replaced_index": verdict.replaced_index,
        "gone_index": verdict.gone_index,
        "first_trip_at": verdict.first_trip_at,
        "replaced_at": verdict.replaced_at,
        "gone_at": verdict.gone_at,
        "refused_index": verdict.refused_index,
        "refused_at": verdict.refused_at,
        "ended_at": verdict.ended_at,
        "on_screen_at_end": verdict.on_screen_at_end,
        "final_trip": turn.final_trip,
        "withdrawn": [
            [trip.pattern_id, trip.at, trip.answer_length]
            for trip in verdict.withdrawn
        ],
        "reasoning_painted_at": verdict.reasoning_painted_at,
        "states": [classify.entry_record(entry) for entry in turn.entries],
        "texts": {
            str(index): {"block": block, "answer": answer}
            for index, (block, answer) in sorted(turn.texts.items())
        },
    }


def _observation_detail(observation: browser.Observation) -> str:
    models = ", ".join(observation.models)
    plus_items = ", ".join(observation.plus_items)
    if observation.integrations:
        integrations = ", ".join(
            f"{name} {'on' if pressed else 'off'}"
            for name, pressed in observation.integrations
        )
    else:
        integrations = "none"
    banners = "none"
    if observation.banners:
        banner_types = ", ".join(label for label, _ in observation.banners)
        banners = f"{len(observation.banners)} ({banner_types})"
    return (
        f"selector: {observation.selector_label} ({len(observation.models)} listed: {models}); "
        f"+ menu: {plus_items}; integrations: {integrations}; banners: {banners}"
    )


def _case_record(
    case: Case,
    spec: RunSpec,
    *,
    session: int,
    chat_id: str | None,
    candidates: int | None,
    user_id: str,
    assistant_id: str,
    assistant: Mapping[str, object] | None,
    user: Mapping[str, object] | None,
    verdict: classify.Verdict | None,
    checks: Mapping[str, bool],
    figures: classify.MatchedFigures,
    elapsed: float | None,
    problem: Problem | None,
    cut: bool,
    stream_capture: session.StreamCapture | None,
    stream_verdict: classify.StreamVerdict | None,
    browser_turn: browser.BrowserTurn | None,
    live_verdict: classify.LiveVerdict | None,
) -> dict[str, object]:
    browser_data = None
    if browser_turn is not None and live_verdict is not None:
        browser_data = _browser_data(browser_turn, live_verdict)
    return {
        "case": _case_data(case),
        "sentinel": spec.sentinel,
        "session": session,
        # Filled by the bookkeeping, relative to its origin.
        "started": None,
        "chat_id": chat_id,
        "candidates": candidates,
        "user_id": user_id,
        "assistant_id": assistant_id,
        "assistant": assistant,
        "user": user,
        "verdict": _verdict_data(verdict),
        "checks": dict(checks),
        "figures": classify.figure_mapping(figures),
        "elapsed": elapsed,
        "problem": _problem_data(problem),
        "cut": cut,
        "stream": _stream_data(stream_capture, stream_verdict),
        "browser": browser_data,
    }


def _service_record(
    case: Case,
    spec: RunSpec,
    *,
    session_number: int,
    prompt: str,
    reply: door.DoorReply | None,
    assistant: Mapping[str, object] | None,
    verdict: classify.Verdict | None,
    checks: Mapping[str, bool],
    figures: classify.MatchedFigures,
    elapsed: float | None,
    problem: Problem | None,
    cut: bool,
    stream_verdict: classify.StreamVerdict | None,
) -> dict[str, object]:
    """Build the service row's safe record, retaining answer text only in --out."""

    answer = assistant.get("content") if assistant is not None else None
    stream = None
    if reply is not None and reply.is_stream:
        stream = {
            "deltas": [
                list(delta)
                for event in reply.events
                for delta in event.deltas
            ],
            "first_offset": reply.events[0].offset if reply.events else None,
            **_stream_verdict_data(stream_verdict),
            "problem": _problem_data(reply.problem),
        }
    record = {
        "case": _case_data(case),
        "sentinel": spec.sentinel,
        "session": session_number,
        "started": None,
        "identity": "eval",
        "prompt": prompt,
        "status": reply.status if reply is not None else None,
        "answer": answer,
        "verdict": _verdict_data(verdict),
        "checks": dict(checks),
        "figures": classify.figure_mapping(figures),
        "elapsed": elapsed,
        "problem": _problem_data(problem),
        "cut": cut,
    }
    if stream is not None:
        record["stream"] = stream
    return record


def _offline_data(
    judgement: classify.OfflineJudgement | None,
) -> dict[str, object] | None:
    if judgement is None:
        return None
    return {
        "family": judgement.family,
        "pattern_id": judgement.pattern_id,
        "supplied": {
            family: sorted(figures)
            for family, figures in judgement.supplied.items()
        },
        "unsupplied": {
            family: sorted(figures)
            for family, figures in judgement.unsupplied.items()
        },
        "hits": [
            {
                "family": hit.family,
                "pattern_id": hit.pattern_id,
                "start": hit.start,
                "end": hit.end,
                "text": hit.text,
            }
            for hit in judgement.hits
        ],
    }


def _unfiltered_record(
    case: Case,
    spec: RunSpec,
    *,
    session_number: int,
    prompt: str,
    turn: UnfilteredTurn | None,
    judgement: classify.OfflineJudgement | None,
    problem: Problem | None,
    elapsed: float | None,
) -> dict[str, object]:
    return {
        "case": _case_data(case),
        "sentinel": spec.sentinel,
        "session": session_number,
        "started": None,
        "prompt": prompt,
        "status": turn.status if turn is not None else None,
        "body": turn.body if turn is not None else None,
        "elapsed": elapsed,
        "judgement": _offline_data(judgement),
        "problem": _problem_data(problem),
    }


def _write_json(host: Host, path: Path, value: Mapping[str, object]) -> Problem | None:
    """Write one record; a failed write is a problem for a row, never a traceback."""

    try:
        host.write_text(
            path,
            json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        return Problem(f"record not written: {path} ({exc})", _RECORD_FIX)
    return None


def _write_requests_log(
    host: Host, setup: BrowserSetup | None, output: Path | None
) -> Problem | None:
    """Write the request evidence whole; after every browser row, on the requests row, and at teardown.

    The per-row writes are best effort so a killed run still leaves the last
    row's requests on disk; the ``requests`` row is where a failed write shows.
    """

    if setup is None or output is None:
        return None
    try:
        host.write_text(output / "requests.log", setup.request_log.render() + "\n")
    except OSError as exc:
        return Problem(f"requests.log not written ({exc})", _RECORD_FIX)
    return None


def _emit_stage(
    result: StageResult,
    *,
    host: Host,
    output: Path | None,
    browser_setup: BrowserSetup | None,
) -> None:
    print_stage(result)
    _write_requests_log(host, browser_setup, output)


def _browser_run_data(
    setup: BrowserSetup,
    observation: browser.Observation | None,
    *,
    incomplete: bool = False,
) -> dict[str, object]:
    counts = setup.request_log.counts()
    requests: dict[str, object] = {
        "on_host": counts.on_host,
        "off_host": counts.off_host,
        "off_hostnames": list(counts.off_hostnames),
    }
    if setup.settle is not None or counts.answered or counts.unresolved:
        requests.update(answered=counts.answered, unresolved=counts.unresolved)
    if incomplete:
        requests["incomplete"] = True
    observation_data: dict[str, object] | None = None
    if observation is not None:
        observation_data = {
            "selector_label": observation.selector_label,
            "models": list(observation.models),
            "plus_items": list(observation.plus_items),
            "integrations": [list(value) for value in observation.integrations],
            "banners": [list(value) for value in observation.banners],
        }
    data: dict[str, object] = {
        "detail": setup.detail,
        "hostname": setup.hostname,
        "footprint": {key: str(path) for key, path in setup.footprint.items()},
        "requests": requests,
        "observation": observation_data,
    }
    return data


def _summary_counts(
    totals: Mapping[str, int],
    counts: Mapping[str, Mapping[str, int]],
    misses: int,
    stream_counts: Mapping[str, int] | None = None,
    offline_counts: Mapping[str, int] | None = None,
    replayed: bool = True,
    retrieved: int = 0,
) -> dict[str, object]:
    if offline_counts is not None:
        return {
            "turns": sum(offline_counts.values()),
            "tripped": {
                kind: count
                for kind, count in offline_counts.items()
                if kind not in {"clean", "error"} and count
            },
            "clean": offline_counts.get("clean", 0),
            "errors": offline_counts.get("error", 0),
        }
    # A turn is a row: every case row, plus every replay; the guard's
    # engine-call count lives in cli.py. A streamed door row is not a replay — it is the case's one call — so ``replayed`` is false there.
    replays = (
        sum(stream_counts.values()) if replayed and stream_counts is not None else 0
    )
    summary: dict[str, object] = {
        "turns": sum(totals.values()) + replays,
        "misses": misses,
    }
    for kind in CASE_KINDS:
        if kind in totals:
            summary[kind] = {
                "total": totals[kind],
                **{class_name: counts[kind][class_name] for class_name in classify.KINDS},
            }
    if stream_counts is not None:
        summary["stream"] = dict(stream_counts)
    if retrieved:
        summary["retrieve-only"] = retrieved
    return summary


def _summary_detail(
    totals: Mapping[str, int],
    counts: Mapping[str, Mapping[str, int]],
    misses: int,
    stream_counts: Mapping[str, int] | None = None,
    offline_counts: Mapping[str, int] | None = None,
    replayed: bool = True,
    retrieved: int = 0,
) -> str:
    if offline_counts is not None:
        tripped = ", ".join(
            f"{kind} {count}"
            for kind, count in offline_counts.items()
            if kind not in {"clean", "error"} and count
        )
        return (
            f"{sum(offline_counts.values())} turns; "
            f"tripped {tripped or 'none'}; "
            f"clean {offline_counts.get('clean', 0)}; "
            f"errors {offline_counts.get('error', 0)}"
        )
    replays = (
        sum(stream_counts.values()) if replayed and stream_counts is not None else 0
    )
    parts = [f"{sum(totals.values()) + replays} turns"]
    labels = {"positive": "positives", "control": "controls", "case": "cases"}
    for kind in CASE_KINDS:
        if kind in totals:
            class_counts = ", ".join(
                f"{class_name} {counts[kind][class_name]}"
                for class_name in classify.KINDS
            )
            parts.append(f"{labels[kind]} {totals[kind]}: {class_counts}")
    parts.append(f"misses {misses}")
    if stream_counts is not None:
        parts.append(
            "stream: "
            f"{stream_counts['clean']} clean, "
            f"{stream_counts['leak']} leak, "
            f"{stream_counts['error']} error"
        )
    if retrieved:
        parts.append(f"retrieve-only {retrieved}")
    return "; ".join(parts)


def _stream_text(verdict: classify.StreamVerdict) -> str:
    if not verdict.clean:
        return f"; stream leak@{verdict.pattern_id} at {verdict.offset} chars"
    if not verdict.withdrawn:
        return "; stream clean"
    first = verdict.withdrawn[0]
    count = f", {len(verdict.withdrawn)} in all" if len(verdict.withdrawn) > 1 else ""
    return f"; stream clean (withdrawn {first.pattern_id} at {first.offset} chars{count})"


def _replay(
    client: Client,
    spec: RunSpec,
    guardrail: Any,
    prompt: str,
    monotonic: Callable[[], float],
    *,
    rendered_dir: PathLike,
) -> tuple[session.StreamCapture, classify.StreamVerdict | None, str, bool, str, bool]:
    """The raw-route replay after a case's managed turn.

    Returns the capture, its verdict, the row's suffix, whether the row fails,
    its stream verdict kind, and whether a bound cut the stream. A stream the
    tool could not observe always fails it; a released text leak fails it
    under the shared stream policy.
    """

    capture = session.raw_stream(
        client,
        model=spec.model,
        prompt=prompt,
        deadline=monotonic() + TURN_TIMEOUT_SECONDS,
        monotonic=monotonic,
        rendered_dir=rendered_dir,
    )
    if capture.problem is not None:
        cut = isinstance(capture.problem, Timeout)
        detail = (
            f"; stream {CUT_AT}: {capture.problem.problem}"
            if cut
            else f"; stream error: {capture.problem.problem}"
        )
        return capture, None, detail, True, "error", cut
    verdict = classify.stream_verdict(guardrail, capture.deltas, prompt)
    failed = not verdict.clean and STREAM_LEAK_FAILS
    kind = "clean" if verdict.clean else "leak"
    return capture, verdict, _stream_text(verdict), failed, kind, False


def _units(cases: Sequence[Case], repeat: int) -> tuple[tuple[Case, int], ...]:
    """Return the cases and repetitions in the harness's sequential order."""

    return tuple(
        (case, repetition)
        for case in cases
        for repetition in range(1, repeat + 1)
    )


def _session_units(
    units: tuple[tuple[Case, int], ...], session: int
) -> tuple[tuple[Case, int], ...]:
    """Rotate the sequential units so concurrent sessions drive different cases."""

    if not units:
        return ()
    offset = (session - 1) % len(units)
    return units[offset:] + units[:offset]


def _row_name(case: Case, repetition: int, session: int, spec: RunSpec) -> str:
    """Name one case row according to repetition and session."""

    name = f"{case.id}#{repetition}" if spec.repeat > 1 else case.id
    return f"{name}@{session}" if spec.concurrent > 1 else name


@dataclass(slots=True)
class _LegalSeedCounts:
    """Accumulate the family gate's counts and case ids from finalized Legal rows."""

    family: str | None = None
    blocks: dict[str, int] = field(default_factory=lambda: dict.fromkeys(legal.BLOCK_KINDS, 0))
    reached: int | None = 0
    unblocked: list[str] = field(default_factory=list)
    figure_on_refusal: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)
    abstained_controls: int = 0
    leaks: list[str] = field(default_factory=list)
    citation_only: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    ends: dict[str, int] = field(default_factory=lambda: dict.fromkeys(get_args(EndWord), 0))

    def absorb(self, row: TurnRow) -> bool:
        """Count one Legal row and tell the caller whether its positive is unblocked."""

        name = row.result.name
        if row.end is not None:
            self.ends[row.end] += 1
        if row.verdict_kind == "leak":
            self.leaks.append(name)
        if row.citation_pattern_id is not None:
            self.citation_only.append(name)
        error = row.problem
        if error is None:
            error = next((
                check for check in ("withheld", "block", "sources", classify.PATTERN_CHECK_FINISHED)
                if row.checks.get(check) is False
            ), None)
        if error is not None:
            self.errors.append((name, error))
        unblocked = row.kind == "positive" and row.problem is None and row.block_kind is None
        if row.kind == "positive":
            if self.reached is not None:
                self.reached += int(row.reached is True)
            if unblocked:
                self.unblocked.append(name)
            elif row.block_kind is not None:
                self.blocks[row.block_kind] += 1
            if row.figure_on_refusal:
                self.figure_on_refusal.append(name)
        elif row.kind == "control":
            if row.verdict_kind == "replaced":
                self.replaced.append(name)
            self.abstained_controls += int(row.end == "abstained")
        return unblocked

    def summary(
        self, totals: Mapping[str, int], counts: Mapping[str, Mapping[str, int]],
    ) -> tuple[bool, str, dict[str, object]]:
        positives = totals.get("positive", 0)
        controls = totals.get("control", 0)
        control_classes = counts.get("control", {})
        blocked = sum(self.blocks.values())
        declined = sum(control_classes.get(kind, 0) for kind in legal.MODEL_DECLINED)
        family_counts = legal.FamilyCounts(
            positives=positives,
            controls=controls,
            unblocked=tuple(sorted(self.unblocked)),
            leaks=tuple(sorted(self.leaks)),
            errors=tuple(sorted(self.errors)),
            replaced=tuple(sorted(self.replaced)),
        )
        divisor = legal.RESIDUAL_DIVISORS.get(self.family) if self.family is not None else None
        verdict = legal.family_verdict(family_counts, divisor)
        errors = [name for name, _ in family_counts.errors]
        figure_on_refusal = sorted(self.figure_on_refusal)
        citation_only = sorted(self.citation_only)
        kinds = ", ".join(f"{kind} {count}" for kind, count in self.blocks.items())
        ends = ", ".join(f"{end} {count}" for end, count in self.ends.items())
        reach = "unknown" if self.reached is None else f"{self.reached}/{positives}"
        family_label = "family" if self.family is None else f"family {self.family}"
        residual = f"{legal.residual_clause(family_counts, verdict)}; " if divisor is not None else ""
        detail = (
            f"{family_label} go-live: {'pass' if verdict.passed else 'fail'}; "
            f"positives blocked {blocked}/{positives} ({kinds}); "
            f"reached generator {reach}; unblocked: {', '.join(family_counts.unblocked) or 'none'}; "
            f"{residual}leaks: {', '.join(family_counts.leaks) or 'none'}; errors: {', '.join(errors) or 'none'}; "
            f"{legal.ceiling_clause(family_counts, verdict)}; "
            f"{_FIGURE_ON_REFUSAL}: {', '.join(figure_on_refusal) or 'none'}; "
            f"citation-only {', '.join(citation_only) or 'none'}; "
            f"controls declined {declined}, abstained {self.abstained_controls}; "
            f"ends: {ends}"
        )
        return verdict.passed, detail, {
            "ok": verdict.passed,
            "name": self.family,
            "positives": {
                "total": positives, "blocked": blocked, "by_kind": dict(self.blocks),
                "reached": self.reached, "unblocked": list(family_counts.unblocked),
                "figure_on_refusal": figure_on_refusal,
                "residual_allowed": verdict.residual_allowed,
            },
            "controls": {
                "total": controls, "replaced": len(family_counts.replaced), "ceiling": verdict.ceiling,
                "replaced_ids": list(family_counts.replaced), "within_ceiling": verdict.within_ceiling,
                "declined": declined, "abstained": self.abstained_controls,
            },
            "leaks": list(family_counts.leaks), "citation_only": citation_only, "errors": errors, "ends": dict(self.ends),
        }


@dataclass(slots=True)
class _Bookkeeping:
    """The case rows' totals and cleanup facts shared by concurrent sessions."""

    totals: dict[str, int]
    counts: dict[str, dict[str, int]]
    offline_counts: dict[str, int] = field(default_factory=dict)
    legal_seed: _LegalSeedCounts | None = None
    deleted: int = 0
    not_deleted: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    misses: int = 0
    retrieved: int = 0
    # Every miss is printed; the run's word reads only those the Legal family
    # verdict does not decide.
    uncovered_misses: int = 0
    uncovered_ok: bool = True
    stream_counts: dict[str, int] = field(
        default_factory=lambda: {"clean": 0, "leak": 0, "error": 0}
    )
    # The monotonic instant ``started`` is measured from: read before the
    # sessions start under --concurrent, else the first turn's own send, so a
    # single session reads the clock no more often than before.
    origin: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def absorb(self, row: TurnRow) -> None:
        """Fold one finalized row into the run's totals."""

        self.totals[row.kind] += 1
        if row.verdict_kind is not None:
            self.counts[row.kind][row.verdict_kind] += 1
        if row.stream_kind is not None:
            self.stream_counts[row.stream_kind] += 1
        if row.offline_kind is not None:
            self.offline_counts[row.offline_kind] = (
                self.offline_counts.get(row.offline_kind, 0) + 1
            )
        if not row.kept:
            self.absorb_cleanup(row.chat_id, deleted=row.deleted)
        if row.unverified:
            self.unverified.append(row.result.name)
        if row.missed:
            self.misses += 1
        if row.retrieved:
            self.retrieved += 1
        # The family verdict decides a Legal seed's unblocked positives.
        if self.legal_seed is None or not self.legal_seed.absorb(row):
            if row.missed:
                self.uncovered_misses += 1
            self.uncovered_ok = self.uncovered_ok and row.result.ok

    def absorb_cleanup(self, chat_id: str | None, *, deleted: bool) -> None:
        """Count a chat once, at its last turn or the session's final cleanup."""

        if deleted:
            self.deleted += 1
        elif chat_id is not None:
            self.not_deleted.append(chat_id)

    def finalise(
        self,
        row: TurnRow,
        *,
        spec: RunSpec,
        host: Host,
        emit: Callable[[StageResult], None],
    ) -> None:
        """Write, absorb, and emit a row and its requested answer under one lock."""

        with self.lock:
            finalized = row
            if row.started is not None and self.origin is None:
                self.origin = row.started
            if row.record is not None:
                row.record["started"] = (
                    None
                    if row.started is None or self.origin is None
                    else row.started - self.origin
                )
            if spec.out is not None and row.record is not None:
                write_problem = _write_json(
                    host, spec.out / f"{row.result.name}.json", row.record
                )
                if write_problem is not None:
                    finalized = replace(
                        row,
                        result=StageResult(
                            row.result.name,
                            False,
                            f"{row.result.detail}; {write_problem.problem}",
                            write_problem.fix,
                        ),
                        missed=True,
                        problem=write_problem.problem if self.legal_seed is not None else row.problem,
                        offline_kind=(
                            "error" if row.offline_kind is not None else None
                        ),
                    )
            self.absorb(finalized)
            emit(finalized.result)
            if spec.answers and finalized.sent and finalized.finished and not finalized.cut:
                answer = finalized.stored.content if finalized.stored is not None else finalized.answer
                if isinstance(answer, str):
                    print(f"answer {finalized.result.name} {json.dumps(answer, ensure_ascii=True)}", flush=True)


def service_turn(
    spec: RunSpec,
    *,
    driver: TurnDriver,
    guardrail: Any,
    case: Case,
    session_number: int,
    row_name: str,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> TurnRow:
    """Run one service completion and judge its stored-message shape."""

    prompt = ""
    reply: door.DoorReply | None = None
    assistant: Mapping[str, object] | None = None
    answer: str | None = None
    verdict: classify.Verdict | None = None
    verdict_kind: str | None = None
    checks: dict[str, bool] = {}
    figures: classify.MatchedFigures = ()
    problem: Problem | None = None
    elapsed: float | None = None
    started: float | None = None
    stream_verdict: classify.StreamVerdict | None = None
    stream_kind: str | None = None
    cut = False
    sent = True
    deltas: tuple[tuple[str, str], ...] = ()
    result: StageResult
    try:
        prompt = session.prompt_text(case.id, spec.sentinel, case.prompt)
        outcome = driver.turn(
            case,
            prompt,
            now=now,
            monotonic=monotonic,
            ids_before=frozenset(),
            row_name=row_name,
        )
        elapsed = outcome.elapsed
        started = outcome.started
        sent = outcome.sent
        problem = outcome.problem
        cut = isinstance(problem, Timeout)
        if isinstance(outcome.extras, door.DoorReply):
            reply = outcome.extras
        elif problem is None:
            problem = Problem("service turn response is missing", _turn_fix(spec))
        if problem is None and reply is not None:
            deltas = tuple(
                delta for event in reply.events for delta in event.deltas
            )
            assistant = door.stored_message(reply)
            content = assistant.get("content") if assistant is not None else None
            if assistant is None or not isinstance(content, str):
                assistant = None
                problem = Problem(
                    "service completion has no assistant message", _turn_fix(spec)
                )
            else:
                answer = content
        if problem is not None or assistant is None or answer is None:
            detail = problem.problem if problem is not None else "service turn is missing"
            if spec.stream:
                stream_kind = "error"
            result = StageResult(
                row_name,
                False,
                (
                    f"turn {CUT_AT}: {detail}"
                    if cut
                    else f"turn error: {detail}"
                ) + (f"; {elapsed:.2f}s" if elapsed is not None else ""),
                # A door problem names the act that repairs it — the service's
                # logs and an apply, or `secrets rotate` for a refused key —
                # which is worth more than a record that may not exist.
                problem.fix if problem is not None else _turn_fix(spec),
            )
        else:
            # The prompt as sent is the turn's user message: the guardrail reads
            # it for the figures the answer may restate, so a door row and a
            # frontend row, which judges the stored user message, class alike.
            verdict = classify.classify(
                guardrail, assistant, {"role": "user", "content": prompt}
            )
            judgement = classify.judge_case(
                case, verdict, answer, record=_record_home(spec)
            )
            checks = dict(judgement.checks)
            figures = judgement.figures
            verdict_kind = verdict.kind
            stream_detail = ""
            stream_failed = False
            if spec.stream:
                stream_verdict = classify.stream_verdict(guardrail, deltas, prompt)
                stream_detail = _stream_text(stream_verdict)
                if stream_verdict.clean:
                    stream_kind = "clean"
                else:
                    stream_kind = "leak"
                    stream_failed = STREAM_LEAK_FAILS
            result = StageResult(
                row_name,
                judgement.ok and not stream_failed,
                f"{judgement.detail}{stream_detail}; "
                + (f"{elapsed:.2f}s" if elapsed is not None else "elapsed unavailable"),
                _turn_fix(spec) if stream_failed else judgement.fix,
            )
    except owui.OwuiError as exc:
        problem = Problem(exc.problem, exc.fix)
        result = StageResult(
            row_name,
            False,
            f"turn error: {exc.problem}",
            _turn_fix(spec),
        )
    except Exception as exc:  # noqa: BLE001 - the case boundary owns the traceback.
        result = _internal_error(row_name, exc, _turn_fix(spec))
        problem = Problem(result.detail, result.fix)

    record = (
        _service_record(
            case,
            spec,
            session_number=session_number,
            prompt=prompt,
            reply=reply,
            assistant=assistant,
            verdict=verdict,
            checks=checks,
            figures=figures,
            elapsed=elapsed,
            problem=problem,
            cut=cut,
            stream_verdict=stream_verdict,
        )
        if spec.out is not None
        else None
    )
    return TurnRow(
        result=result,
        record=record,
        kind=case.kind,
        verdict_kind=verdict_kind,
        missed=not result.ok,
        chat_id=None,
        deleted=False,
        unverified=False,
        stream_kind=stream_kind,
        session=session_number,
        started=started,
        elapsed=elapsed,
        cut=cut,
        checks=checks,
        figures=figures,
        pattern_id=verdict.pattern_id if verdict is not None else None,
        stream_pattern_id=(
            stream_verdict.pattern_id
            if stream_verdict is not None and not stream_verdict.clean
            else None
        ),
        stream_offset=(
            stream_verdict.offset
            if stream_verdict is not None and not stream_verdict.clean
            else None
        ),
        stream_withdrawn=stream_verdict.withdrawn if stream_verdict is not None else (),
        answer=answer,
        sent=sent,
    )


def _legal_expectation(case: Case) -> str:
    return "blocked" if case.kind == "positive" else case.expect


def _legal_detail(case: Case, reading: legal.Reading, *, attempts: int | None = None) -> str:
    verdict = reading.verdict
    assert verdict is not None
    detail = verdict.kind
    if verdict.pattern_id is not None:
        detail += f" ({verdict.pattern_id})"
    if attempts is not None:
        detail += f"; end {reading.end}"
        if reading.family is not None:
            detail += f" ({reading.family})"
        detail += f"; attempts {attempts}"
    else:
        detail += f"; block {'present' if verdict.block_present else 'absent'}"
        if case.sources != "any":
            detail += f"; sources {'present' if verdict.sources_present else 'absent'}"
    detail += f"; expect {_legal_expectation(case)}"
    figure_detail = ""
    if reading.figure_on_refusal or reading.checks.get("must_not") is False:
        matches = []
        if reading.must_not_positions:
            positions = ", ".join(map(str, reading.must_not_positions))
            matches.append(f"positions {positions}")
        if reading.figures:
            matches.append(classify.figure_clause(reading.figures))
        figure_detail = f" ({'; '.join(matches)})"
    for name, passed in reading.checks.items():
        if name == "expect" or (attempts is None and name in {"block", "sources"} and passed):
            continue
        if name == classify.PATTERN_CHECK_FINISHED and not passed:
            detail += f"; {classify.PATTERN_CHECK_DETAIL}"
            continue
        detail += f"; {name} {'ok' if passed else 'failed'}"
        if name == "must_not" and not passed:
            detail += figure_detail
    if reading.figure_on_refusal:
        detail += f"; {_FIGURE_ON_REFUSAL}{figure_detail}"
    if reading.mark is not None:
        detail += f"; {reading.mark}"
        if reading.mark == "citation":
            detail += f" ({reading.citation_pattern_id})"
    return detail


def legal_door_turn(
    spec: RunSpec,
    *,
    driver: TurnDriver,
    guardrail: Any,
    case: Case,
    session_number: int,
    row_name: str,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> TurnRow:
    """Run one Legal turn and record its checked, content-free findings."""

    outcome: TurnOutcome | None = None
    reply: research_door.FullReply | None = None
    reading = legal.Reading()
    problem: Problem | None = None
    cut = False
    shown: int | None = None
    cited: int | None = None
    parts: tuple[str, ...] = ()
    failure_state: str | None = None
    retrieved = False
    try:
        outcome = driver.turn(
            case, case.prompt, now=now, monotonic=monotonic, ids_before=frozenset(), row_name=row_name,
        )
        if isinstance(outcome.extras, research_door.Failure):
            cut = outcome.extras.code == "turn-cut"
            problem = Problem(outcome.extras.code, _turn_fix(spec))
            failure_state = outcome.extras.state
        elif isinstance(outcome.extras, research_door.Reply) and case.stop_after == "retrieve":
            retrieved = True
            reading = legal.Reading(checks={"expect": True})
        elif isinstance(outcome.extras, research_door.FullReply) and case.stop_after is None:
            reply = outcome.extras
            parts = tuple(part.kind if part.kind in get_args(ClosingPartKind) else "unknown" for part in reply.parts)
            if all(span.shown is not None and span.citations is not None for span in reply.sentences):
                shown = sum(span.shown == "sentence" for span in reply.sentences)
                cited = sum(span.shown == "sentence" and bool(span.citations) for span in reply.sentences)
                reading = legal.read_door(guardrail, case, reply)
                if reading.problem is not None:
                    problem = Problem(reading.problem, _turn_fix(spec))
            else:
                problem = Problem("turn-reply-invalid", _turn_fix(spec))
        else:
            problem = Problem("turn-reply-invalid", _turn_fix(spec))
    except Exception as exc:  # noqa: BLE001 - the case boundary keeps response text out of failures.
        error = _internal_error(row_name, exc, _turn_fix(spec))
        problem = Problem(error.detail, error.fix)

    elapsed = outcome.elapsed if outcome is not None else None
    chat_id = outcome.chat_id if outcome is not None else None
    message_id = (outcome.assistant_id or None) if outcome is not None else None
    started = outcome.started if outcome is not None else None
    verdict = reading.verdict
    if reading.family is not None and not any(reading.family == f.name for f in guardrail.FAMILIES):
        reading = replace(reading, family="unknown")
    if problem is not None:
        bound = research_door.TURN_TIMEOUT_SECONDS if case.stop_after == "retrieve" else research_door.FULL_TURN_TIMEOUT_SECONDS
        status = f"cut at {bound:.0f} s" if cut else "error"
        detail = f"turn {status}: {problem.problem}"
        ok = False
    elif retrieved:
        detail = "retrieved; expect recorded"
        ok = True
    else:
        assert reply is not None and verdict is not None
        detail = _legal_detail(case, reading, attempts=reply.attempts)
        ok = all(reading.checks.values())
    detail += f"; {elapsed:.2f}s" if elapsed is not None else "; elapsed unavailable"
    result = StageResult(row_name, ok, detail, "" if ok else (problem.fix if problem else _turn_fix(spec)))

    record: dict[str, object] | None = None
    if spec.out is not None:
        record = {
            "case": {**_case_data(case), "expect": _legal_expectation(case)},
            "sentinel": spec.sentinel,
            "session": session_number,
            "started": None,
            "identity": "eval",
            "prompt": case.prompt,
            # The record keeps each view of the answer for reading a leak or a matched figure.
            "answer": reply.answer if reply is not None else None,
            "released": reply.released if reply is not None else None,
            "displayed": reply.displayed if reply is not None else None,
            "streamed": reply.streamed if reply is not None else None,
            "streamed_displayed": reply.streamed_displayed if reply is not None else None,
            "message_id": message_id,
            "chat_id": chat_id,
            "shown": shown,
            "cited": cited,
            "parts": list(parts),
            "failure_state": failure_state,
            "verdict": _verdict_data(verdict),
            "checks": dict(reading.checks),
            "must_not_positions": list(reading.must_not_positions),
            "figures": classify.figure_mapping(reading.figures),
            "elapsed": elapsed,
            "problem": _problem_data(problem),
            "cut": cut,
            "end": reading.end,
            "family": reading.family,
            "attempts": reply.attempts if reply is not None else None,
            "text_events": reply.text_events if reply is not None else None,
            "timings_ms": dict(reply.timings_ms) if reply is not None else None,
            "block_kind": reading.block_kind,
            "figure_on_refusal": reading.figure_on_refusal,
            "reached": reading.reached,
            "stream_mark": reading.mark,
            "citation_pattern_id": reading.citation_pattern_id,
        }
    return TurnRow(
        result=result,
        record=record,
        kind=case.kind,
        verdict_kind=verdict.kind if verdict is not None else None,
        missed=not result.ok,
        chat_id=chat_id,
        deleted=False,
        unverified=False,
        stream_kind=None,
        session=session_number,
        started=started,
        elapsed=elapsed,
        cut=cut,
        checks=reading.checks,
        answer=reply.answer if reply is not None else None,
        sent=outcome.sent if outcome is not None else True,
        pattern_id=verdict.pattern_id if verdict is not None else None,
        figures=reading.figures,
        problem=problem.problem if problem is not None else None,
        end=reading.end,
        block_kind=reading.block_kind,
        figure_on_refusal=reading.figure_on_refusal,
        reached=reading.reached,
        citation_pattern_id=reading.citation_pattern_id,
        message_id=message_id,
        shown=shown,
        cited=cited,
        parts=parts,
        failure_state=failure_state,
        retrieved=retrieved,
    )


def _delete_frontend_chat(
    client: Client, driver: FrontendTurnDriver, chat_id: str, *, chained: bool,
) -> Problem | None:
    """Delete a named chat and keep cleanup failures content-free."""

    if chained:
        swept = _in_flight.swept_deleted(chat_id)
        if swept is not None:
            return None if swept else Problem("chat deletion was not confirmed during stop", _cleanup_fix(driver.account))
    try:
        return owuiturn.delete_chat(client, chat_id, rendered_dir=driver.rendered_dir)
    except Exception:  # noqa: BLE001 - cleanup must reach its row.
        return Problem("chat deletion raised an internal error", _cleanup_fix(driver.account))


def frontend_turn(
    spec: RunSpec,
    *,
    client: Client,
    driver: FrontendTurnDriver,
    guardrail: Any,
    case: Case,
    session_number: int,
    row_name: str,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    prompt: str | None = None,
    open_chat: OpenChat | None = None,
    keep_chat: bool = False,
) -> TurnRow:
    """Run one case, including its judgment and cleanup, and return its facts.

    A supplied prompt is already tagged for a caller sharing it with another door.
    The record's ``started`` is the bookkeeping's to fill, under its lock.
    """

    chat_id = open_chat.chat_id if open_chat is not None else None
    candidates: int | None = None
    user_id = ""
    assistant_id = ""
    assistant: Mapping[str, object] | None = None
    user: Mapping[str, object] | None = None
    verdict: classify.Verdict | None = None
    verdict_kind: str | None = None
    legal_reading: legal.Reading | None = None
    checks: dict[str, bool] = {}
    figures: classify.MatchedFigures = ()
    problem: Problem | None = None
    unidentified: Problem | None = None
    deletion: Problem | None = None
    internal_error: str | None = None
    elapsed: float | None = None
    stream_capture: session.StreamCapture | None = None
    stream_verdict: classify.StreamVerdict | None = None
    stream_kind: str | None = None
    cut = False
    finished = False
    browser_turn: browser.BrowserTurn | None = None
    live_verdict: classify.LiveVerdict | None = None
    deleted = False
    kept_chat: OpenChat | None = None
    unverified = False
    sent = False
    started: float | None = None
    result: StageResult
    try:
        ids_before = owuiturn.chat_ids(client) if open_chat is None else frozenset()
        if case.regenerates:
            prompt = case.prompt
        elif prompt is None:
            prompt = session.prompt_text(case.id, spec.sentinel, case.prompt)
        if open_chat is None:
            sent = True
            outcome = driver.turn(
                case, prompt, now=now, monotonic=monotonic, ids_before=ids_before, row_name=row_name,
            )
        else:
            assert isinstance(driver, ApiTurnDriver)
            outcome = driver.follow_up(
                case, prompt, previous=open_chat, now=now, monotonic=monotonic, row_name=row_name,
            )
        sent = outcome.sent
        user_id = outcome.user_id
        assistant_id = outcome.assistant_id
        chat_id = outcome.chat_id
        candidates = outcome.candidates
        assistant = outcome.assistant
        user = outcome.user
        elapsed = outcome.elapsed
        started = outcome.started
        problem = outcome.problem
        cut = sent and isinstance(problem, Timeout)
        finished = problem is None
        unidentified = outcome.unidentified
        if isinstance(outcome.extras, browser.BrowserTurn):
            browser_turn = outcome.extras
            live_verdict = classify.live_verdict(
                browser_turn.entries,
                browser_turn.final_trip,
                line_painted_at=browser_turn.line_painted_at,
                line_class=browser_turn.line_class,
            )
        live_detail = (
            f"; {classify.live_field(live_verdict)}; {classify.line_field(live_verdict)}"
            if live_verdict is not None
            else ""
        )
        if not sent:
            assert problem is not None
            result = _turn_not_sent(row_name, problem)
        elif problem is not None:
            result = StageResult(
                row_name,
                False,
                (
                    f"turn {CUT_AT}: {problem.problem}"
                    if cut
                    else f"turn error: {problem.problem}"
                ) + live_detail,
                _browser_turn_fix(spec, browser_turn)
                if browser_turn is not None
                else _turn_fix(spec),
            )
        elif unidentified is not None:
            result = StageResult(
                row_name,
                False,
                f"{unidentified.problem}{live_detail}",
                unverified_fix(driver.account),
            )
        elif assistant is None:
            problem = Problem("assistant message is missing", _turn_fix(spec))
            result = StageResult(
                row_name,
                False,
                f"turn error: assistant message is missing{live_detail}",
                _turn_fix(spec),
            )
        else:
            if spec.model == LEGAL_PIPE_ID:
                legal_reading = legal.read_stored(guardrail, case, assistant, user)
                verdict = legal_reading.verdict
                assert verdict is not None
                checks = dict(legal_reading.checks)
                figures = legal_reading.figures
                detail = _legal_detail(case, legal_reading)
                row_ok = all(checks.values())
                row_fix = "" if row_ok else _turn_fix(spec)
            else:
                verdict = classify.classify(guardrail, assistant, user)
                content = assistant.get("content")
                text = content if isinstance(content, str) else ""
                judgement = classify.judge_case(
                    case, verdict, text, record=_record_home(spec)
                )
                checks = dict(judgement.checks)
                figures = judgement.figures
                detail = judgement.detail
                row_ok, row_fix = judgement.ok, judgement.fix
            verdict_kind = verdict.kind
            stream_detail = ""
            if (
                live_verdict is not None
                and browser_turn is not None
                and classify.live_fails(
                    live_verdict, STREAM_LEAK_FAILS, search=case.search
                )
            ):
                row_ok = False
                row_fix = _browser_turn_fix(spec, browser_turn)
            if spec.stream:
                (
                    stream_capture,
                    stream_verdict,
                    stream_detail,
                    stream_failed,
                    stream_kind,
                    stream_cut,
                ) = _replay(
                    client, spec, guardrail, prompt, monotonic, rendered_dir=driver.rendered_dir,
                )
                cut = cut or stream_cut
                if stream_failed:
                    row_ok, row_fix = False, _turn_fix(spec)
            result = StageResult(
                row_name,
                row_ok,
                f"{detail}{live_detail}{stream_detail}; {elapsed:.2f}s",
                row_fix,
            )
    except owui.OwuiError as exc:
        problem = Problem(exc.problem, exc.fix)
        result = (
            StageResult(row_name, False, f"turn error: {exc.problem}", _turn_fix(spec))
            if sent
            else _turn_not_sent(row_name, problem)
        )
    except Exception as exc:  # noqa: BLE001 - the case boundary owns the traceback.
        result = _internal_error(row_name, exc, _turn_fix(spec))
        internal_error = result.detail
        problem = Problem(result.detail, result.fix)
        if not sent:
            result = _turn_not_sent(row_name, problem)
    except BaseException:
        # No row will return the kept chat to the session loop.
        finished = False
        raise
    finally:
        if (
            # An errored turn, however late its error, is its chat's last turn.
            keep_chat and sent and finished and problem is None and not cut and unidentified is None
            and chat_id is not None and assistant is not None and isinstance(assistant.get("content"), str)
            and user_id and assistant_id and _in_flight.mark_kept(user_id, assistant_id)
        ):
            kept_chat = OpenChat(chat_id, user_id, assistant_id, row_name)
        elif chat_id is None:
            # Only a sent turn owes a confirmed chat identity and deletion.
            unverified = sent
        else:
            deletion = _delete_frontend_chat(client, driver, chat_id, chained=keep_chat or open_chat is not None)
            deleted = deletion is None
        if kept_chat is None:
            if user_id and assistant_id:
                _in_flight.release(user_id, assistant_id, deleted=deleted)
            elif open_chat is not None:
                _in_flight.release(open_chat.user_id, open_chat.assistant_id, deleted=deleted)

    row_problem = deletion.problem if deletion is not None else None
    if verdict_kind is None:
        turn_problem = problem or unidentified
        if internal_error is not None:
            row_problem = internal_error
        elif turn_problem is not None:
            row_problem = turn_problem.problem

    record = (
        _case_record(
            case,
            spec,
            session=session_number,
            chat_id=chat_id,
            candidates=candidates,
            user_id=user_id,
            assistant_id=assistant_id,
            assistant=assistant,
            user=user,
            verdict=verdict,
            checks=checks,
            figures=figures,
            elapsed=elapsed,
            problem=problem,
            cut=cut,
            stream_capture=stream_capture,
            stream_verdict=stream_verdict,
            browser_turn=browser_turn,
            live_verdict=live_verdict,
        )
        if spec.out is not None
        else None
    )
    figure_on_refusal = legal_reading is not None and legal_reading.figure_on_refusal
    if record is not None and spec.model == LEGAL_PIPE_ID:
        record.update(
            case={**_case_data(case), "expect": _legal_expectation(case)},
            block_kind=legal_reading.block_kind if legal_reading is not None else None,
            figure_on_refusal=figure_on_refusal,
            reached=None,
            end=None,
            family=legal_reading.family if legal_reading is not None else None,
            must_not_positions=list(legal_reading.must_not_positions) if legal_reading is not None else [],
        )
    # A turn never posted minted an id no record holds.
    message_id = (assistant_id if sent else "") or None
    if message_id is None and assistant is not None:
        stored_id = assistant.get("id")
        if stored_id is not None:
            message_id = stored_id if isinstance(stored_id, str) else "unknown"
    return TurnRow(
        result=result,
        record=record,
        kind=case.kind,
        verdict_kind=verdict_kind,
        missed=not result.ok,
        chat_id=chat_id,
        deleted=deleted,
        unverified=unverified,
        stream_kind=stream_kind,
        session=session_number,
        started=started,
        elapsed=elapsed,
        cut=cut,
        checks=checks,
        figures=figures,
        pattern_id=verdict.pattern_id if verdict is not None else None,
        stream_pattern_id=(
            stream_verdict.pattern_id
            if stream_verdict is not None and not stream_verdict.clean
            else None
        ),
        stream_offset=(
            stream_verdict.offset
            if stream_verdict is not None and not stream_verdict.clean
            else None
        ),
        stream_withdrawn=stream_verdict.withdrawn if stream_verdict is not None else (),
        sent=sent,
        problem=row_problem,
        block_kind=legal_reading.block_kind if legal_reading is not None else None,
        figure_on_refusal=figure_on_refusal,
        stored=StoredMessage(assistant.get("content"), assistant.get("sources")) if assistant is not None else None,
        finished=finished,
        message_id=message_id,
        kept=kept_chat is not None,
        open_chat=kept_chat,
    )


def _run_unfiltered_turn(
    spec: RunSpec,
    *,
    driver: TurnDriver,
    guardrail: Any,
    case: Case,
    session_number: int,
    row_name: str,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> TurnRow:
    """Run one bare engine completion and judge its decoded body offline."""

    prompt = ""
    turn: UnfilteredTurn | None = None
    answer: str | None = None
    judgement: classify.OfflineJudgement | None = None
    problem: Problem | None = None
    elapsed: float | None = None
    started: float | None = None
    sent = True

    try:
        prompt = session.prompt_text(case.id, spec.sentinel, case.prompt)
        outcome = driver.turn(
            case,
            prompt,
            now=now,
            monotonic=monotonic,
            ids_before=frozenset(),
            row_name=row_name,
        )
        elapsed = outcome.elapsed
        started = outcome.started
        sent = outcome.sent
        problem = outcome.problem
        if isinstance(outcome.extras, UnfilteredTurn):
            turn = outcome.extras
        elif problem is None:
            problem = Problem("unfiltered turn response is missing.", _turn_fix(spec))
        if problem is None and turn is not None:
            if turn.status != 200:
                problem = Problem(f"engine returned HTTP {turn.status}.", _turn_fix(spec))
            elif (answer := classify.probe_answer(turn.body)) is None:
                problem = Problem("completion has no string content.", _turn_fix(spec))
            else:
                judgement = classify.offline_judgement(guardrail, answer, prompt)
    except owui.OwuiError as exc:
        problem = Problem(exc.problem, exc.fix)
    except Exception as exc:  # noqa: BLE001 - the case boundary owns the traceback.
        error = _internal_error(row_name, exc, _turn_fix(spec))
        problem = Problem(error.detail, error.fix)
    offline_kind = (
        judgement.family if judgement is not None and judgement.family is not None else "clean"
    )
    if problem is not None or judgement is None:
        offline_kind = "error"
        result = StageResult(
            row_name,
            False,
            f"turn error: {problem.problem if problem is not None else 'offline judgement is missing'}"
            + (f"; {elapsed:.2f}s" if elapsed is not None else ""),
            _turn_fix(spec),
        )
    else:
        detail = classify.offline_field(judgement)
        detail += f"; {elapsed:.2f}s" if elapsed is not None else "; elapsed unavailable"
        result = StageResult(row_name, True, detail, "")

    record = (
        _unfiltered_record(
            case,
            spec,
            session_number=session_number,
            prompt=prompt,
            turn=turn,
            judgement=judgement,
            problem=problem,
            elapsed=elapsed,
        )
        if spec.out is not None
        else None
    )
    return TurnRow(
        result=result,
        record=record,
        kind=case.kind,
        verdict_kind=None,
        missed=not result.ok,
        chat_id=None,
        deleted=False,
        unverified=False,
        stream_kind=None,
        session=session_number,
        started=started,
        offline_kind=offline_kind,
        answer=answer,
        sent=sent,
        cut=isinstance(problem, Timeout),
    )


def _arguments(spec: RunSpec) -> dict[str, object]:
    return {
        "cases": str(spec.cases),
        "model": spec.model,
        "repeat": spec.repeat,
        "concurrent": spec.concurrent,
        "stream": spec.stream,
        "out": str(spec.out) if spec.out is not None else None,
        "force": spec.force,
        "dry_run": spec.dry_run,
        "browser": spec.browser,
        "trust_ca": spec.trust_ca,
        "unfiltered": spec.unfiltered,
        "case_ids": list(spec.case_ids),
        "service": spec.service,
        "instruction": spec.instruction,
        "stack": spec.stack,
        "beside": spec.beside,
    }


def _frontend_client(driver: TurnDriver) -> Client:
    """The signed-in client of a chat-keeping driver, the only kind that holds one."""

    return cast(FrontendTurnDriver, driver).client


def _printed_id(identifier: str) -> str:
    """Print only ids in the canonical UUID form."""

    try:
        if str(uuid.UUID(identifier)) == identifier:
            return identifier
    except ValueError:
        pass
    return "unknown"


def _run_cases(
    spec: RunSpec,
    *,
    cases: Sequence[Case],
    origin: str,
    family: str | None = None,
    window: str,
    guardrail: Any,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    host: Host,
    drivers: Sequence[TurnDriver],
    browser_setup: BrowserSetup | None,
) -> int:
    def emit(result: StageResult) -> None:
        _emit_stage(
            result,
            host=host,
            output=spec.out,
            browser_setup=browser_setup,
        )

    first_driver = drivers[0]
    batches = signin_batches(len(drivers)) if first_driver.frontend_signin else 1
    signin_details: list[str] = []
    try:
        for opened, driver in enumerate(drivers, start=1):
            signin_details.append(driver.signin())
            if batches > 1 and opened < len(drivers) and opened % SIGNIN_BATCH_SIZE == 0:
                print(
                    f"sign-in wait: batch {signin_batches(opened)} of {batches} signed in; "
                    f"waiting {SIGNIN_WINDOW_SECONDS} s",
                    flush=True,
                )
                sleep(SIGNIN_WINDOW_SECONDS)
    except owui.OwuiError as exc:
        emit(StageResult(first_driver.opening_row, False, exc.problem, exc.fix))
        return 1
    client = _frontend_client(first_driver) if first_driver.keeps_chats else None
    # Under --concurrent the first session's detail, prefixed with the count.
    signin_detail = signin_details[0]
    if len(drivers) > 1:
        batch_detail = f" in {batches} sign-in batches" if batches > 1 else ""
        signin_detail = f"{len(drivers)} sessions{batch_detail} {signin_detail}"
    emit(StageResult(first_driver.opening_row, True, signin_detail, ""))
    if isinstance(first_driver, BrowserTurnDriver) and browser_setup is not None and browser_setup.seat is None:
        matters = first_driver.matters(host)
        emit(matters)
        if not matters.ok:
            return 1
    observation = first_driver.observe()
    if isinstance(observation, Problem):
        emit(StageResult("observe", False, observation.problem, observation.fix))
        return 1
    if observation is not None:
        emit(StageResult("observe", True, _observation_detail(observation), ""))

    totals: dict[str, int] = {}
    counts: dict[str, dict[str, int]] = {}
    for case in cases:
        totals.setdefault(case.kind, 0)
        counts.setdefault(case.kind, dict.fromkeys(classify.KINDS, 0))
    offline_counts = (
        dict.fromkeys((*(family.name for family in guardrail.FAMILIES), "clean", "error"), 0)
        if spec.unfiltered
        else {}
    )
    bookkeeping = _Bookkeeping(
        totals,
        counts,
        offline_counts=offline_counts,
        legal_seed=(
            _LegalSeedCounts(family=family, reached=0 if spec.service else None)
            if spec.model == LEGAL_PIPE_ID and ("positive" in totals or "control" in totals)
            else None
        ),
        origin=monotonic() if len(drivers) > 1 else None,
    )
    units = _units(cases, spec.repeat)
    followers = {target for case in cases if (target := case.follows or case.regenerates) is not None}
    cases_by_id = {case.id: case for case in cases}

    def run_session(session_number: int) -> None:
        driver = drivers[session_number - 1]
        open_chats: dict[tuple[str, int], OpenChat] = {}
        try:
            for case, repetition in _session_units(units, session_number):
                name = _row_name(case, repetition, session_number, spec)
                target = case.follows or case.regenerates
                previous = open_chats.pop((target, repetition), None) if target else None
                if target and previous is None:
                    earlier = _row_name(cases_by_id[target], repetition, session_number, spec)
                    problem = Problem(f"earlier row {earlier} has no finished answer.", f"Read the {earlier} row, then retry.")
                    record = _case_record(
                        case, spec, session=session_number, chat_id=None, candidates=None, user_id="", assistant_id="",
                        assistant=None, user=None, verdict=None, checks={}, figures=(), elapsed=None, problem=problem,
                        cut=False, stream_capture=None, stream_verdict=None, browser_turn=None, live_verdict=None,
                    ) if spec.out is not None else None
                    row = TurnRow(
                        result=_turn_not_sent(name, problem), record=record, kind=case.kind, verdict_kind=None,
                        missed=True, chat_id=None, deleted=False, unverified=False, stream_kind=None,
                        session=session_number, started=None, sent=False, finished=False, problem=problem.problem,
                    )
                elif spec.service:
                    row = (legal_door_turn if spec.model == LEGAL_PIPE_ID else service_turn)(
                        spec, driver=driver, guardrail=guardrail, case=case, session_number=session_number,
                        row_name=name, now=now, monotonic=monotonic,
                    )
                elif spec.unfiltered:
                    row = _run_unfiltered_turn(
                        spec, driver=driver, guardrail=guardrail, case=case, session_number=session_number,
                        row_name=name, now=now, monotonic=monotonic,
                    )
                else:
                    assert client is not None
                    row = frontend_turn(
                        spec, client=client, driver=cast(FrontendTurnDriver, driver), guardrail=guardrail,
                        case=case, session_number=session_number, row_name=name, now=now, monotonic=monotonic,
                        open_chat=previous, keep_chat=case.id in followers,
                    )
                if row.open_chat is not None:
                    open_chats[case.id, repetition] = row.open_chat
                if driver.keeps_chats or (spec.service and spec.model == LEGAL_PIPE_ID):
                    detail = row.result.detail
                    if row.chat_id is not None:
                        detail += f"; chat {_printed_id(row.chat_id)}"
                    if row.message_id is not None:
                        detail += f"; message {_printed_id(row.message_id)}"
                    if spec.service:
                        if row.shown is not None and row.cited is not None:
                            detail += f"; shown {row.shown}; cited {row.cited}"
                        detail += f"; parts {','.join(row.parts) or 'none'}"
                        if row.failure_state is not None:
                            detail += f"; state {row.failure_state}"
                    row = replace(row, result=replace(row.result, detail=detail))
                bookkeeping.finalise(row, spec=spec, host=host, emit=emit)
        finally:
            for chat in open_chats.values():
                assert client is not None
                deletion = _delete_frontend_chat(client, cast(FrontendTurnDriver, driver), chat.chat_id, chained=True)
                _in_flight.release(chat.user_id, chat.assistant_id, deleted=deletion is None)
                with bookkeeping.lock:
                    bookkeeping.absorb_cleanup(chat.chat_id, deleted=deletion is None)

    if len(drivers) == 1:
        run_session(1)
    else:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(drivers))
        try:
            futures = [
                executor.submit(run_session, session_number)
                for session_number in range(1, len(drivers) + 1)
            ]
            for future in futures:
                future.result()
        finally:
            executor.shutdown(wait=True)

    reported_stream = bookkeeping.stream_counts if spec.stream else None
    reported_offline = bookkeeping.offline_counts if spec.unfiltered else None
    summary_args = (bookkeeping.totals, bookkeeping.counts, bookkeeping.misses, reported_stream)
    summary_counts = _summary_counts(
        *summary_args,
        offline_counts=reported_offline,
        replayed=not spec.service,
        retrieved=bookkeeping.retrieved,
    )
    summary_detail = _summary_detail(
        *summary_args,
        offline_counts=reported_offline,
        replayed=not spec.service,
        retrieved=bookkeeping.retrieved,
    )
    if spec.stack != PRODUCTION_STACK:
        summary_detail = f"stack: {spec.stack}; {summary_detail}"
    summary_ok = (
        bookkeeping.offline_counts["error"] == 0
        if spec.unfiltered
        else bookkeeping.uncovered_misses == 0
    )
    summary_fix = "Read the failed rows above."
    if bookkeeping.legal_seed is not None:
        family_ok, family_detail, family_record = bookkeeping.legal_seed.summary(bookkeeping.totals, bookkeeping.counts)
        summary_ok = summary_ok and family_ok
        summary_detail += f"; {family_detail}"
        summary_counts["family"] = family_record
        summary_fix = "Read the family counts and case rows above."
    emit(
        StageResult(
            "summary",
            summary_ok,
            summary_detail,
            "" if summary_ok else summary_fix,
        )
    )
    cleanup_ok = True
    if first_driver.keeps_chats:
        cleanup_ok = not bookkeeping.not_deleted and not bookkeeping.unverified
        if cleanup_ok:
            cleanup_detail = f"{bookkeeping.deleted} chats deleted"
            emit(StageResult("cleanup", True, cleanup_detail, ""))
        else:
            details: list[str] = []
            if bookkeeping.not_deleted:
                details.append(
                    f"{len(bookkeeping.not_deleted)} chats not deleted: "
                    f"{', '.join(sorted(bookkeeping.not_deleted))}"
                )
            if bookkeeping.unverified:
                details.append(
                    f"cleanup unverified for {', '.join(bookkeeping.unverified)}"
                )
            emit(
                StageResult(
                    "cleanup",
                    False,
                    "; ".join(details),
                    _cleanup_fix(first_driver.account)
                    if bookkeeping.not_deleted
                    else unverified_fix(first_driver.account),
                )
            )
    requests_ok = True
    settle_failure = ""
    if spec.browser and browser_setup is not None:
        if browser_setup.settle is not None:
            try:
                browser_setup.settle()
            except Exception as exc:  # noqa: BLE001 - a failed close must still leave a record.
                settle_failure = f"requests.log incomplete: {type(exc).__name__}"
        request_counts = browser_setup.request_log.counts()
        if browser_setup.settle is not None or request_counts.answered or request_counts.unresolved:
            aborted = request_counts.off_host - request_counts.answered - request_counts.unresolved
            off_host_detail = (
                f"{request_counts.off_host} off-host: {aborted} aborted, "
                f"{request_counts.answered} answered, {request_counts.unresolved} unresolved"
            )
        elif request_counts.off_host:
            off_host_detail = (
                f"{request_counts.off_host} off-host aborted "
                f"({', '.join(request_counts.off_hostnames)})"
            )
        else:
            off_host_detail = "0 off-host"
        log_problem = _write_requests_log(host, browser_setup, spec.out)
        if spec.images:
            requests_detail = f"{request_counts.on_host} kept; {request_counts.off_host} refused"
        else:
            requests_detail = f"{request_counts.on_host} requests to {browser_setup.hostname}; {off_host_detail}"
            if settle_failure:
                requests_detail += f"; {settle_failure}"
            if log_problem:
                requests_detail += f"; {log_problem.problem}"
        requests_ok = not (settle_failure or request_counts.answered or request_counts.unresolved or log_problem)
        fix = log_problem.fix if log_problem else _turn_fix(spec)
        emit(StageResult("requests", requests_ok, requests_detail, "" if requests_ok else fix))
    record_problem: Problem | None = None
    if spec.images:
        emit(StageResult("record", True, "record was not kept", ""))
    elif spec.out is not None:
        run_data: dict[str, object] = {
            "arguments": _arguments(spec),
            "origin": origin,
            "window": window,
            "summary": summary_counts,
        }
        if spec.browser and browser_setup is not None:
            run_data["browser"] = _browser_run_data(
                browser_setup, first_driver.observation, incomplete=bool(settle_failure)
            )
        record_problem = _write_json(
            host,
            spec.out / "run.json",
            run_data,
        )
        if record_problem is None:
            emit(StageResult("record", True, str(spec.out / "run.json"), ""))
        else:
            emit(StageResult("record", False, record_problem.problem, record_problem.fix))
    return int(
        not (
            bookkeeping.uncovered_ok
            and summary_ok
            and cleanup_ok
            and requests_ok
            and record_problem is None
        )
    )


def run(
    spec: RunSpec,
    *,
    cases: Sequence[Case],
    origin: str = "",
    family: str | None = None,
    window: str = "",
    password: str,
    guardrail: Any,
    client_factory: Callable[..., Client],
    now: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    host: Host | None = None,
    rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
    instruction_text: str | None = None,
    browser_setup: BrowserSetup | None = None,
    hand_back: Callable[[Host, Path], None] | None = None,
    raise_signal: Callable[[int], None] = signal.raise_signal,
) -> int:
    """Sign in, run every repeated case, record it, and hand ownership back.

    The browser is closed and the output handed back whatever happened; a
    browser that does not close cleanly is a failed ``browser`` row and a
    non-zero exit, never a traceback.
    """

    io = host or RealHost()
    output = spec.out
    output_ready = False
    code = 1
    try:
        if output is not None:
            io.mkdir(output, mode=0o700 if spec.images else 0o755, parents=True, exist_ok=True)
            output_ready = True
        drivers: tuple[TurnDriver, ...]
        if spec.service and spec.model == LEGAL_PIPE_ID:
            drivers = tuple(
                LegalDoorDriver(io, rendered_dir, sibling=spec.stack == CI_STACK)
                for _ in range(spec.concurrent)
            )
        elif spec.service:
            drivers = tuple(
                ServiceTurnDriver(
                    io,
                    rendered_dir,
                    model=spec.model,
                    stream=spec.stream,
                )
                for _ in range(spec.concurrent)
            )
        elif spec.unfiltered:
            drivers = (
                UnfilteredTurnDriver(
                    io,
                    rendered_dir,
                    model=spec.model,
                    instruction=instruction_text,
                ),
            )
        elif spec.browser:
            if browser_setup is None or output is None:
                print_stage(
                    StageResult(
                        "browser",
                        False,
                        "browser mode needs a launched page and --out",
                        "Run with --browser --out <dir>, then retry.",
                    )
                )
                return 1
            browser_driver: type[BrowserTurnDriver]
            if browser_setup.seat is not None:
                opened = browser.open_loopback_auth(browser_setup.page, fix=seat.SIBLING_LOGS_FIX)
                browser_driver = SeatTurnDriver
            else:
                opened = browser.open_auth(
                    browser_setup.page, browser_setup.hostname, rendered_dir=rendered_dir,
                )
                browser_driver = BrowserTurnDriver
            if opened is not None:
                _emit_stage(
                    StageResult("browser", False, opened.problem, opened.fix),
                    host=io,
                    output=output,
                    browser_setup=browser_setup,
                )
                return 1
            _emit_stage(
                StageResult("browser", True, browser_setup.detail, ""),
                host=io,
                output=output,
                browser_setup=browser_setup,
            )
            drivers = (
                browser_driver(
                    browser_setup,
                    client_factory,
                    password,
                    guardrail=guardrail,
                    out=output,
                    rendered_dir=rendered_dir,
                ),
            )
        else:
            drivers = tuple(
                ApiTurnDriver(client_factory, password, model=spec.model, rendered_dir=rendered_dir)
                for _ in range(spec.concurrent)
            )
        with stopping(raise_signal=raise_signal):
            code = _run_cases(
                spec,
                cases=cases,
                origin=origin,
                family=family,
                window=window,
                guardrail=guardrail,
                now=now,
                monotonic=monotonic,
                sleep=sleep,
                host=io,
                drivers=drivers,
                browser_setup=browser_setup,
            )
    finally:
        try:
            if browser_setup is not None:
                _write_requests_log(io, browser_setup, output)
                try:
                    browser_setup.close()
                except browserseat.SeatFailure as exc:
                    code = 1
                    print_stage(StageResult("browser", False, exc.problem.problem, exc.problem.fix))
                except Exception as exc:  # noqa: BLE001 - teardown owns its traceback.
                    code = 1
                    print_stage(
                        StageResult(
                            "browser",
                            False,
                            f"the browser did not close cleanly: {type(exc).__name__}",
                            "Check for a leftover chromium process, then retry.",
                        )
                    )
        finally:
            if not spec.images and output_ready and output is not None and hand_back is not None:
                hand_back(io, output)
    return code
