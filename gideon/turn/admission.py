"""Parse research turn requests, decide the caller's claim, and settle the turn settings."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Self, cast

from gideon.api.judged import source_for_header
from gideon.guardrail.writer import EVAL_SOURCE, bounded_id
from gideon.turn import frontend, frozen, notice
from gideon.turn.config import OverrideRefusal, RetrievalConfig, effective_config
from gideon.turn.history import HISTORY_ROLES, HistoryEntry
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    INSTRUCTION,
    PARAPHRASE_PINCITE,
    RELEASE_UNIT,
    REPAIR_THINKING,
    RESEARCH_OVERRIDE_KEYS,
    SAMPLING,
    THINKING_BUDGET,
    ThinkingArm,
    effective_research_config,
    thinking_arm,
    valid_analysis_repair,
    valid_instruction,
    valid_paraphrase_pincite,
    valid_release_unit,
    valid_sampling,
    valid_thinking_budget,
)
from gideon.turn.states import RequestWord, State, TurnFailure

_EVAL_FIELDS: Final = ("stop_after", "evidence", "overrides", "generation")
_REQUEST_FIELDS: Final = frozenset((
    "message", "form_request", "message_id", "parent_message_id", "history", "kb_ids", "file_ids", "session_token", *_EVAL_FIELDS,
))
_MISSING_EVIDENCE: Final = object()
# exempt: a starting bound, corrected by the M1 reading.
_HISTORY_LIMIT: Final = 12
# exempt: a starting bound, corrected by the M1 reading.
_KB_IDS_LIMIT: Final = 16
# exempt: a starting bound, corrected by the M1 reading.
_FILE_IDS_LIMIT: Final = 16
# The record's ASCII generation names fit in fewer than 255 bytes.
_GENERATION_NAME_LIMIT: Final = 254


@dataclass(frozen=True, repr=False, slots=True)
class TurnRequest:
    """A parsed request whose evidence is read only after the claim."""

    message: str
    history: tuple[HistoryEntry, ...] | None
    kb_ids: tuple[str, ...] | None
    session_token: str | None
    stop_after: str | None
    evidence: object
    overrides: dict[str, object] | None
    message_id: str | None = None
    generation: str | None = None
    parent_message_id: str | None = None
    file_ids: tuple[str, ...] | None = None
    form_request: str | None = None

    def without_token(self) -> Self:
        """Return a copy with the session token removed."""
        return replace(self, session_token=None)


def _string(fields: dict[str, object], key: RequestWord) -> str | None:
    if key not in fields:
        return None
    value = fields[key]
    if not isinstance(value, str):
        raise TurnFailure(State.INVALID_REQUEST, key)
    return value


def _strings(fields: dict[str, object], key: RequestWord) -> tuple[str, ...] | None:
    if key not in fields:
        return None
    value = fields[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TurnFailure(State.INVALID_REQUEST, key)
    return tuple(value)


def _history(fields: dict[str, object]) -> tuple[HistoryEntry, ...] | None:
    if "history" not in fields:
        return None
    value = fields["history"]
    if not isinstance(value, list) or len(value) > _HISTORY_LIMIT:
        raise TurnFailure(State.INVALID_REQUEST, "history")
    entries: list[HistoryEntry] = []
    for item in value:
        if not isinstance(item, dict) or item.keys() != {"role", "text"}:
            raise TurnFailure(State.INVALID_REQUEST, "history")
        role, text = item["role"], item["text"]
        if not isinstance(role, str) or role not in HISTORY_ROLES or not isinstance(text, str):
            raise TurnFailure(State.INVALID_REQUEST, "history")
        entries.append(HistoryEntry(role, text))
    return tuple(entries)


def kb_ids(fields: dict[str, object]) -> tuple[str, ...] | None:
    """Keep the first occurrence of each bounded knowledge-base id."""
    values = _strings(fields, "kb_ids")
    if values is None:
        return None
    ids = tuple(dict.fromkeys(values))
    if len(ids) > _KB_IDS_LIMIT or any(bounded_id(value) is None for value in ids):
        raise TurnFailure(State.INVALID_REQUEST, "kb_ids")
    return ids


def _file_ids(fields: dict[str, object]) -> tuple[str, ...] | None:
    values = _strings(fields, "file_ids")
    if not values:
        return None
    ids = tuple(dict.fromkeys(values))
    if len(ids) > _FILE_IDS_LIMIT or not all(frontend.file_id_shaped(value) for value in ids):
        raise TurnFailure(State.INVALID_REQUEST, "file_ids")
    return ids


def _invalid_constant(_: str) -> None:
    raise TurnFailure(State.INVALID_REQUEST)


def request_fields(body: bytes | bytearray) -> dict[str, Any]:
    """Read a JSON object before applying the route's field rules."""
    try:
        fields = json.loads(body, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise TurnFailure(State.INVALID_REQUEST) from None
    if not isinstance(fields, dict):
        raise TurnFailure(State.INVALID_REQUEST)
    return fields


def parse(body: bytes | bytearray) -> TurnRequest:
    """Validate the shape of the request before deciding its claim."""
    fields = request_fields(body)
    if fields.keys() - _REQUEST_FIELDS:
        raise TurnFailure(State.INVALID_REQUEST)

    message = _string(fields, "message")
    if message is None or not message.strip():
        raise TurnFailure(State.INVALID_REQUEST, "message")
    form_request = (_string(fields, "form_request") or "").strip()
    if len(form_request) > notice.FORM_REQUEST_LIMIT:
        raise TurnFailure(State.FORM_REQUEST_TOO_LONG, "form_request")
    message_id = _string(fields, "message_id")
    if message_id is not None and bounded_id(message_id) is None:
        raise TurnFailure(State.INVALID_REQUEST, "message_id")
    parent_message_id = _string(fields, "parent_message_id")
    if parent_message_id is not None and bounded_id(parent_message_id) is None:
        raise TurnFailure(State.INVALID_REQUEST, "parent_message_id")
    history = _history(fields)
    overrides = fields.get("overrides")
    if "overrides" in fields and not isinstance(overrides, dict):
        raise TurnFailure(State.INVALID_REQUEST, "overrides")
    generation = _string(fields, "generation")
    if generation is not None and (not generation or len(generation) > _GENERATION_NAME_LIMIT):
        raise TurnFailure(State.INVALID_REQUEST, "generation")
    return TurnRequest(
        message, history, kb_ids(fields), _string(fields, "session_token"),
        _string(fields, "stop_after"), fields.get("evidence", _MISSING_EVIDENCE), overrides,
        message_id=message_id, generation=generation, parent_message_id=parent_message_id, file_ids=_file_ids(fields),
        form_request=form_request or None,
    )


def claim(request: TurnRequest, source_values: Sequence[str], eval_identity: str) -> str:
    """Decide the claim and enforce the eval-only fields."""
    source = source_for_header(source_values, eval_identity)
    if source != EVAL_SOURCE:
        for key in _EVAL_FIELDS:
            missing = _MISSING_EVIDENCE if key == "evidence" else None
            if getattr(request, key) is not missing:
                raise TurnFailure(State.EVAL_ONLY_FIELD, key)
    return source


def read_evidence(request: TurnRequest) -> TurnRequest:
    """Read the frozen field after the claim and before caller admission."""
    if request.evidence is _MISSING_EVIDENCE:
        return request
    if (
        request.kb_ids or request.file_ids or request.stop_after is not None or request.generation is not None
        or request.parent_message_id is not None
    ):
        raise TurnFailure(State.INVALID_REQUEST, "evidence")
    try:
        evidence = frozen.read(request.evidence)
    except frozen.FrozenEvidenceError:
        raise TurnFailure(State.INVALID_REQUEST, "evidence") from None
    return replace(request, evidence=evidence)


@dataclass(frozen=True, slots=True)
class SettledTurn:
    """The effective retrieval and research configs and thinking arm of an admitted request."""

    retrieval_config: RetrievalConfig
    research_config: Mapping[str, object]
    thinking_arm: ThinkingArm


def settle(request: TurnRequest, *, reranker: bool) -> SettledTurn:
    """Validate the overrides and requested stage after caller admission."""
    overrides = dict(request.overrides or {})
    research_overrides: dict[RequestWord, object] = {
        key: overrides.pop(key)
        for key in RESEARCH_OVERRIDE_KEYS
        if key in overrides
    }
    evidence = request.evidence
    if evidence is not _MISSING_EVIDENCE:
        if not isinstance(evidence, frozen.FrozenEvidence):
            raise TurnFailure(State.INVALID_REQUEST, "evidence")
        if overrides:
            raise TurnFailure(State.OVERRIDE_NOT_ALLOWED, "overrides")
    config = effective_config(overrides, reranker=reranker)
    if isinstance(config, OverrideRefusal):
        if config.state == State.OVERRIDE_NOT_ALLOWED:
            raise TurnFailure(State.OVERRIDE_NOT_ALLOWED, "overrides")
        # The config validator only reports an invalid value under an allowed key.
        raise TurnFailure(State.OVERRIDE_INVALID, cast(RequestWord, config.key))
    if request.stop_after not in (None, "retrieve"):
        raise TurnFailure(State.STAGE_NOT_BUILT, "stop_after")
    if isinstance(evidence, frozen.FrozenEvidence) and len(evidence.passages) > config["final_k"]:
        raise TurnFailure(State.INVALID_REQUEST, "evidence")
    analysis_repair = None
    paraphrase_pincite = None
    release_unit = None
    sampling = None
    instruction = None
    thinking_overrides: dict[RequestWord, ThinkingArm] = {}
    for key, value in research_overrides.items():
        if request.stop_after == "retrieve":
            raise TurnFailure(State.OVERRIDE_INVALID, key)
        if key == ANALYSIS_REPAIR:
            if not valid_analysis_repair(value):
                raise TurnFailure(State.OVERRIDE_INVALID, key)
            analysis_repair = value
        elif key == PARAPHRASE_PINCITE:
            if not valid_paraphrase_pincite(value):
                raise TurnFailure(State.OVERRIDE_INVALID, key)
            paraphrase_pincite = value
        elif key == RELEASE_UNIT:
            if not valid_release_unit(value):
                raise TurnFailure(State.OVERRIDE_INVALID, key)
            release_unit = value
        elif key == SAMPLING:
            if not valid_sampling(value):
                raise TurnFailure(State.OVERRIDE_INVALID, key)
            sampling = value
        elif key == INSTRUCTION:
            if not valid_instruction(value):
                raise TurnFailure(State.OVERRIDE_INVALID, key)
            instruction = value
        elif valid_thinking_budget(value):
            thinking_overrides[key] = value
        else:
            raise TurnFailure(State.OVERRIDE_INVALID, key)
    override = thinking_overrides.get(THINKING_BUDGET)
    return SettledTurn(
        config,
        effective_research_config(
            override, repair_thinking=thinking_overrides.get(REPAIR_THINKING), analysis_repair=analysis_repair,
            paraphrase_pincite=paraphrase_pincite, sampling=sampling, instruction=instruction, release_unit=release_unit,
        ),
        thinking_arm(override),
    )
