"""Fixed failure states and content-free error replies for a research turn."""

import re
from enum import StrEnum
from http import HTTPStatus
from typing import Final, Literal, get_args

from gideon.api.errors import error_body
from gideon.turn import notice


class State(StrEnum):
    INVALID_REQUEST = "invalid_request"
    FORM_REQUEST_TOO_LONG = "form_request_too_long"
    EVAL_ONLY_FIELD = "eval_only_field"
    CALLER_NOT_ADMITTED = "caller_not_admitted"
    SESSION_NOT_VERIFIED = "session_not_verified"
    FRONTEND_UNAVAILABLE = "frontend_unavailable"
    KB_ACCESS_DENIED = "kb_access_denied"
    OVERRIDE_NOT_ALLOWED = "override_not_allowed"
    OVERRIDE_INVALID = "override_invalid"
    STAGE_NOT_BUILT = "stage_not_built"
    NO_LIVE_GENERATION = "no_live_generation"
    AMBIGUOUS_GENERATION = "ambiguous_generation"
    GENERATION_NOT_READABLE = "generation_not_readable"
    RECORD_UNAVAILABLE = "record_unavailable"
    RECORD_REPLY_INVALID = "record_reply_invalid"
    LOCKFILE_OUTSIDE_RELEASE = "lockfile_outside_release"
    EXTRACTION_UNAVAILABLE = "extraction_unavailable"
    EXTRACTION_FAILED = "extraction_failed"
    EMBEDDER_UNAVAILABLE = "embedder_unavailable"
    EMBEDDER_OUTSIDE_SPACE = "embedder_outside_space"
    MESSAGE_OUTSIDE_WINDOW = "message_outside_window"
    STORE_UNAVAILABLE = "store_unavailable"
    STORE_REPLY_INVALID = "store_reply_invalid"
    RETRIEVAL_TIMEOUT = "retrieval_timeout"
    RERANKER_UNAVAILABLE = "reranker_unavailable"
    RERANKER_REPLY_INVALID = "reranker_reply_invalid"
    RERANK_QUEUE_TIMEOUT = "rerank_queue_timeout"
    PAIR_OUTSIDE_WINDOW = "pair_outside_window"
    GENERATOR_UNAVAILABLE = "generator_unavailable"
    GENERATOR_OUTSIDE_RELEASE = "generator_outside_release"
    GENERATOR_REPLY_INVALID = "generator_reply_invalid"
    GENERATION_EMPTY = "generation_empty"
    INTERNAL_ERROR = "internal_error"


StageWord = Literal[
    "admission", "record", "extraction", "embedding", "later_copies", "fusion", "rerank", "retrieve", "passages", "opinions",
    "citation_prior", "amendment_search", "cited_cases", "carry", "treatment", "canonical", "asserted", "citations",
    "generate",
    "attachments", "ready_count",
]
LegWord = Literal["dense", "lexical", "objects", "controlling", "matter_dense", "matter_lexical", "matter_copies"]
ReasonWord = Literal["generation", "repository", "width", "listing"]
RequestWord = Literal[
    "message", "form_request", "message_id", "parent_message_id", "history", "kb_ids", "file_ids", "session_token",
    "stop_after", "evidence", "overrides", "generation",
    "thinking_budget", "repair_thinking", "analysis_repair", "paraphrase_pincite", "release_unit", "sampling", "instruction",
    "leg_limit", "pool_cap", "reservations.exact_object", "reservations.controlling", "reservations.matter", "exact_object_cap",
    "rrf.k", "collapse", "dense.rescore", "dense.oversampling", "boilerplate_weight", "query_plan", "query_plan.message_legs", "amendment_search",
    "case_name_search",
    "rerank.stage1", "rerank.stage2", "stage2_depth", "rerank.semaphore", "rerank.timeout_s", "final_k",
    "hierarchy.mode", "hierarchy.weights", "citation_prior",
    "final_reserved_controlling", "final_reserved_matter", "final_reserved_exact_object",
    "per_document_cap", "per_hit_chunks",
    "context_budget_tokens", "carry.last_answer", "carry.cited_cases",
    "abstention.floor", "abstention.out_of_corpus_scope", "abstention.thin_below",
]
type FailureWord = StageWord | LegWord | ReasonWord | RequestWord

