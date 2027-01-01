"""Collect research turn facts and dispatch a content-free event row."""

import ast
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypedDict, get_args

from gideon import guardrail
from gideon.turn.citation import (
    BADGE_KEYS,
    SECTION_LABELS,
    TAG_ENTRY_LIMIT,
    UPLOAD_SECTION_TYPES,
    GateReport,
    PinciteBasis,
    PinciteCause,
    PinciteState,
    RiskState,
    SeparatorRunCounts,
    SeparatorRunKind,
    TagFailureReason,
)
from gideon.turn.finalset import SUPPORT_LEVELS, SupportLevel
from gideon.turn.hold import (
    CHECKS,
    HOLD_ENTRY_LIMIT,
    CheckCounts,
    HeadingCounts,
    HeldEnd,
    HoldEntry,
    HoldReport,
)
from gideon.turn.kinds import SentenceKind
from gideon.turn.lean import LEAN_SHAPES
from gideon.turn.pincite import PINCITE_RULE
from gideon.turn.quotes import QUOTE_RULE
from gideon.turn.repair import RepairOutcome, RepairWord, RewriteTagCounts
from gideon.turn.research import (
    ANALYSIS_REPAIR_ARMS,
    PARAPHRASE_PINCITE_ARMS,
    RELEASE_UNITS,
    valid_thinking_budget,
)
from gideon.turn.snapshot import SNAPSHOT_VERDICTS
from gideon.turn.tier import AUTHORITY_TIERS

if TYPE_CHECKING:
    from gideon.turn.carry import Thread

TURN_LOG_TABLE: Final[str] = "turn_log"
TURN_LOG_PARTITION_FUNCTION: Final[str] = "turn_log_ensure_partition"
TURN_LOG_COLUMNS: Final[tuple[str, ...]] = (
    "chat_id",
    "message_id",
    "source",
    "stop_after",
    "outcome",
    "failure_state",
    "failure_word",
    "trip_family",
    "product_version",
    "eval_set_version",
    "corpus_lockfiles",
    "generation_id",
    "embedding_space",
    "generator_repository",
    "retrieval_config_hash",
    "overrides",
    "plan_mode",
    "timings_ms",
    "provenance",
    "out_of_corpus_objects",
    "pool",
    "evidence",
    "engine_counters",
    "support_level",
    "gate_report",
    "misses",
    "failure_cause",
)
_JSON_COLUMNS: Final = frozenset({
    "corpus_lockfiles", "overrides", "timings_ms", "provenance", "out_of_corpus_objects",
    "pool", "evidence", "engine_counters", "gate_report", "misses",
})
# Copy of evaluation/evalset.py across the service's mounted-source boundary.
EVAL_SET_VERSION: Final[str] = "eval-v1"
_PRODUCT_INITIALIZER: Final[Path] = Path(__file__).parent.parent / "__init__.py"
_TAG_FAILURE_REASONS: Final = get_args(TagFailureReason)
_RISK_STATES: Final = get_args(RiskState)
_PINCITE_WORDS: Final = tuple(state for state in get_args(PinciteState) if state != "unpinciteable") + get_args(PinciteCause)
_CHECK_REASONS: Final = {check.id: check.reasons for check in CHECKS}
_QUOTE_CHECK: Final = next(check for check in CHECKS if check.id == "quote_verbatim")
_NESTED_CHECK: Final = next(check for check in CHECKS if check.id == "nested_citation")
_DETAIL_CHECK: Final = next(check for check in CHECKS if check.id == "details")
_LINK_CHECK: Final = next(check for check in CHECKS if check.id == "web_link")
_HELD_ENDS: Final = get_args(HeldEnd.__value__)
_REPAIR_WORDS: Final = get_args(RepairWord.__value__)

Outcome = Literal["reply", "complete", "truncated", "tripped", "abstained", "unverified", "failed", "disconnected"]
type EngineCall = Literal["answer", "repair"]


class _EvidenceHit(Protocol):
    @property
    def number(self) -> int: ...

    @property
    def chunk_id(self) -> str: ...

    @property
    def pool_rank(self) -> int: ...

    @property
    def rank(self) -> int: ...

    @property
    def stage2_score(self) -> float | None: ...

    @property
    def authority_tier(self) -> str: ...

    @property
    def seat(self) -> str: ...

    @property
    def object(self) -> int | None: ...

    @property
    def doc_id(self) -> str: ...

    @property
    def tokens(self) -> int: ...


