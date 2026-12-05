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
from typing import Any, Final, Protocol, cast

from gideon.evaluation.turns import browser, chromium, classify, door, session
from gideon.evaluation.turns.cases import CASE_KINDS, Case
from gideon.host import engine, owui, owuiturn
from gideon.host.owui import Client
from gideon.host.render.ci import PRODUCTION_STACK
from gideon.host.render.engine import GENERATOR
from gideon.host.render.owui import EVAL_IDENTITY, GENERAL_MODEL_ID
from gideon.host.report import Problem, StageResult, Timeout, print_stage
from gideon.host.sysio import Host, PathLike, RealHost

# This whole-turn bound covers every driver: the managed-turn socket, the door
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
# each, joined the guardrail sample's twelve. The harness's daytime guard and
# eval run's window waiver both read it. A browser turn counts
# BROWSER_ENGINE_CALLS_PER_TURN engine calls, a Legal turn
# LEGAL_ENGINE_CALLS_PER_TURN.
SMOKE_TURNS: Final[int] = 30
# A frontend page's turn sends the answer, then the page's title and tag tasks
# (follow-ups are rendered off in render/owui.py); the API mode's managed turn
# sends no background tasks. The starting value reflects 65 engine calls for
# 24 completions, or 62 over 21 browser turns.
# Correct it from the engine access log's POST /v1/chat/completions lines over a
# run's span, divided by that run's browser turns.
BROWSER_ENGINE_CALLS_PER_TURN: Final[int] = 3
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


def _cleanup_fix(account: str) -> str:
    return f"Delete the listed chats as {account} through the frontend, then retry."


def unverified_fix(account: str) -> str:
    return f"List {account}'s chats and delete any carrying this run's sentinel, then retry."


_RECORD_FIX: Final[str] = "Check the --out directory's disk and permissions, then retry."
PRODUCTION_RENDERED_DIR: Final[str] = "/etc/gideon/rendered"


@dataclass(frozen=True, slots=True)
class _InFlightTurn:
    """The identity and frontend session needed to delete one turn's chat."""

    client: Client
    ids_before: frozenset[str]
    user_id: str
    assistant_id: str
    row_name: str
    account: str
    chat_id: str | None = None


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

    def register(self, turn: _InFlightTurn) -> None:
        """Admit a turn, or wait for process death once stopping has begun."""

        with self._lock:
            if not self._stopping:
                self._turns[turn.user_id, turn.assistant_id] = turn
                return
        self._admission.wait()
        raise _TurnAdmissionStopped("the process is stopping; no new turn was admitted")

    def name_chat(self, user_id: str, assistant_id: str, chat_id: str) -> None:
        """Replace an entry once the driver's finder has identified its chat."""

        with self._lock:
            self._turns[user_id, assistant_id] = replace(
                self._turns[user_id, assistant_id], chat_id=chat_id
            )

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
                    deletion = owuiturn.delete_chat(turn.client, chat_id)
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
            details.append(f"{turn.row_name}: {outcome.detail}")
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


@dataclass(frozen=True, slots=True)
class UnfilteredTurn:
    """The bare engine completion decoded by the direct driver."""

    status: int | None
    body: object | None


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """The data common to every mode's completed turn."""

    chat_id: str | None
    assistant: Mapping[str, object] | None
    user: Mapping[str, object] | None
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
class TurnRow:
    """One turn's bookkeeping, with optional stored text for in-memory callers.

    The legacy result, record, and stored answer are excluded from the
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
    """

    @property
    def client(self) -> Client: ...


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
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError("the API driver has not signed in")
        return self._client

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


