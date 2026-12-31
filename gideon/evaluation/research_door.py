"""Send retrieval and full turns or probe Research through the eval identity's API door.

``send`` reads the retrieval reply; ``send_full`` and ``send_frozen`` read the named event stream.
"""

import json
import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
from itertools import pairwise
from sys import float_info
from types import MappingProxyType
from typing import Final, Literal, TypeGuard, cast, get_args, overload

from gideon.evaluation.turns import door
from gideon.host import report, stack
from gideon.host.render.api import API_SECRET_NAME, API_SERVICE_NAME
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.render.worker import COURT_PATTERN, GENERATION_PATTERN
from gideon.host.report import Problem, Timeout
from gideon.host.staging import DIGEST_PATTERN, LABEL_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.turn import events, frozen, notice, plan, research
from gideon.turn.finalset import (
    SUPPORT_EXEMPTIONS,
    SUPPORT_LEVELS,
    SupportExemption,
    SupportLevel,
)
from gideon.turn.states import State

TURN_PATH: Final = "/turn"
# exempt: a starting bound, corrected by the M1 reading.
TURN_TIMEOUT_SECONDS: Final = 60.0
# M5: twice the greater of the 300 s target and the 421 s p95 at 15 sessions, rounded up to a whole minute.
FULL_TURN_TIMEOUT_SECONDS: Final = 900.0
# An override key no release configuration holds, so the turn refuses it at admission,
# before it reads the record or a store.
PROBE_KEY: Final = "eval_probe"
PROBE_MESSAGE: Final = "Research availability probe."
SIBLING_FIX_COMMAND: Final = "sudo python3 -m tools.cistack up"
_EVENT_KINDS: Final = get_args(events.EventKind)
_END_WORDS: Final = get_args(events.EndWord)
_SENTENCE_KINDS: Final = get_args(events.SentenceKind)
_SENTENCE_SHOWN: Final = get_args(events.SentenceShown)
_VOTING_LEGS: Final = frozenset(
    leg if index == 0 else f"{leg}_{index}"
    for leg in ("dense", "lexical")
    for index in range(plan.PLAN_MAX_SUB_QUERIES + 1)
)


@dataclass(frozen=True, slots=True)
class Reply:
    """The checked retrieval facts used to score the pool and final set."""

    generation_id: str
    lockfiles: tuple[str, ...]
    config_hash: str
    chunk_ids: tuple[str, ...]
    latency_ms: float
    support_level: SupportLevel
    exemption: SupportExemption | None
    fused_chunk_ids: tuple[str, ...]
    floor_dropped_chunk_ids: frozenset[str]
    final_set_chunk_ids: tuple[str, ...]
    stage2_depth: int
    scope_courts: tuple[str, ...] | None
    scope_out_of_corpus: tuple[str, ...]
    leg_chunk_ids: Mapping[str, tuple[tuple[int, str], ...]]
    controlling_chunk_ids: tuple[tuple[int, str], ...]
    route: plan.PlanIntent | None = None


@dataclass(frozen=True, slots=True)
class FrozenRetrieval:
    """The checked retrieval facts for a turn over supplied evidence."""

    lockfiles: tuple[str, ...]
    support_level: SupportLevel
    final_set_chunk_ids: tuple[str, ...]
    latency_ms: float