class _Position(TypedDict):
    paragraph: int | None
    sentence: int | None


class _HoldEntry(TypedDict):
    position: _Position
    check: str | None
    reason: str | None
    quotation: int | None
    tag_numbers: list[int]
    chunk_ids: list[str]
    end: str | None


@dataclass(frozen=True, slots=True)
class AttemptCounters:
    """The call kind, thinking settings, finish reason, and counts of one attempt."""

    thinking: bool
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    thinking_budget: int | None = None
    call: EngineCall = "answer"
    reasoning_end_marks: int | None = None


@dataclass(frozen=True, slots=True)
class AbstentionMiss:
    """The scored candidates excluded by the floor and the courts that triggered scope abstention."""

    floor: float
    best_score: float | None
    chunk_ids: tuple[str, ...]
    scope_courts: tuple[str, ...] = ()


@dataclass(repr=False, slots=True)
class TurnLog:
    """Accumulate the admitted request's validated facts as its stages finish."""

    source: str
    chat_id: str | None
    message_id: str | None
    stop_after: str | None
    retrieval_config_hash: str
    overrides: dict[str, object] | None
    plan_mode: str
    generation_id: str | None = None
    corpus_lockfiles: Sequence[str] | None = None
    embedding_space: str | None = None
    timings_ms: dict[str, float | None] = field(default_factory=dict)
    provenance: Mapping[str, object] | None = None
    pool: Sequence[Mapping[str, object]] | None = None
    evidence: Sequence[_EvidenceHit] | None = None
    generator_repository: str | None = None
    engine_counters: list[AttemptCounters] = field(default_factory=list)
    outcome: Outcome | None = None
    failure_state: StrEnum | None = None
    failure_word: str | None = None
    failure_cause: str | None = None
    trip_family: str | None = None
    support_level: SupportLevel | None = None
    gate_report: HoldReport | None = None
    repair: RepairOutcome | None = None
    miss: AbstentionMiss | None = None
    sent_count: int = 0
    snapshot_volumes_ms: float | None = field(default=None, repr=False)
    thread: "Thread | None" = None
    has_form_request: bool = False


def product_version() -> str:
    """Read the release assignment from the mounted initializer at write time."""

    try:
        module = ast.parse(_PRODUCT_INITIALIZER.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError, ValueError):
        return "unknown"
    for statement in module.body:
        match statement:
            case ast.Assign(targets=[ast.Name(id="__version__")], value=ast.Constant(value=str(version))) if version:
                return version
    return "unknown"


def _out_of_corpus(entries: object) -> list[dict[str, str]] | None:
    if not isinstance(entries, list):
        return None
    projected = []
    for entry in entries:
        fields = entry if isinstance(entry, Mapping) else {}
        kept = {
            "type": guardrail.bounded_id(fields.get("type")) or "unknown",
            "resolved": guardrail.bounded_id(fields.get("resolved")) or "unresolved",
        }
        if kept["type"] == "case_cite":
            if (verdict := _word(fields.get("snapshot"), SNAPSHOT_VERDICTS)) is not None:
                kept["snapshot"] = verdict
            if (court := guardrail.bounded_id(fields.get("court"))) is not None:
                kept["court"] = court
        projected.append(kept)
    return projected


def _nonnegative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _stage2_score(value: object) -> float | None:
    return value if (type(value) is int or type(value) is float) and 0 <= value <= 1 else None


def _authority_tier(value: object) -> str | None:
    return value if isinstance(value, str) and value in AUTHORITY_TIERS else None


