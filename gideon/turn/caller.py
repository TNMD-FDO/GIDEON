"""Resolve a research turn's claim into an admitted caller."""

import asyncio
from dataclasses import dataclass
from typing import Final, Literal

import httpx

from gideon.guardrail.writer import EVAL_SOURCE
from gideon.turn import frontend
from gideon.turn.generation import MATTERS_COLLECTION, TURN_COLLECTION
from gideon.turn.matterquery import Restriction, Tenants
from gideon.turn.states import FailureWord, State, TurnFailure

# exempt: a starting bound, corrected by the M1 reading.
ADMISSION_TIMEOUT_SECONDS: Final = 2.0
_COLLECTIONS: Final = frozenset({TURN_COLLECTION})

type DenialReason = Literal["no_session", "session_not_verified", "frontend_unavailable", "kb_not_readable"]
type KnowledgeFailures = tuple[tuple[str, frontend.ReplyWord], ...]

_REFUSALS: Final[dict[DenialReason, tuple[State, FailureWord | None]]] = {
    "no_session": (State.CALLER_NOT_ADMITTED, None),
    "session_not_verified": (State.SESSION_NOT_VERIFIED, "session_token"),
    "frontend_unavailable": (State.FRONTEND_UNAVAILABLE, "admission"),
    "kb_not_readable": (State.KB_ACCESS_DENIED, "kb_ids"),
}


@dataclass(frozen=True, slots=True, repr=False)
class Floor:
    """The turn's grants include only the chat documents confirmed for this request."""

    collections: frozenset[str]
    granted: frozenset[str]
    session: Restriction | None = None

    def with_session(self, chat_id: str, doc_ids: tuple[str, ...]) -> "Floor":
        """Keep the chat grant beside its document filter so they travel together."""
        tenant = f"session:{chat_id}"
        return Floor(self.collections | {MATTERS_COLLECTION}, self.granted | {tenant}, (tenant, doc_ids))

    @property
    def tenants(self) -> Tenants | None:
        """Only the grants verified for this turn may supply a matter filter."""
        return Tenants.of(self.granted, restriction=self.session) if self.granted else None


@dataclass(frozen=True, slots=True, repr=False)
class Caller:
    """An admitted caller's kind and verified user id, when present."""

    kind: Literal["eval", "user"]
    user_id: str | None
    floor: Floor
    confirmed: tuple[tuple[str, frontend.FileStatus], ...] = ()
    unconfirmed: int = 0


def _is_reply_word(value: object) -> bool:
    return (isinstance(value, int) and 100 <= value <= 999) or (
        isinstance(value, str) and value in ("invalid", "none")
    )


@dataclass(frozen=True, slots=True, repr=False)
class Denial:
    """The content-free facts of a refusal for a turn naming knowledge bases."""

    reason: DenialReason
    user_id: str | None
    session_reply: frontend.ReplyWord | None
    kb_ids: tuple[str, ...]
    failures: KnowledgeFailures

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or self.reason not in _REFUSALS:
            raise ValueError("Unknown denial reason.")
        if self.session_reply is not None and not _is_reply_word(self.session_reply):
            raise ValueError("Invalid session reply word.")
        if any(not _is_reply_word(reply) for _, reply in self.failures):
            raise ValueError("Invalid knowledge-base reply word.")


class CallerRefusal(TurnFailure):
    """A refusal during caller admission."""

    def __init__(self, state: State, word: FailureWord | None = None, *, denial: Denial | None = None) -> None:
        super().__init__(state, word)
        self.denial = denial


def _refusal(
    reason: DenialReason, kb_ids: tuple[str, ...], *, user_id: str | None = None,
    session_reply: frontend.ReplyWord | None = None, failures: KnowledgeFailures = (),
) -> CallerRefusal:
    state, word = _REFUSALS[reason]
    denial = Denial(reason, user_id, session_reply, kb_ids, failures) if kb_ids else None
    return CallerRefusal(state, word, denial=denial)


def _failed_reads(reads: list[tuple[str, asyncio.Task[tuple[bool, frontend.ReplyWord]]]]) -> KnowledgeFailures:
    failures: list[tuple[str, frontend.ReplyWord]] = []
    for kb_id, read in reads:
        permitted, reply = (False, "none") if read.cancelled() else read.result()
        if not permitted:
            failures.append((kb_id, reply))
    return tuple(failures)


def _knowledge_denial_reason(failures: KnowledgeFailures) -> DenialReason:
    """Give a denial priority because a retry cannot clear it and an outage has its own page."""
    if any(not frontend.unavailable(reply) for _, reply in failures):
        return "kb_not_readable"
    return "frontend_unavailable"


async def admit_caller(
    claim: str, token: str | None, kb_ids: tuple[str, ...] | None, frontend_client: httpx.AsyncClient,
    *, file_ids: tuple[str, ...] | None = None, timeout: float = ADMISSION_TIMEOUT_SECONDS,
) -> Caller:
    """Share one deadline so file checks cannot extend admission."""
    named = kb_ids or ()
    files = file_ids or ()
    if claim == EVAL_SOURCE and not named and not files:
        return Caller("eval", None, Floor(_COLLECTIONS, frozenset()))
    if token is None:
        raise _refusal("no_session", named)
    if not frontend.session_token_shaped(token):
        raise _refusal("session_not_verified", named, session_reply="invalid")

    user_id: str | None = None
    reads: list[tuple[str, asyncio.Task[tuple[bool, frontend.ReplyWord]]]] = []
    file_reads: list[asyncio.Task[frontend.FileStatus | None]] = []
    deadline = asyncio.timeout(timeout)

    # A read that returns after the deadline fired (its cancel swallowed below the
    # adapter) is counted as no reply, as a cancelled one is.
    async def check_knowledge(kb_id: str) -> tuple[bool, frontend.ReplyWord]:
        verdict = await frontend.read_knowledge(frontend_client, token, kb_id)
        return (False, "none") if deadline.expired() else verdict

    async def check_file(file_id: str) -> frontend.FileStatus | None:
        confirmed, _, status = await frontend.read_file(frontend_client, token, file_id)
        return status if confirmed and not deadline.expired() else None

    try:
        async with deadline:
            session_id, reply = await frontend.read_session(frontend_client, token)
            if deadline.expired():
                raise TimeoutError
            user_id = session_id
            if user_id is None:
                session_reason: DenialReason = "frontend_unavailable" if frontend.unavailable(reply) else "session_not_verified"
                raise _refusal(session_reason, named, session_reply=reply)
            async with asyncio.TaskGroup() as checks:
                reads = [(kb_id, checks.create_task(check_knowledge(kb_id))) for kb_id in named]
                file_reads = [checks.create_task(check_file(file_id)) for file_id in files]
    except TimeoutError:
        if user_id is None:
            raise _refusal("frontend_unavailable", named, session_reply="none") from None

    failures = _failed_reads(reads)
    if failures:
        raise _refusal(_knowledge_denial_reason(failures), named, user_id=user_id, failures=failures)
    confirmed = tuple(
        (file_id, status) for file_id, task in zip(files, file_reads, strict=True)
        if not task.cancelled() and (status := task.result()) is not None
    )
    collections = _COLLECTIONS | {MATTERS_COLLECTION} if named else _COLLECTIONS
    return Caller(
        "eval" if claim == EVAL_SOURCE else "user", user_id, Floor(collections, frozenset(named)),
        confirmed, len(files) - len(confirmed),
    )