@dataclass(frozen=True, slots=True)
class Passage:
    """A numbered passage sent in a Research turn."""

    number: int
    chunk_id: str
    doc_id: str
    text: str = field(repr=False)
    attribution: str | None = field(default=None, repr=False)
    # Chip display metadata leaves the existing evidence value comparison intact.
    name: str = field(default="", repr=False, compare=False)
    citation: str = field(default="", repr=False, compare=False)
    bare_citation: str = field(default="", repr=False, compare=False)
    badges: tuple[str, ...] = field(default=(), repr=False, compare=False)
    risk_parenthetical: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class PlacedCitation:
    """A passage number, rendered citation, optional sentence lead, and its tag run's quotations."""

    passage: int
    text: str = field(repr=False)
    lead: str | None = field(default=None, repr=False)
    # The passed quotations the turn pairs with this citation's tag run, marks included.
    paired: tuple[str, ...] = field(default=(), repr=False)
    # The passages of this citation's tag run in order, which a paired quotation tries in turn.
    run: tuple[int, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class QuotationSpan:
    """A terminal quotation's clean-text offsets and whole flag."""

    start: int
    end: int
    whole: bool


@dataclass(frozen=True, slots=True)
class SentenceSpan:
    """A terminal answer span with absent or unreadable fields held as None."""

    start: int | None
    end: int | None
    kind: events.SentenceKind | None
    shown: events.SentenceShown | None
    passages: tuple[int, ...] | None
    citations: tuple[PlacedCitation, ...] | None = None
    quotations: tuple[QuotationSpan, ...] | None = None


@dataclass(frozen=True, slots=True)
class ClosingPart:
    """A terminal answer's closing paragraph and its wire kind."""

    kind: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _TurnReply:
    """A streamed turn's checked facts, answer, and model and displayed texts."""

    retrieval: Reply | FrozenRetrieval
    evidence: tuple[str, ...]
    passages: tuple[Passage, ...] = field(repr=False)
    answer: str = field(repr=False)
    end: events.EndWord
    family: str | None = field(repr=False)
    attempts: int
    text_events: int
    timings_ms: Mapping[str, float | None] = field(repr=False)
    latency_ms: float
    elapsed: float | None
    scope_line: bool
    repair_seen: bool = False
    released: str = field(default="", repr=False)
    displayed: str = field(default="", repr=False)
    streamed: str = field(default="", repr=False)
    streamed_displayed: str = field(default="", repr=False)
    refusal: str | None = field(default=None, repr=False)
    sentences: tuple[SentenceSpan, ...] = ()
    parts: tuple[ClosingPart, ...] = ()


@dataclass(frozen=True, slots=True)
class FullReply(_TurnReply):
    """A full turn over retrieved evidence."""

    retrieval: Reply


@dataclass(frozen=True, slots=True)
class FrozenReply(_TurnReply):
    """A full turn over supplied evidence."""

    retrieval: FrozenRetrieval


@dataclass(frozen=True, slots=True)
class Failure:
    """A fixed failure code with the turn's state when an HTTP refusal was read."""

    code: Literal["turn-failed", "turn-cut", "turn-reply-invalid"]
    state: State | Literal["unknown"] | None = None


def _retrieve(
    io: Host, rendered_dir: PathLike, message: str, overrides: Mapping[str, object] | None,
    *, message_id: str | None = None, generation: str | None = None, chat_id: str | None = None,
) -> door.DoorReply:
    body: dict[str, object] = {"message": message, "stop_after": "retrieve"}
    if message_id is not None:
        body["message_id"] = message_id
    if overrides:
        body["overrides"] = dict(overrides)
    if generation is not None:
        body["generation"] = generation
    return door.request(
        io, rendered_dir, url=f"http://{API_SERVICE_NAME}:{ENGINE_PORT}{TURN_PATH}",
        body=body, max_time=TURN_TIMEOUT_SECONDS, keep_failure_detail=True, chat_id=chat_id,
    )


def _read_object(text: str) -> dict[str, object]:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _state(text: str) -> State | Literal["unknown"]:
    error = _read_object(text).get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str):
        try:
            return State(code)
        except ValueError:
            pass
    return "unknown"


def _unit_number(value: object) -> TypeGuard[int | float]:
    return (type(value) is int or type(value) is float) and 0 <= value <= 1


def _voting_leg_counts(legs: object) -> dict[str, int] | None:
    """Check the legs that ran and keep each voting leg's returned count."""

    if not isinstance(legs, dict):
        return None
    counts: dict[str, int] = {}
    for name, run in legs.items():
        returned = run.get("returned") if isinstance(run, dict) else None
        if type(returned) is not int or returned < 0:
            return None
        if name in ("controlling", "objects"):
            continue
        if name not in _VOTING_LEGS:
            return None
        counts[name] = returned
    return counts