def _pool_entry(entry: Mapping[str, object]) -> dict[str, object]:
    ranks = entry.get("leg_ranks")
    score = entry.get("score")
    boilerplate = entry.get("boilerplate")
    pinned = entry.get("pinned")
    return {
        "chunk_id": guardrail.bounded_id(entry.get("chunk_id")),
        "pool_rank": _nonnegative_int(entry.get("pool_rank")),
        "rank": _nonnegative_int(entry.get("rank")),
        "score": score if type(score) in (int, float) else None,
        "stage2_score": _stage2_score(entry.get("stage2_score")),
        "leg_ranks": {
            leg: rank for leg, rank in ranks.items()
            if guardrail.bounded_id(leg) is not None and _nonnegative_int(rank) is not None
        } if isinstance(ranks, Mapping) else {},
        "dupe_cluster": guardrail.bounded_id(entry.get("dupe_cluster")),
        "boilerplate": boilerplate if isinstance(boilerplate, bool) else None,
        "authority_tier": _authority_tier(entry.get("authority_tier")),
        "pinned": pinned if isinstance(pinned, bool) else None,
        "object": _nonnegative_int(entry.get("object")),
        "reserved": _word(entry.get("reserved"), ("controlling", "carried", "amendment", "cited_case", "matter")),
        "controlling_rank": _positive_int(entry.get("controlling_rank")),
        "matter_rank": _positive_int(entry.get("matter_rank")),
    }


def _evidence_entry(hit: _EvidenceHit) -> dict[str, object]:
    seat = hit.seat
    return {
        "number": _positive_int(hit.number),
        "chunk_id": guardrail.bounded_id(hit.chunk_id),
        "pool_rank": _nonnegative_int(hit.pool_rank),
        "rank": _nonnegative_int(hit.rank),
        "stage2_score": _stage2_score(hit.stage2_score),
        "authority_tier": _authority_tier(hit.authority_tier),
        "seat": seat if isinstance(seat, str) and seat in (
            "pin", "controlling", "matter", "score", "frozen", "carried", "amendment", "cited_case",
        ) else None,
        "object": _nonnegative_int(hit.object),
        "doc_id": guardrail.bounded_id(hit.doc_id),
        "tokens": _positive_int(hit.tokens),
    }


def _attempt_entry(attempt: AttemptCounters) -> dict[str, object]:
    return {
        "call": _word(attempt.call, get_args(EngineCall.__value__)),
        "thinking": attempt.thinking,
        "thinking_budget": _positive_int(attempt.thinking_budget),
        "finish_reason": guardrail.bounded_id(attempt.finish_reason),
        "prompt_tokens": _nonnegative_int(attempt.prompt_tokens),
        "completion_tokens": _nonnegative_int(attempt.completion_tokens),
        "reasoning_tokens": _nonnegative_int(attempt.reasoning_tokens),
        "reasoning_end_marks": _nonnegative_int(attempt.reasoning_end_marks),
    }


def _json_column(value: object) -> str | None:
    return None if value is None else json.dumps(value, separators=(",", ":"), allow_nan=False)


def _vocabulary_counts(counts: object, vocabulary: Collection[str]) -> dict[str, int]:
    if not isinstance(counts, Mapping):
        return {}
    return {
        key: count for key, value in counts.items()
        if isinstance(key, str) and key in vocabulary and (count := _nonnegative_int(value)) is not None
    }


def _word(value: object, vocabulary: Collection[str]) -> str | None:
    return value if isinstance(value, str) and value in vocabulary else None


def _hold_entry(entry: HoldEntry) -> _HoldEntry:
    check = _word(entry.check, _CHECK_REASONS)
    return {
        "position": {
            "paragraph": _positive_int(entry.position.paragraph),
            "sentence": _positive_int(entry.position.sentence),
        },
        "check": check,
        "reason": _word(entry.reason, _CHECK_REASONS[check]) if check is not None else None,
        "quotation": _positive_int(entry.ordinal),
        "tag_numbers": [number for value in entry.tag_numbers if (number := _positive_int(value)) is not None],
        "chunk_ids": [chunk_id for value in entry.chunk_ids if (chunk_id := guardrail.bounded_id(value)) is not None],
        "end": _word(entry.end, _HELD_ENDS),
    }


def _entries_truncated(flag: object, count: int, limit: int) -> bool | None:
    if count > limit:
        return True
    return flag if isinstance(flag, bool) else None


def _tag_resolution(counts: GateReport | RewriteTagCounts) -> dict[str, int | None]:
    return {
        "tags": _nonnegative_int(counts.tags),
        "resolved": _nonnegative_int(counts.resolved),
        "unresolved": _nonnegative_int(counts.outside_final_set),
        "malformed": _nonnegative_int(counts.malformed),
    }