class BrowserTurnDriver:
    """Drive one browser page, then read its chat through the API client with the page's token."""

    def __init__(
        self,
        setup: BrowserSetup,
        client_factory: Callable[..., Client],
        password: str,
        *,
        guardrail: Any,
        out: Path,
    ) -> None:
        self._setup = setup
        self._client_factory = client_factory
        self._password = password
        self._guardrail = guardrail
        self._out = out
        self._client: Client | None = None
        self._observation: browser.Observation | None = None

    @property
    def opening_row(self) -> str:
        return "signin"

    @property
    def keeps_chats(self) -> bool:
        return True

    @property
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError("the browser driver has not signed in")
        return self._client

    @property
    def account(self) -> str:
        return self._setup.account

    def observe(self) -> browser.Observation | Problem:
        """The page-only observations, once, before the first case; kept for the run record."""

        result = browser.observe(
            self._setup.page, self._out, timeout=self._setup.page_timeout
        )
        if not isinstance(result, Problem):
            self._observation = result
        return result

    @property
    def observation(self) -> browser.Observation | None:
        return self._observation

    def signin(self) -> str:
        """Sign in through the page and retain only the authenticated client."""

        result = browser.signin(
            self._setup.page,
            self._setup.account,
            self._password,
            timeout=self._setup.page_timeout,
        )
        if isinstance(result, Problem):
            raise owui.OwuiError(result.problem, result.fix)
        self._client = self._client_factory(token=result)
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
        )
        stored = owuiturn.StoredTurn()
        stored_problem = browser_turn.problem
        if browser_turn.chat_id is not None:
            try:
                stored = owuiturn.stored_current(self.client, browser_turn.chat_id)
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
            extras=browser_turn,
        )


def _record_home(spec: RunSpec) -> str:
    """Where a row's record is, or how to keep one — never a file that was not written."""

    if spec.out is not None:
        return f"the record in {spec.out}"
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
        f"internal error: {type(exc).__name__}: {exc}",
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
    return (
        f"Read {_record_home(spec)} and screenshot {turn.screenshot}, then retry the browser turn."
    )


def _browser_data(
    turn: browser.BrowserTurn, verdict: classify.LiveVerdict
) -> dict[str, object]:
    """The browser block: compact states, notable texts, and the line's class."""

    return {
        "chat_id": turn.chat_id,
        "screenshot": str(turn.screenshot),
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
) -> dict[str, object]:
    counts = setup.request_log.counts()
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
        "footprint": {
            "harness_home": str(chromium.HARNESS_HOME),
            "browsers_dir": str(chromium.BROWSERS_DIR),
            "browser_home": str(chromium.BROWSER_HOME),
            "trust_store": str(chromium.TRUST_STORE_PATH),
        },
        "requests": {
            "on_host": counts.on_host,
            "off_host": counts.off_host,
            "off_hostnames": list(counts.off_hostnames),
        },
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
    return summary


def _summary_detail(
    totals: Mapping[str, int],
    counts: Mapping[str, Mapping[str, int]],
    misses: int,
    stream_counts: Mapping[str, int] | None = None,
    offline_counts: Mapping[str, int] | None = None,
    replayed: bool = True,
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
class _Bookkeeping:
    """The case rows' totals and cleanup facts shared by concurrent sessions."""

    totals: dict[str, int]
    counts: dict[str, dict[str, int]]
    offline_counts: dict[str, int] = field(default_factory=dict)
    deleted: int = 0
    not_deleted: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    misses: int = 0
    all_ok: bool = True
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
        if row.deleted:
            self.deleted += 1
        elif row.chat_id is not None:
            self.not_deleted.append(row.chat_id)
        if row.unverified:
            self.unverified.append(row.result.name)
        if row.missed:
            self.misses += 1
        self.all_ok = self.all_ok and row.result.ok

    def finalise(
        self,
        row: TurnRow,
        *,
        spec: RunSpec,
        host: Host,
        emit: Callable[[StageResult], None],
    ) -> None:
        """Write, absorb, and emit one row atomically in that order."""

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
                        offline_kind=(
                            "error" if row.offline_kind is not None else None
                        ),
                    )
            self.absorb(finalized)
            emit(finalized.result)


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
        answer=answer if verdict is not None else None,
    )