def _chunk_ids(
    pool: object, floor: int | float, returned_by_leg: Mapping[str, int],
) -> tuple[
    tuple[str, ...], tuple[str, ...], frozenset[str],
    Mapping[str, tuple[tuple[int, str], ...]], tuple[tuple[int, str], ...],
] | None:
    """Validate the pool orders, floor drops, and stated leg and seat ranks."""

    if not isinstance(pool, list):
        return None
    by_rank: dict[int, str] = {}
    by_pool_rank: dict[int, str] = {}
    by_leg: dict[str, dict[int, str]] = {leg: {} for leg in returned_by_leg}
    controlling: dict[int, str] = {}
    seen: set[str] = set()
    floor_dropped: set[str] = set()
    for entry in pool:
        if not isinstance(entry, dict):
            return None
        rank, pool_rank, chunk_id = entry.get("rank"), entry.get("pool_rank"), entry.get("chunk_id")
        score, pinned = entry.get("stage2_score"), entry.get("pinned")
        leg_ranks, controlling_rank = entry.get("leg_ranks"), entry.get("controlling_rank")
        if (
            type(rank) is not int or not 1 <= rank <= len(pool) or rank in by_rank
            or type(pool_rank) is not int or not 1 <= pool_rank <= len(pool) or pool_rank in by_pool_rank
            or not isinstance(chunk_id, str) or DIGEST_PATTERN.fullmatch(chunk_id) is None
            or chunk_id in seen
            or type(pinned) is not bool
            or "stage2_score" not in entry or (score is not None and not _unit_number(score))
            or not isinstance(leg_ranks, dict) or "controlling_rank" not in entry
        ):
            return None
        for leg, leg_rank in leg_ranks.items():
            if leg not in by_leg or type(leg_rank) is not int or leg_rank <= 0:
                return None
            entries = by_leg[leg]
            if leg_rank in entries or len(entries) >= returned_by_leg[leg]:
                return None
            entries[leg_rank] = chunk_id
        if controlling_rank is not None:
            if type(controlling_rank) is not int or controlling_rank <= 0 or controlling_rank in controlling:
                return None
            controlling[controlling_rank] = chunk_id
        by_rank[rank] = chunk_id
        by_pool_rank[pool_rank] = chunk_id
        seen.add(chunk_id)
        if not pinned and score is not None and score < floor:
            floor_dropped.add(chunk_id)
    ranks = range(1, len(pool) + 1)
    return (
        tuple(by_rank[rank] for rank in ranks), tuple(by_pool_rank[rank] for rank in ranks),
        frozenset(floor_dropped),
        MappingProxyType({leg: tuple(sorted(entries.items())) for leg, entries in by_leg.items()}),
        tuple(sorted(controlling.items())),
    )


def _final_set_chunk_ids(final_set: object, fused_chunk_ids: tuple[str, ...]) -> tuple[str, ...] | None:
    """Require numbered hits that identify distinct chunks at their fused ranks."""

    if not isinstance(final_set, list):
        return None
    seen: set[str] = set()
    chunk_ids: list[str] = []
    for position, hit in enumerate(final_set, start=1):
        if not isinstance(hit, dict):
            return None
        number, chunk_id, pool_rank = hit.get("number"), hit.get("chunk_id"), hit.get("pool_rank")
        if (
            type(number) is not int or number != position
            or not isinstance(chunk_id, str) or chunk_id in seen
            or type(pool_rank) is not int or not 1 <= pool_rank <= len(fused_chunk_ids)
            or fused_chunk_ids[pool_rank - 1] != chunk_id
        ):
            return None
        seen.add(chunk_id)
        chunk_ids.append(chunk_id)
    return tuple(chunk_ids)


def _court_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(court, str) and re.fullmatch(COURT_PATTERN, court) is not None
        for court in value
    )


def _scope(provenance: Mapping[str, object]) -> tuple[tuple[str, ...] | None, tuple[str, ...]] | None:
    """Read the two court lists and distinguish an unscoped turn from an invalid reply."""

    filters = provenance.get("filters")
    if not isinstance(filters, dict) or "user_stated_scope" not in filters:
        return None
    scope = filters["user_stated_scope"]
    if scope is None:
        return None, ()
    if not isinstance(scope, dict):
        return None
    courts, out_of_corpus = scope.get("courts"), scope.get("out_of_corpus")
    if not _court_list(courts) or not _court_list(out_of_corpus):
        return None
    return tuple(courts), tuple(out_of_corpus)