def _repair_report(outcome: RepairOutcome | None) -> dict[str, object] | None:
    if outcome is None:
        return None
    return {
        "thinking_arm": outcome.thinking_arm if valid_thinking_budget(outcome.thinking_arm) else None,
        "sent": _nonnegative_int(outcome.sent),
        "outcome": _word(outcome.outcome, _REPAIR_WORDS),
        "tag_resolution": _tag_resolution(outcome.tag_counts),
        "bare_markers": _nonnegative_int(outcome.tag_counts.bare_markers),
    }


def _hold_counts(counts: object) -> dict[str, int | None]:
    if not isinstance(counts, CheckCounts):
        return dict.fromkeys(("held", "repaired", "removed"))
    return {
        "held": _nonnegative_int(counts.held),
        "repaired": _nonnegative_int(counts.repaired),
        "removed": _nonnegative_int(counts.removed),
    }


def _heading_counts(counts: object) -> dict[str, int | None]:
    if not isinstance(counts, HeadingCounts):
        return dict.fromkeys(("shown", "dropped", "removed"))
    return {
        "shown": _nonnegative_int(counts.shown),
        "dropped": _nonnegative_int(counts.dropped),
        "removed": _nonnegative_int(counts.removed),
    }


def _separator_run_counts(counts: object) -> dict[str, int | None]:
    kinds = get_args(SeparatorRunKind)
    if not isinstance(counts, SeparatorRunCounts):
        return dict.fromkeys(kinds)
    return {kind: _nonnegative_int(getattr(counts, kind)) for kind in kinds}


def _gate_report(
    report: HoldReport | None, hold_entries: list[_HoldEntry], repair: RepairOutcome | None, *, final_set_size: int,
) -> dict[str, object] | None:
    if report is None:
        return None
    citations = report.citations
    tallies = report.tallies if isinstance(report.tallies, Mapping) else {}
    return {
        "citation_format": _positive_int(citations.citation_format),
        "quote_rule": _positive_int(QUOTE_RULE),
        "pincite_rule": _positive_int(PINCITE_RULE),
        "quotes": _vocabulary_counts(tallies.get(_QUOTE_CHECK.id), _QUOTE_CHECK.tally_words),
        "nested": _vocabulary_counts(tallies.get(_NESTED_CHECK.id), _NESTED_CHECK.tally_words),
        "details": _vocabulary_counts(tallies.get(_DETAIL_CHECK.id), _DETAIL_CHECK.tally_words),
        "links": _vocabulary_counts(tallies.get(_LINK_CHECK.id), _LINK_CHECK.tally_words),
        "tag_resolution": _tag_resolution(citations),
        "bare_markers": {
            "count": _nonnegative_int(citations.bare_markers),
            "entries": [
                {
                    "ordinal": _positive_int(entry.ordinal),
                    "number": _nonnegative_int(entry.number),
                    "chunk_id": guardrail.bounded_id(entry.chunk_id),
                }
                for entry in citations.bare_marker_entries[:TAG_ENTRY_LIMIT]
            ],
            "entries_truncated": _entries_truncated(
                citations.bare_marker_entries_truncated, len(citations.bare_marker_entries), TAG_ENTRY_LIMIT,
            ),
        },
        "citations": {
            "full": _nonnegative_int(citations.full),
            "short": _nonnegative_int(citations.short),
            "bare_markers_removed": _nonnegative_int(citations.bare_markers_removed),
            "separator_runs": _separator_run_counts(citations.separator_runs),
            "sections": _vocabulary_counts(citations.sections, SECTION_LABELS.keys() | UPLOAD_SECTION_TYPES),
            "badges": _vocabulary_counts(citations.badges, BADGE_KEYS),
            "risk": _vocabulary_counts(citations.risk, _RISK_STATES),
            "footnotes_unnumbered": _nonnegative_int(citations.footnotes_unnumbered),
            "docket_form": _nonnegative_int(citations.docket_form),
            "pincites": _vocabulary_counts(citations.pincites, _PINCITE_WORDS),
            "pincite_basis": _vocabulary_counts(citations.pincite_basis, get_args(PinciteBasis)),
            "unpinciteable_lines": _nonnegative_int(citations.unpinciteable_lines),
            "pincite_hits": [
                {
                    "number": _positive_int(hit.number),
                    "chunk_id": guardrail.bounded_id(hit.chunk_id),
                    "pincites": _vocabulary_counts(hit.counts, _PINCITE_WORDS),
                }
                for hit in citations.pincite_hits[:final_set_size]
            ],
        },
        "entries": [
            {
                "ordinal": _positive_int(entry.ordinal),
                "number": _positive_int(entry.number),
                "chunk_id": guardrail.bounded_id(entry.chunk_id),
                "reason": _word(entry.reason, _TAG_FAILURE_REASONS),
                "risk": _word(entry.risk, _RISK_STATES),
            }
            for entry in citations.entries[:TAG_ENTRY_LIMIT]
        ],
        "entries_truncated": _entries_truncated(citations.entries_truncated, len(citations.entries), TAG_ENTRY_LIMIT),
        "sentence_rule": _positive_int(report.sentence_rule),
        "kind_rule": _positive_int(report.kind_rule),
        "freeform_rule": _positive_int(report.freeform_rule),
        "link_rule": _positive_int(report.link_rule),
        "detail_rule": _positive_int(report.detail_rule),
        "equivalence_list": _positive_int(report.equivalence_list),
        "hold": {
            "release_unit": _word(report.release_unit, RELEASE_UNITS),
            "analysis_repair": _word(report.analysis_repair, ANALYSIS_REPAIR_ARMS),
            "paraphrase_pincite": _word(report.paraphrase_pincite, PARAPHRASE_PINCITE_ARMS),
            "lean_rule": _positive_int(report.lean_rule),
            "lean": {
                "read": _vocabulary_counts(report.lean.read, LEAN_SHAPES),
                "removed": _vocabulary_counts(report.lean.removed, LEAN_SHAPES),
            },
            "heading_rule": _positive_int(report.heading_rule),
            "headings": _heading_counts(report.headings),
            "paragraphs_released": _nonnegative_int(report.paragraphs_released),
            "sentences_checked": _nonnegative_int(report.sentences_checked),
            "source_claims": _nonnegative_int(report.source_claims),
            "source_claims_shown": _nonnegative_int(report.source_claims_shown),
            "kinds": _vocabulary_counts(report.kinds, get_args(SentenceKind)),
            "sentences": _hold_counts(report.sentences),
            "checks": {
                check: _hold_counts(counts)
                for check in _CHECK_REASONS if isinstance(counts := report.checks.get(check), CheckCounts)
            },
            "entries": hold_entries,
            "entries_truncated": _entries_truncated(report.entries_truncated, len(report.entries), HOLD_ENTRY_LIMIT),
        },
        "repair": _repair_report(repair),
    }