_WORDS: Final = frozenset((*get_args(StageWord), *get_args(LegWord), *get_args(ReasonWord), *get_args(RequestWord)))
CREDENTIAL_EMPTY: Final = "credential_empty"
_ERRORS: Final[dict[State, tuple[HTTPStatus, str | None, str]]] = {
    State.INVALID_REQUEST: (
        HTTPStatus.BAD_REQUEST, "This request could not be read. Start a new chat.", "The turn request is invalid.",
    ),
    State.FORM_REQUEST_TOO_LONG: (HTTPStatus.BAD_REQUEST, notice.FORM_REQUEST_TOO_LONG, notice.FORM_REQUEST_TOO_LONG),
    State.EVAL_ONLY_FIELD: (
        HTTPStatus.FORBIDDEN, "This field is reserved for evaluation.", "This field is reserved for evaluation.",
    ),
    State.CALLER_NOT_ADMITTED: (HTTPStatus.FORBIDDEN, notice.SIGN_IN, "The caller is not admitted to this turn."),
    State.SESSION_NOT_VERIFIED: (HTTPStatus.UNAUTHORIZED, notice.SIGN_IN, "The session could not be verified."),
    State.FRONTEND_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The frontend is unavailable."),
    State.KB_ACCESS_DENIED: (
        HTTPStatus.FORBIDDEN, "Access to a matter attached to this chat is denied. Ask your CSA.", "Knowledge-base access was denied.",
    ),
    State.OVERRIDE_NOT_ALLOWED: (HTTPStatus.BAD_REQUEST, "The override is not allowed.", "The override is not allowed."),
    State.OVERRIDE_INVALID: (HTTPStatus.BAD_REQUEST, "The override value is invalid.", "The override value is invalid."),
    State.STAGE_NOT_BUILT: (
        HTTPStatus.NOT_IMPLEMENTED, "The requested turn stage is unavailable.", "The requested turn stage is unavailable.",
    ),
    State.NO_LIVE_GENERATION: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.SEARCH_UNAVAILABLE, "Legal's search is unavailable right now. Try again later.",
    ),
    State.AMBIGUOUS_GENERATION: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The collection has multiple live generations.",
    ),
    State.GENERATION_NOT_READABLE: (
        HTTPStatus.CONFLICT, "The named generation cannot be read.", "The named generation cannot be read.",
    ),
    State.RECORD_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The generation record is unavailable."),
    State.RECORD_REPLY_INVALID: (HTTPStatus.BAD_GATEWAY, notice.FAILED_TURN, "The record returned an invalid reply."),
    State.LOCKFILE_OUTSIDE_RELEASE: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The generation's corpus lockfile is outside the release.",
    ),
    State.EXTRACTION_UNAVAILABLE: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "Exact-object extraction is unavailable.",
    ),
    State.EXTRACTION_FAILED: (HTTPStatus.INTERNAL_SERVER_ERROR, notice.FAILED_TURN, "Exact-object extraction failed."),
    State.EMBEDDER_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The embedder is unavailable."),
    State.EMBEDDER_OUTSIDE_SPACE: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The embedder is outside the retrieval space.",
    ),
    State.MESSAGE_OUTSIDE_WINDOW: (HTTPStatus.BAD_REQUEST, None, "The message exceeds the embedder window."),
    State.STORE_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The retrieval store is unavailable."),
    State.STORE_REPLY_INVALID: (HTTPStatus.BAD_GATEWAY, notice.FAILED_TURN, "The retrieval store returned an invalid reply."),
    State.RETRIEVAL_TIMEOUT: (HTTPStatus.GATEWAY_TIMEOUT, notice.BUSY, "The retrieval deadline expired."),
    State.RERANKER_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The reranker is unavailable."),
    State.RERANKER_REPLY_INVALID: (HTTPStatus.BAD_GATEWAY, notice.FAILED_TURN, "The reranker returned an invalid reply."),
    State.RERANK_QUEUE_TIMEOUT: (HTTPStatus.SERVICE_UNAVAILABLE, notice.BUSY, "The rerank queue deadline expired."),
    State.PAIR_OUTSIDE_WINDOW: (HTTPStatus.BAD_REQUEST, None, "The pair exceeds the reranker window."),
    State.GENERATOR_UNAVAILABLE: (HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The generator is unavailable."),
    State.GENERATOR_OUTSIDE_RELEASE: (
        HTTPStatus.SERVICE_UNAVAILABLE, notice.FAILED_TURN, "The generator is outside the release.",
    ),
    State.GENERATOR_REPLY_INVALID: (HTTPStatus.BAD_GATEWAY, notice.FAILED_TURN, "The generator returned an invalid reply."),
    State.GENERATION_EMPTY: (HTTPStatus.BAD_GATEWAY, notice.FAILED_TURN, "The generator returned no answer text."),
    State.INTERNAL_ERROR: (HTTPStatus.INTERNAL_SERVER_ERROR, notice.FAILED_TURN, "The turn could not be completed."),
}


class TurnFailure(Exception):
    """A fixed failure state with an optional word, store cause, and bound for window states."""

    def __init__(
        self, state: State, word: FailureWord | None = None, *, bound_words: int | None = None,
        cause: str | None = None,
    ) -> None:
        _, message, _ = _ERRORS[state]
        if message is None:
            if bound_words is None:
                raise ValueError(f"{state.value} requires bound_words")
            # Built here, so a bound the notice refuses fails where the failure is raised, never in the reply.
            message = notice.message_too_long(bound_words)
        elif bound_words is not None:
            raise ValueError(f"{state.value} does not accept bound_words")
        super().__init__(state.value)
        self.state = state
        self.word = word if word in _WORDS else None
        self.cause = (
            cause if state == State.STORE_UNAVAILABLE and isinstance(cause, str) and re.fullmatch(r"[A-Za-z0-9_]+", cause)
            else None
        )
        self.bound_words = bound_words
        self._message = message

    @property
    def status(self) -> HTTPStatus:
        return _ERRORS[self.state][0]

    @property
    def detail(self) -> str:
        """The state's fixed diagnostic sentence, written to the failure's log line and never sent."""
        return _ERRORS[self.state][2]

    def to_body(self) -> dict[str, dict[str, object]]:
        status = self.status
        error_type = "invalid_request_error" if status < HTTPStatus.INTERNAL_SERVER_ERROR else "server_error"
        return error_body(self._message, error_type=error_type, code=self.state.value, param=self.word)


def store_failure(
    word: FailureWord, *, credential_empty: bool = False, error: Exception | None = None,
    status_code: int | None = None,
) -> TurnFailure:
    """Build a store failure from exactly one content-free diagnostic fact."""

    if sum((credential_empty, error is not None, status_code is not None)) != 1:
        raise ValueError("A store failure requires exactly one cause")
    if credential_empty:
        cause = CREDENTIAL_EMPTY
    elif error is not None:
        cause = type(error).__name__
    else:
        cause = str(status_code)
    return TurnFailure(State.STORE_UNAVAILABLE, word, cause=cause)