def _parse_reply(body: str | dict[str, object]) -> Reply | Failure:
    data = _read_object(body) if isinstance(body, str) else body
    generation = data.get("generation")
    timings = data.get("timings_ms")
    if data.get("stage") != "retrieve" or not isinstance(generation, dict) or not isinstance(timings, dict):
        return Failure("turn-reply-invalid")
    gen_id, lockfiles = generation.get("gen_id"), generation.get("lockfiles")
    digest, total = data.get("retrieval_config_hash"), timings.get("total")
    support_level = data.get("support_level")
    if (
        not isinstance(gen_id, str) or re.fullmatch(GENERATION_PATTERN, gen_id) is None
        or not isinstance(lockfiles, list) or not lockfiles
        or not all(isinstance(label, str) and LABEL_PATTERN.fullmatch(label) for label in lockfiles)
        or not isinstance(digest, str) or DIGEST_PATTERN.fullmatch(digest) is None
        or (type(total) is not int and type(total) is not float) or not 0 <= total <= float_info.max
        or support_level not in SUPPORT_LEVELS
    ):
        return Failure("turn-reply-invalid")
    provenance = data.get("provenance")
    if not isinstance(provenance, dict) or provenance.get("evidence") == "frozen":
        return Failure("turn-reply-invalid")
    rerank, support = provenance.get("rerank"), provenance.get("support")
    if not isinstance(rerank, dict) or not isinstance(support, dict):
        return Failure("turn-reply-invalid")
    depth, floor, dropped = rerank.get("depth"), support.get("floor"), support.get("dropped")
    if type(depth) is not int or depth <= 0 or not _unit_number(floor) or type(dropped) is not int or dropped < 0:
        return Failure("turn-reply-invalid")
    exemption = support.get("exemption")
    if exemption is not None and (exemption not in SUPPORT_EXEMPTIONS or support_level != "none"):
        return Failure("turn-reply-invalid")
    route = provenance.get("route")
    if (
        "route" not in provenance
        or (route is not None and (not isinstance(route, str) or route not in plan.PLAN_INTENTS))
        or (exemption == "existence" and route != "existence")
    ):
        return Failure("turn-reply-invalid")
    scope = _scope(provenance)
    if scope is None:
        return Failure("turn-reply-invalid")
    scope_courts, scope_out_of_corpus = scope

    returned_by_leg = _voting_leg_counts(provenance.get("legs"))
    if returned_by_leg is None:
        return Failure("turn-reply-invalid")
    pool = _chunk_ids(data.get("pool"), floor, returned_by_leg)
    if pool is None:
        return Failure("turn-reply-invalid")
    chunk_ids, fused_chunk_ids, floor_dropped_chunk_ids, leg_chunk_ids, controlling_chunk_ids = pool
    if len(floor_dropped_chunk_ids) != dropped:
        return Failure("turn-reply-invalid")
    final_set_chunk_ids = _final_set_chunk_ids(data.get("final_set"), fused_chunk_ids)
    if final_set_chunk_ids is None or (support_level == "none") != (not final_set_chunk_ids):
        return Failure("turn-reply-invalid")
    return Reply(
        generation_id=gen_id,
        lockfiles=tuple(lockfiles),
        config_hash=digest,
        chunk_ids=chunk_ids,
        latency_ms=float(total),
        support_level=cast(SupportLevel, support_level),
        exemption=cast(SupportExemption | None, exemption),
        fused_chunk_ids=fused_chunk_ids,
        floor_dropped_chunk_ids=floor_dropped_chunk_ids,
        final_set_chunk_ids=final_set_chunk_ids,
        stage2_depth=depth,
        scope_courts=scope_courts,
        scope_out_of_corpus=scope_out_of_corpus,
        leg_chunk_ids=leg_chunk_ids,
        controlling_chunk_ids=controlling_chunk_ids,
        route=cast(plan.PlanIntent | None, route),
    )


def _parse_frozen_retrieval(
    data: dict[str, object], evidence: frozen.FrozenEvidence, passages: list[tuple[int, Passage]],
) -> FrozenRetrieval | Failure:
    """Check the frozen detail and streamed passages against the evidence sent."""

    provenance, timings = data.get("provenance"), data.get("timings_ms")
    if (
        data.keys() != {"final_set", "support_level", "timings_ms", "provenance"}
        or not isinstance(provenance, dict)
        or provenance.keys() != {"evidence", "corpus_lockfiles", "plan_mode", "history", "filters", "support"}
        or provenance.get("evidence") != "frozen" or provenance.get("plan_mode") != "off"
        or provenance.get("corpus_lockfiles") != list(evidence.lockfiles)
        or not isinstance(timings, dict)
    ):
        return Failure("turn-reply-invalid")
    total, support_level = timings.get("total"), data.get("support_level")
    if (
        (type(total) is not int and type(total) is not float) or not 0 <= total <= float_info.max
        or support_level not in SUPPORT_LEVELS or support_level == "none"
    ):
        return Failure("turn-reply-invalid")
    expected = tuple(passage.chunk_id for passage in evidence.passages)
    if (
        _final_set_chunk_ids(data.get("final_set"), expected) != expected
        or tuple(passage.chunk_id for _, passage in passages) != expected
        or any(rank != passage.number for rank, passage in passages)
    ):
        return Failure("turn-reply-invalid")
    return FrozenRetrieval(evidence.lockfiles, cast(SupportLevel, support_level), expected, float(total))