def frontend_turn(
    spec: RunSpec,
    *,
    client: Client,
    driver: TurnDriver,
    guardrail: Any,
    case: Case,
    session_number: int,
    row_name: str,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> TurnRow:
    """Run one case, including its judgment and cleanup, and return its facts.

    The record's ``started`` is the bookkeeping's to fill, under its lock.
    """

    chat_id: str | None = None
    candidates: int | None = None
    user_id = ""
    assistant_id = ""
    assistant: Mapping[str, object] | None = None
    user: Mapping[str, object] | None = None
    verdict: classify.Verdict | None = None
    verdict_kind: str | None = None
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
    browser_turn: browser.BrowserTurn | None = None
    live_verdict: classify.LiveVerdict | None = None
    deleted = False
    unverified = False
    sent = False
    started: float | None = None
    result: StageResult
    try:
        ids_before = owuiturn.chat_ids(client)
        prompt = session.prompt_text(
            case.id, spec.sentinel, case.prompt
        )
        sent = True
        outcome = driver.turn(
            case,
            prompt,
            now=now,
            monotonic=monotonic,
            ids_before=ids_before,
            row_name=row_name,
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
            verdict = classify.classify(guardrail, assistant, user)
            content = assistant.get("content")
            text = content if isinstance(content, str) else ""
            judgement = classify.judge_case(
                case, verdict, text, record=_record_home(spec)
            )
            checks = dict(judgement.checks)
            figures = judgement.figures
            verdict_kind = verdict.kind
            row_ok, row_fix, stream_detail = judgement.ok, judgement.fix, ""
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
                ) = _replay(client, spec, guardrail, prompt, monotonic)
                cut = cut or stream_cut
                if stream_failed:
                    row_ok, row_fix = False, _turn_fix(spec)
            result = StageResult(
                row_name,
                row_ok,
                f"{judgement.detail}{live_detail}{stream_detail}; {elapsed:.2f}s",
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
        problem = Problem(result.detail, result.fix)
        internal_error = f"internal error: {type(exc).__name__}"
        if not sent:
            result = _turn_not_sent(row_name, problem)
    finally:
        # Only a sent turn owes a confirmed chat identity and deletion.
        if chat_id is None:
            unverified = sent
        else:
            try:
                deletion = owuiturn.delete_chat(client, chat_id)
            except Exception:  # noqa: BLE001 - cleanup must reach its row.
                deletion = Problem(
                    "chat deletion raised an internal error",
                    _cleanup_fix(driver.account),
                )
            if deletion is None:
                deleted = True
        if user_id and assistant_id:
            _in_flight.release(user_id, assistant_id, deleted=deleted)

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
    judgement: classify.OfflineJudgement | None = None
    problem: Problem | None = None
    elapsed: float | None = None
    started: float | None = None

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
        problem = outcome.problem
        if isinstance(outcome.extras, UnfilteredTurn):
            turn = outcome.extras
        elif problem is None:
            problem = Problem("unfiltered turn response is missing.", _turn_fix(spec))
        if problem is None and turn is not None:
            answer = classify.probe_answer(turn.body)
            if turn.status != 200:
                problem = Problem(f"engine returned HTTP {turn.status}.", _turn_fix(spec))
            elif answer is None:
                problem = Problem("completion has no string content.", _turn_fix(spec))
            else:
                judgement = classify.offline_judgement(guardrail, answer, prompt)
    except owui.OwuiError as exc:
        problem = Problem(exc.problem, exc.fix)
    except Exception as exc:  # noqa: BLE001 - the case boundary owns the traceback.
        problem = Problem(
            f"internal error: {type(exc).__name__}: {exc}", _turn_fix(spec)
        )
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


def _run_cases(
    spec: RunSpec,
    *,
    cases: Sequence[Case],
    origin: str,
    window: str,
    guardrail: Any,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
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
    signin_details: list[str] = []
    try:
        for driver in drivers:
            signin_details.append(driver.signin())
    except owui.OwuiError as exc:
        emit(StageResult(first_driver.opening_row, False, exc.problem, exc.fix))
        return 1
    client = _frontend_client(first_driver) if first_driver.keeps_chats else None
    # Under --concurrent the first session's detail, prefixed with the count.
    signin_detail = signin_details[0]
    if len(drivers) > 1:
        signin_detail = f"{len(drivers)} sessions {signin_detail}"
    emit(StageResult(first_driver.opening_row, True, signin_detail, ""))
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
        origin=monotonic() if len(drivers) > 1 else None,
    )
    units = _units(cases, spec.repeat)

    def run_session(session_number: int) -> None:
        driver = drivers[session_number - 1]
        for case, repetition in _session_units(units, session_number):
            if spec.service:
                row = service_turn(
                    spec,
                    driver=driver,
                    guardrail=guardrail,
                    case=case,
                    session_number=session_number,
                    row_name=_row_name(case, repetition, session_number, spec),
                    now=now,
                    monotonic=monotonic,
                )
            elif spec.unfiltered:
                row = _run_unfiltered_turn(
                    spec,
                    driver=driver,
                    guardrail=guardrail,
                    case=case,
                    session_number=session_number,
                    row_name=_row_name(case, repetition, session_number, spec),
                    now=now,
                    monotonic=monotonic,
                )
            else:
                assert client is not None
                row = frontend_turn(
                    spec,
                    client=client,
                    driver=driver,
                    guardrail=guardrail,
                    case=case,
                    session_number=session_number,
                    row_name=_row_name(case, repetition, session_number, spec),
                    now=now,
                    monotonic=monotonic,
                )
            bookkeeping.finalise(row, spec=spec, host=host, emit=emit)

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
    )
    summary_detail = _summary_detail(
        *summary_args,
        offline_counts=reported_offline,
        replayed=not spec.service,
    )
    if spec.stack != PRODUCTION_STACK:
        summary_detail = f"stack: {spec.stack}; {summary_detail}"
    summary_ok = (
        bookkeeping.offline_counts["error"] == 0
        if spec.unfiltered
        else bookkeeping.misses == 0
    )
    emit(
        StageResult(
            "summary",
            summary_ok,
            summary_detail,
            "" if summary_ok else "Read the failed rows above.",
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
    if spec.browser and browser_setup is not None:
        request_counts = browser_setup.request_log.counts()
        if request_counts.off_host:
            off_host_detail = (
                f"{request_counts.off_host} off-host aborted "
                f"({', '.join(request_counts.off_hostnames)})"
            )
        else:
            off_host_detail = "0 off-host"
        # Both request routes enforce the allowlist, so an off-host abort is
        # evidence of the restriction, not a failure; the row fails only when
        # the log that makes it checkable could not be written.
        requests_detail = (
            f"{request_counts.on_host} requests to {browser_setup.hostname}; "
            f"{off_host_detail}"
        )
        log_problem = _write_requests_log(host, browser_setup, spec.out)
        if log_problem is None:
            emit(StageResult("requests", True, requests_detail, ""))
        else:
            requests_ok = False
            emit(
                StageResult(
                    "requests",
                    False,
                    f"{requests_detail}; {log_problem.problem}",
                    log_problem.fix,
                )
            )
    record_problem: Problem | None = None
    if spec.out is not None:
        run_data: dict[str, object] = {
            "arguments": _arguments(spec),
            "origin": origin,
            "window": window,
            "summary": summary_counts,
        }
        if spec.browser and browser_setup is not None:
            run_data["browser"] = _browser_run_data(
                browser_setup, first_driver.observation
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
            bookkeeping.all_ok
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
    window: str = "",
    password: str,
    guardrail: Any,
    client_factory: Callable[..., Client],
    now: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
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
            io.mkdir(output, mode=0o755, parents=True, exist_ok=True)
            output_ready = True
        drivers: tuple[TurnDriver, ...]
        if spec.service:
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
            opened = browser.open_auth(browser_setup.page, browser_setup.hostname)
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
                BrowserTurnDriver(
                    browser_setup,
                    client_factory,
                    password,
                    guardrail=guardrail,
                    out=output,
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
                window=window,
                guardrail=guardrail,
                now=now,
                monotonic=monotonic,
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
            if output_ready and output is not None and hand_back is not None:
                hand_back(io, output)
    return code