def _misses(
    miss: AbstentionMiss | None, hold_entries: Sequence[_HoldEntry], evidence: Sequence[dict[str, object]] | None,
) -> list[dict[str, object]] | None:
    if miss is not None:
        return [{
            "kind": "abstention",
            "floor": _stage2_score(miss.floor),
            "best_score": _stage2_score(miss.best_score),
            "chunk_ids": [
                identifier for chunk_id in miss.chunk_ids if (identifier := guardrail.bounded_id(chunk_id)) is not None
            ],
            "scope_courts": [
                identifier for court_id in miss.scope_courts if (identifier := guardrail.bounded_id(court_id)) is not None
            ],
        }]

    scores = {hit["chunk_id"]: hit["stage2_score"] for hit in evidence or ()}
    by_position: dict[tuple[int, int], dict[str, object]] = {}
    for entry in hold_entries:
        position = entry["position"]
        paragraph, sentence = position["paragraph"], position["sentence"]
        if (
            entry["end"] != "removed" or entry["check"] is None or entry["reason"] is None
            or paragraph is None or sentence is None or (paragraph, sentence) in by_position
        ):
            continue
        # The report is in check order. Keep the first recorded reason for each removed sentence.
        chunk_ids = [chunk_id for chunk_id in entry["chunk_ids"] if chunk_id in scores]
        by_position[paragraph, sentence] = {
            "kind": "sentence_removed",
            "position": position,
            "check": entry["check"],
            "reason": entry["reason"],
            "chunk_ids": chunk_ids,
            "stage2_scores": [scores[chunk_id] for chunk_id in chunk_ids],
        }
    return list(by_position.values()) or None