def _read_quotation_spans(quotations: object, start: int, end: int) -> tuple[QuotationSpan, ...] | None:
    if not isinstance(quotations, list):
        return None
    spans = []
    for entry in quotations:
        if not isinstance(entry, dict):
            return None
        first, last, whole = entry.get("start"), entry.get("end"), entry.get("whole")
        if type(first) is not int or type(last) is not int or type(whole) is not bool or not start <= first < last <= end:
            return None
        spans.append(QuotationSpan(first, last, whole))
    return tuple(spans)


def _read_sentence_span(span: Mapping[str, object], text: str) -> SentenceSpan:
    # Inline composition has already checked offsets and any supplied citations.
    kind, shown, citations = span.get("kind"), span.get("shown"), span.get("citations")
    start, end = cast(int, span["start"]), cast(int, span["end"])
    quotations = _read_quotation_spans(span.get("quotations"), start, end)
    placed = None
    if isinstance(citations, list):
        cursor = start
        lead: str | None = None
        readings = []
        # Inline composition sorts insertions, but reversed wire offsets lose the pairing.
        readable = quotations is not None and all(
            left["offset"] <= right["offset"] for left, right in pairwise(citations)
        )
        runs = _tag_runs(citations, text) if readable else []
        paired = _paired_quotations(runs, citations, quotations or (), text)
        for index, citation in enumerate(citations):
            members: tuple[int, ...] = ()
            quoted: tuple[str, ...] = ()
            if readable:
                offset = citation["offset"]
                candidate = text[cursor:offset]
                if "[SRC:" in candidate:
                    lead = None
                elif any(char.isalnum() for char in candidate):
                    lead = candidate
                cursor = offset
                run = next(number for number, members in enumerate(runs) if index in members)
                members = tuple(citations[member]["passage"] for member in runs[run])
                quoted = paired[run]
            readings.append(PlacedCitation(
                citation["passage"], citation["text"], lead if readable else None, quoted, members,
            ))
        placed = tuple(readings)
    return SentenceSpan(
        start=start, end=end,
        kind=cast(events.SentenceKind, kind) if kind in _SENTENCE_KINDS else None,
        shown=cast(events.SentenceShown, shown) if shown in _SENTENCE_SHOWN else None,
        passages=tuple(citation.passage for citation in placed) if placed is not None else None,
        citations=placed,
        quotations=quotations,
    )


def _tag_runs(citations: Sequence[Mapping[str, object]], text: str) -> list[list[int]]:
    """Group consecutive citations the turn read as one tag run: only whitespace lies between them."""

    runs: list[list[int]] = []
    for index, citation in enumerate(citations):
        previous = runs[-1][-1] if runs else None
        if previous is not None and not text[
            cast(int, citations[previous]["offset"]):cast(int, citation["offset"])
        ].strip():
            runs[-1].append(index)
        else:
            runs.append([index])
    return runs


def _paired_quotations(
    runs: Sequence[Sequence[int]], citations: Sequence[Mapping[str, object]],
    quotations: Sequence[QuotationSpan], text: str,
) -> list[tuple[str, ...]]:
    """Pair each quotation with the first tag run at or after its end, else the sentence's last run."""

    paired: list[list[str]] = [[] for _ in runs]
    if not runs:
        return []
    starts = [cast(int, citations[run[0]]["offset"]) for run in runs]
    for quotation in quotations:
        paired[min(bisect_left(starts, quotation.end), len(starts) - 1)].append(text[quotation.start:quotation.end])
    return [tuple(quotes) for quotes in paired]


def _cites_outside(spans: Sequence[SentenceSpan], supplied: int) -> bool:
    """Say whether a frozen turn's span names a passage it was not supplied."""

    return any(
        not 1 <= number <= supplied
        for span in spans
        for number in (*(span.passages or ()), *(citation.passage for citation in span.citations or ()))
    )


def _parse_answer(
    data: dict[str, object], retrieval: Reply | FrozenRetrieval, passages: tuple[Passage, ...], attempts: int,
    text_events: int, elapsed: float | None, *, repair_seen: bool,
    streamed: str, streamed_displayed: str,
) -> FullReply | FrozenReply | Failure:
    released, end = data.get("text"), data.get("end")
    raw_timings = data.get("timings_ms")
    if not isinstance(released, str) or end not in _END_WORDS or not isinstance(raw_timings, dict):
        return Failure("turn-reply-invalid")
    exemption = retrieval.exemption if isinstance(retrieval, Reply) else None
    if retrieval.support_level == "none":
        expected_end = "abstained" if exemption is None else "complete"
        if end != expected_end or passages or attempts:
            return Failure("turn-reply-invalid")
    elif end == "abstained" or not attempts:
        return Failure("turn-reply-invalid")

    family: str | None = None
    if end == "tripped":
        raw_family = data.get("family")
        if not isinstance(raw_family, str):
            return Failure("turn-reply-invalid")
        family = raw_family
    elif "family" in data:
        return Failure("turn-reply-invalid")

    total = raw_timings.get("total")
    if (type(total) is not int and type(total) is not float) or not 0 <= total <= float_info.max:
        return Failure("turn-reply-invalid")
    for value in raw_timings.values():
        if value is not None and type(value) is not int and type(value) is not float:
            return Failure("turn-reply-invalid")

    raw_parts = data.get("parts", [])
    sentences = data.get("sentences", [])
    try:
        composed = events.compose_reply(released, sentences, raw_parts)
        displayed = events.compose_inline(released, sentences)
    except ValueError:
        return Failure("turn-reply-invalid")
    parts = tuple(
        ClosingPart(part["kind"], part["text"]) for part in cast(Sequence[events.ClosingPartPayload], raw_parts)
    )
    refusals = [part.text for part in parts if part.kind == "refusal"]
    if len(refusals) > 1 or bool(refusals) != (end == "tripped"):
        return Failure("turn-reply-invalid")
    if exemption == "existence":
        scope_line = notice.EXISTENCE_SCOPE in released
    else:
        scope_line = any(
            part.kind == "reach" and notice.EXISTENCE_SCOPE in part.text
            for part in parts
        )
    spans = tuple(_read_sentence_span(span, released) for span in cast(list[dict[str, object]], sentences))
    if isinstance(retrieval, FrozenRetrieval) and _cites_outside(spans, len(passages)):
        return Failure("turn-reply-invalid")
    build = partial(FullReply, retrieval) if isinstance(retrieval, Reply) else partial(FrozenReply, retrieval)
    return build(
        tuple(passage.chunk_id for passage in passages), passages, composed, cast(events.EndWord, end),
        family, attempts, text_events, MappingProxyType(raw_timings), float(total), elapsed,
        scope_line=scope_line, repair_seen=repair_seen,
        released=released, displayed=displayed, streamed=streamed, streamed_displayed=streamed_displayed,
        refusal=refusals[0] if refusals else None, sentences=spans, parts=parts,
    )


@overload
def _parse_full_reply(reply: door.DoorReply, *, evidence: None = None) -> FullReply | Failure: ...


@overload
def _parse_full_reply(reply: door.DoorReply, *, evidence: frozen.FrozenEvidence) -> FrozenReply | Failure: ...