def kept_values(turn: TurnLog, *, elapsed_ms: Callable[[], float]) -> dict[str, object]:
    """Project the turn's facts by column name before serialization."""

    outcome = turn.outcome or "disconnected"
    timings = dict(turn.timings_ms)
    if turn.snapshot_volumes_ms is not None and isfinite(turn.snapshot_volumes_ms):
        timings["snapshot_volumes"] = max(0.0, turn.snapshot_volumes_ms)
    if outcome in ("failed", "disconnected"):
        timings["total"] = elapsed_ms()

    provenance = dict(turn.provenance) if turn.provenance is not None else None
    if turn.has_form_request:
        if provenance is None:
            provenance = {}
        provenance["form_request"] = True
    if turn.thread is not None:
        if provenance is None:
            provenance = {}
        carry = provenance.get("carry")
        entry = dict(carry) if isinstance(carry, Mapping) else {
            "state": turn.thread.state, "thread_size": len(turn.thread.chunk_ids),
        }
        held_ids = [
            identifier for chunk_id in turn.thread.chunk_ids if (identifier := guardrail.bounded_id(chunk_id)) is not None
        ]
        entry["held_ids"] = held_ids
        entry["held_matter_ids"] = [identifier for identifier in held_ids if identifier in turn.thread.matter_ids]
        provenance["carry"] = entry
    objects = _out_of_corpus(provenance.pop("out_of_corpus_objects", None)) if provenance is not None else None
    report = None if outcome in ("abstained", "reply") or turn.support_level == "none" else turn.gate_report
    hold_entries = [_hold_entry(entry) for entry in report.entries[:HOLD_ENTRY_LIMIT]] if report is not None else []
    evidence = [_evidence_entry(hit) for hit in turn.evidence] if turn.evidence is not None else None
    return {
        "chat_id": guardrail.bounded_id(turn.chat_id),
        "message_id": guardrail.bounded_id(turn.message_id),
        "source": turn.source if turn.source in guardrail.SOURCE_VOCABULARY else guardrail.USER_SOURCE,
        "stop_after": turn.stop_after,
        "outcome": outcome,
        "failure_state": turn.failure_state.value if outcome == "failed" and turn.failure_state is not None else None,
        "failure_word": turn.failure_word if outcome == "failed" else None,
        "trip_family": turn.trip_family if outcome == "tripped" and turn.trip_family in guardrail.REFUSAL_BY_FAMILY else None,
        "product_version": product_version(),
        "eval_set_version": EVAL_SET_VERSION,
        "corpus_lockfiles": list(turn.corpus_lockfiles) if turn.corpus_lockfiles is not None else None,
        "generation_id": turn.generation_id,
        "embedding_space": turn.embedding_space,
        "generator_repository": turn.generator_repository,
        "retrieval_config_hash": turn.retrieval_config_hash,
        "overrides": turn.overrides,
        "plan_mode": turn.plan_mode,
        "timings_ms": timings,
        "provenance": provenance,
        "out_of_corpus_objects": objects,
        "pool": [_pool_entry(entry) for entry in turn.pool] if turn.pool is not None else None,
        "evidence": evidence,
        "engine_counters": [_attempt_entry(attempt) for attempt in turn.engine_counters] or None,
        "support_level": turn.support_level if turn.support_level in SUPPORT_LEVELS else None,
        "gate_report": _gate_report(report, hold_entries, turn.repair, final_set_size=len(evidence or ())),
        "misses": _misses(turn.miss, hold_entries, evidence),
        "failure_cause": turn.failure_cause if outcome == "failed" else None,
    }


def record_turn(turn: TurnLog, *, elapsed_ms: Callable[[], float]) -> dict[str, object] | None:
    """Dispatch the row silently and return the kept values if projection succeeded."""

    values: dict[str, object] | None = None
    try:
        values = kept_values(turn, elapsed_ms=elapsed_ms)
        bound = tuple(
            _json_column(values[column]) if column in _JSON_COLUMNS else values[column]
            for column in TURN_LOG_COLUMNS
        )
        guardrail.dispatch_event_row(
            TURN_LOG_TABLE, TURN_LOG_PARTITION_FUNCTION, TURN_LOG_COLUMNS, bound,
        )
    except Exception:  # noqa: BLE001 - recording cannot affect the response.
        pass
    return values