def _parse_full_reply(
    reply: door.DoorReply, *, evidence: frozen.FrozenEvidence | None = None,
) -> FullReply | FrozenReply | Failure:
    passages: list[tuple[int, Passage]] = []
    retrieval: Reply | FrozenRetrieval | None = None
    attempts = 0
    streamed: list[str] = []
    streamed_displayed: list[str] = []
    repair_seen = False
    for position, record in enumerate(reply.named_events, start=1):
        if record.name not in _EVENT_KINDS:
            return Failure("turn-reply-invalid")
        data = _read_object(record.payload)
        stage = data.get("stage")
        match record.name:
            case "passage" if retrieval is None:
                number, rank, chunk_id = data.get("number"), data.get("pool_rank"), data.get("chunk_id")
                document, payload = data.get("document"), data.get("payload")
                name, citation = data.get("name"), data.get("citation")
                bare_citation, badges = data.get("bare_citation"), data.get("badges")
                risk_parenthetical = data.get("risk_parenthetical")
                doc_id = payload.get("doc_id") if isinstance(payload, dict) else None
                if (
                    type(number) is not int or number != len(passages) + 1
                    or type(rank) is not int or rank < 1 or not isinstance(chunk_id, str)
                    or not isinstance(document, str) or not document
                    or not isinstance(doc_id, str) or not doc_id
                    or not isinstance(name, str) or not name
                    or not isinstance(citation, str) or not citation
                    or not isinstance(bare_citation, str)
                    or not isinstance(badges, list) or any(not isinstance(badge, str) for badge in badges)
                    or "risk_parenthetical" not in data
                    or (risk_parenthetical is not None and not isinstance(risk_parenthetical, str))
                ):
                    return Failure("turn-reply-invalid")
                attribution = data.get("attribution")
                passages.append((rank, Passage(
                    number, chunk_id, doc_id, document,
                    attribution=attribution if isinstance(attribution, str) and attribution else None,
                    name=name, citation=citation, bare_citation=bare_citation,
                    badges=tuple(badges), risk_parenthetical=risk_parenthetical,
                )))
            case "phase" if stage == "retrieve" and retrieval is None:
                body = data.get("retrieval")
                if not isinstance(body, dict):
                    return Failure("turn-reply-invalid")
                parsed = _parse_reply(body) if evidence is None else _parse_frozen_retrieval(body, evidence, passages)
                if isinstance(parsed, Failure):
                    return parsed
                retrieval = parsed
                if isinstance(retrieval, Reply) and any(
                    rank > len(retrieval.fused_chunk_ids) or retrieval.fused_chunk_ids[rank - 1] != passage.chunk_id
                    for rank, passage in passages
                ):
                    return Failure("turn-reply-invalid")
            case "phase" if stage == "generate" and retrieval is not None and not repair_seen:
                attempt = data.get("attempt")
                if type(attempt) is not int or attempt != attempts + 1 or attempt > 2:
                    return Failure("turn-reply-invalid")
                attempts = attempt
            case "phase" if stage == "repair" and attempts and not repair_seen:
                sent = data.get("sent")
                if type(sent) is not int or sent < 1:
                    return Failure("turn-reply-invalid")
                repair_seen = True
            case "text" if attempts:
                text = data.get("text")
                if not isinstance(text, str):
                    return Failure("turn-reply-invalid")
                try:
                    displayed = events.compose_inline(text, data.get("sentences", []))
                except ValueError:
                    return Failure("turn-reply-invalid")
                if evidence is not None and _cites_outside(
                    tuple(_read_sentence_span(span, text) for span in cast(list[dict[str, object]], data.get("sentences", []))),
                    len(evidence.passages),
                ):
                    return Failure("turn-reply-invalid")
                streamed.append(text)
                streamed_displayed.append(displayed)
            # The service's catch-all can fail the turn before its phases are sent.
            case "failure" if position == len(reply.named_events) and isinstance(data.get("error"), dict):
                return Failure("turn-failed", _state(record.payload))
            case "answer" if retrieval is not None and position == len(reply.named_events):
                return _parse_answer(
                    data, retrieval, tuple(passage for _, passage in passages),
                    attempts, len(streamed), reply.elapsed, repair_seen=repair_seen,
                    streamed="".join(streamed), streamed_displayed="".join(streamed_displayed),
                )
            case _:
                return Failure("turn-reply-invalid")
    return Failure("turn-reply-invalid")


def _refusal(reply: door.DoorReply) -> Failure | None:
    """Map a cut, an HTTP refusal, or a door problem to its fixed failure."""

    if isinstance(reply.problem, Timeout):
        return Failure("turn-cut")
    if reply.status is not None and reply.status != HTTPStatus.OK:
        return Failure("turn-failed", _state(reply.body_text))
    if reply.status != HTTPStatus.OK or reply.problem is not None:
        return Failure("turn-failed")
    return None


def send(
    io: Host, rendered_dir: PathLike, message: str, overrides: Mapping[str, object] | None = None,
    *, message_id: str | None = None, generation: str | None = None, chat_id: str | None = None,
) -> Reply | Failure:
    """Run one retrieval turn and retain only checked facts or a fixed failure."""

    reply = _retrieve(io, rendered_dir, message, overrides, message_id=message_id, generation=generation, chat_id=chat_id)
    refused = _refusal(reply)
    if refused is not None:
        return refused
    return _parse_reply(reply.body_text)


def send_full(
    io: Host, rendered_dir: PathLike, message: str, overrides: Mapping[str, object] | None = None,
    *, message_id: str | None = None, generation: str | None = None, chat_id: str | None = None,
) -> FullReply | Failure:
    """Run a full Research turn and return its checked terminal outcome."""

    body: dict[str, object] = {"message": message}
    if message_id is not None:
        body["message_id"] = message_id
    if overrides:
        body["overrides"] = dict(overrides)
    if generation is not None:
        body["generation"] = generation
    reply = door.request(
        io, rendered_dir, url=f"http://{API_SERVICE_NAME}:{ENGINE_PORT}{TURN_PATH}",
        body=body, max_time=FULL_TURN_TIMEOUT_SECONDS, keep_failure_detail=True,
        named_events=True, chat_id=chat_id,
    )
    refused = _refusal(reply)
    if refused is not None:
        return refused
    if not reply.is_stream:
        return Failure("turn-reply-invalid")
    return _parse_full_reply(reply)


def send_frozen(
    io: Host, rendered_dir: PathLike, message: str, evidence: Mapping[str, object],
    overrides: Mapping[str, object] | None = None, *, message_id: str | None = None, chat_id: str | None = None,
) -> FrozenReply | Failure:
    """Run a full Research turn on eval-supplied evidence."""

    body: dict[str, object] = {"message": message, "evidence": dict(evidence)}
    if message_id is not None:
        body["message_id"] = message_id
    if overrides:
        if overrides.keys() - set(research.RESEARCH_OVERRIDE_KEYS):
            return Failure("turn-failed", State.OVERRIDE_NOT_ALLOWED)
        body["overrides"] = dict(overrides)
    reply = door.request(
        io, rendered_dir, url=f"http://{API_SERVICE_NAME}:{ENGINE_PORT}{TURN_PATH}",
        body=body, max_time=FULL_TURN_TIMEOUT_SECONDS, keep_failure_detail=True,
        named_events=True, chat_id=chat_id,
    )
    refused = _refusal(reply)
    if refused is not None:
        return refused
    if not reply.is_stream:
        return Failure("turn-reply-invalid")
    try:
        supplied = frozen.read(body["evidence"])
    except frozen.FrozenEvidenceError:
        return Failure("turn-reply-invalid")
    return _parse_full_reply(reply, evidence=supplied)


def probe(io: Host, rendered_dir: PathLike, *, sibling: bool = False) -> Problem | None:
    """Require an override refusal before the turn can read the record or stores.

    The CI sibling keeps its own rendered tree and API key, so its refusals name
    the sibling's re-render rather than production's upgrade, rotation, or apply.
    """

    reply = _retrieve(io, rendered_dir, PROBE_MESSAGE, {PROBE_KEY: True})
    if reply.status == HTTPStatus.BAD_REQUEST and _state(reply.body_text) is State.OVERRIDE_NOT_ALLOWED:
        return None
    if sibling and reply.status in (HTTPStatus.NOT_FOUND, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return Problem(
            f"the CI sibling's Research probe was refused (HTTP {reply.status})",
            f"Run {SIBLING_FIX_COMMAND} from this checkout to re-render the sibling, then retry.",
        )
    if reply.status == HTTPStatus.NOT_FOUND:
        return Problem(
            "the API service does not serve /turn",
            f"Run {report.command('upgrade <tag>')} with a release that serves /turn, then retry.",
        )
    if reply.status == HTTPStatus.UNAUTHORIZED:
        return Problem(
            "the Research probe's API key was refused",
            f"Run {report.command(f'secrets rotate {API_SECRET_NAME}')}, then retry.",
        )
    if reply.status == HTTPStatus.FORBIDDEN:
        return Problem(
            "the Research probe's eval identity was refused",
            f"Run {report.command('render --diff')} to compare the API service's eval identity with "
            f"this checkout's, run {report.command('apply')} when they differ, then retry.",
        )
    return Problem(
        "the Research probe did not receive the expected override refusal",
        f"Run {stack.logs_fix(rendered_dir, API_SERVICE_NAME)}, then retry.",
    )
