"""Build provenance for the retrieval reply, the Legal prompt, and the status line."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol, cast

from gideon.turn import casenames, lookedfor
from gideon.turn.fusion import FusionResult
from gideon.turn.notice import LookedForFacts, LookedForItem, OverflowCounts
from gideon.turn.plan import PLAN_VERSION, QueryPlan
from gideon.turn.prompt import (
    Instruction,
    ObjectReference,
    OutOfCorpusCourt,
    OutOfCorpusObject,
    PromptProvenance,
    stated_scope_line,
)

if TYPE_CHECKING:
    from gideon.turn.config import RetrievalConfig
    from gideon.turn.finalset import FinalSet, SupportExemption
    from gideon.turn.fusion import LegHit
    from gideon.turn.history import HistoryCounts
    from gideon.turn.objectleg import ObjectLegResult, SearchResult
    from gideon.turn.objects import TurnObject
    from gideon.turn.plan import PlanIntent, PlanOutcome
    from gideon.turn.scope import CourtFile, SearchedCorpus, StatedScope
    from gideon.turn.snapshot import SnapshotVerdict


class _Generation(Protocol):
    @property
    def gen_id(self) -> str: ...

    @property
    def collection(self) -> str: ...

    @property
    def lockfiles(self) -> Sequence[str]: ...

    @property
    def embedding_space(self) -> str: ...


@dataclass(frozen=True, slots=True)
class LegRun:
    """The store and depth of one leg, with the number of hits it returned."""

    store: str
    limit: int
    returned: int


@dataclass(frozen=True, slots=True)
class ControllingLegRun(LegRun):
    """A controlling leg's run and the sorted court ids in its filter."""

    courts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AmendmentRun:
    """The amendment search's triggering object indices and retrieval counts."""

    ran: bool = False
    triggering_objects: tuple[int, ...] = ()
    dense_returned: int = 0
    lexical_returned: int = 0
    controlling_returned: int = 0
    later_copies_substituted: int = 0
    candidates_read: int = 0


@dataclass(frozen=True, slots=True)
class MatterCopies:
    """Copies beside the seat; the count includes the unlisted remainder no whole check reached."""

    count: int
    members: tuple[tuple[str, str], ...]
    unchecked: int = 0


@dataclass(frozen=True, slots=True)
class MatterRun:
    """Matter leg counts by knowledge base and the ids that returned each dealt chunk."""

    gen_id: str | None
    reservation: int
    counts: Mapping[str, Mapping[str, int]]
    seats: Mapping[str, tuple[str, ...]]
    copies: Mapping[str, Mapping[str, MatterCopies]] = field(default_factory=dict)
    documents: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RequestSpan:
    """A retrieval request's start and end on the monotonic clock in seconds."""

    start: float
    end: float

    @property
    def seconds(self) -> float:
        return self.end - self.start


@dataclass(frozen=True, slots=True)
class CaseNameOccurrenceRecord:
    """The standing form's offsets and its object index where it became one."""

    start: int
    end: int
    object_index: int | None = None


@dataclass(frozen=True, slots=True)
class CaseNameRow:
    """One distinct name's occurrences and the record match's outcome."""

    occurrences: tuple[CaseNameOccurrenceRecord, ...]
    outcome: Literal["searched", "past_cap", "no_case", "too_many", "past_bound", "scope_moved"]
    candidates: int
    matched: int
    form: Literal["longer", "shorter"] | None = None
    case_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class CaseNameRun:
    """The case-name search before the object leg's cap is applied, with its request spans."""

    state: Literal["off", "none_read", "ran"] = "off"
    names_read: int = 0
    forms_sent: int = 0
    candidates_read: int = 0
    names_searched: int = 0
    no_case: int = 0
    too_many: int = 0
    past_bound: int = 0
    scope_moved: bool = False
    candidates_span: RequestSpan | None = None
    record_span: RequestSpan | None = None
    rows: tuple[CaseNameRow, ...] = ()


def span_union_seconds(spans: Sequence[RequestSpan | None]) -> float:
    """Return the duration covered by the request spans, counting overlap once."""

    ordered = sorted((span for span in spans if span is not None), key=lambda span: span.start)
    if not ordered:
        return 0.0
    first, *rest = ordered
    store_seconds = first.seconds
    covered_until = first.end
    for span in rest:
        store_seconds += max(0.0, span.end - max(covered_until, span.start))
        covered_until = max(covered_until, span.end)
    return store_seconds


def retrieval_milliseconds(spans: Sequence[RequestSpan | None], fusion_seconds: float) -> float:
    """Return elapsed retrieval request time, counting overlap once, plus fusion time."""

    return (span_union_seconds(spans) + fusion_seconds) * 1000


@dataclass(frozen=True, slots=True)
class TurnTimings:
    """Elapsed seconds for the turn stages and spans for the retrieval requests."""

    record: float
    extraction: float
    plan: float
    embedding: float
    dense: Sequence[RequestSpan]
    controlling: RequestSpan | None
    lexical: Sequence[RequestSpan]
    objects: RequestSpan | None
    fusion: float
    rerank_passages: float
    rerank_queue: float
    rerank: float
    passages: float
    total: float
    history: float = 0.0
    servable: Sequence[RequestSpan] = ()
    later_copies: RequestSpan | None = None
    citation_prior: RequestSpan | None = None
    carry: float = 0.0
    attachments: float = 0.0
    amendment_search: float = 0.0
    matters: float | None = None
    matter_spans: tuple[RequestSpan, ...] = ()
    case_name_spans: Sequence[RequestSpan] = ()
    cited_cases: float = 0.0

    def to_milliseconds(self) -> dict[str, float]:
        return {
            "record": self.record * 1000,
            "extraction": self.extraction * 1000,
            "history": self.history * 1000,
            "plan": self.plan * 1000,
            "embedding": self.embedding * 1000,
            "dense": span_union_seconds(self.dense) * 1000,
            "controlling": self.controlling.seconds * 1000 if self.controlling is not None else 0.0,
            "lexical": span_union_seconds(self.lexical) * 1000,
            "objects": self.objects.seconds * 1000 if self.objects is not None else 0.0,
            "later_copies": self.later_copies.seconds * 1000 if self.later_copies is not None else 0.0,
            "citation_prior": self.citation_prior.seconds * 1000 if self.citation_prior is not None else 0.0,
            "carry": self.carry * 1000,
            "attachments": self.attachments * 1000,
            "fusion": self.fusion * 1000,
            "rerank_passages": self.rerank_passages * 1000,
            "rerank_queue": self.rerank_queue * 1000,
            "rerank": self.rerank * 1000,
            "passages": self.passages * 1000,
            "amendment_search": self.amendment_search * 1000,
            **({"matters": self.matters * 1000} if self.matters is not None else {}),
            "cited_cases": self.cited_cases * 1000,
            "retrieval": retrieval_milliseconds(
                (
                    *self.dense, self.controlling, *self.lexical, self.objects, *self.servable, self.later_copies,
                    *self.matter_spans, *self.case_name_spans,
                ),
                self.fusion,
            ),
            "total": self.total * 1000,
        }


def plan_provenance(outcome: PlanOutcome | None) -> dict[str, object] | None:
    """Summarize a plan outcome by its version, words, and counts, or None when no step ran."""

    if outcome is None:
        return None
    fields: dict[str, object]
    if isinstance(outcome, QueryPlan):
        fields = {
            "intent": outcome.intent,
            "sub_queries": len(outcome.sub_queries),
            "longest_sub_query_chars": max(map(len, outcome.sub_queries)),
            "completion_tokens": outcome.completion_tokens,
            "case_names": len(outcome.case_names),
            "case_names_dropped": outcome.case_names_dropped,
            "fallback": None,
            "fallback_detail": None,
        }
    else:
        fields = {
            "intent": None,
            "sub_queries": 0,
            "longest_sub_query_chars": 0,
            "completion_tokens": None,
            "case_names": 0,
            "case_names_dropped": 0,
            "fallback": outcome.reason,
            "fallback_detail": outcome.detail if outcome.reason == "invalid" else None,
        }
    return {"version": PLAN_VERSION, "history_messages": outcome.history_messages, **fields}


@dataclass(frozen=True, slots=True)
class _UnresolvedObject:
    object_type: str
    resolved: str
    citing_chunk_ids: tuple[str, ...]


def _hits_by_name(results: Sequence[SearchResult]) -> dict[str, list[LegHit]]:
    hits: dict[str, list[LegHit]] = {}
    for result in results:
        hits.setdefault(result.search.name, []).extend(result.hits)
    return hits


def _out_of_corpus_objects(
    objects: Sequence[TurnObject], object_leg: ObjectLegResult, stated_scope: StatedScope | None,
) -> dict[int, _UnresolvedObject]:
    unresolved: dict[int, _UnresolvedObject] = {}
    resolved = "unresolved" if stated_scope is None else "unresolved_in_scope"
    past_cap = set(object_leg.past_cap)
    for obj in objects:
        if obj.index in past_cap:
            continue
        hits = _hits_by_name(object_leg.by_object.get(obj.index, ()))
        matched = bool(hits.get("held")) if obj.exact.type == "case_cite" else any(hits.values())
        if not matched:
            unresolved[obj.index] = _UnresolvedObject(
                obj.exact.type, resolved, tuple(hit.chunk_id for hit in hits.get("citing", ())),
            )
    return unresolved


def out_of_corpus_case_cites(
    objects: Sequence[TurnObject], object_leg: ObjectLegResult, stated_scope: StatedScope | None,
) -> tuple[TurnObject, ...]:
    """Return the case cites that get an out-of-corpus entry."""

    unresolved = _out_of_corpus_objects(objects, object_leg, stated_scope)
    return tuple(obj for obj in objects if obj.exact.type == "case_cite" and obj.index in unresolved)


@dataclass(frozen=True, slots=True)
class CaseCiteOutcome:
    """The snapshot verdict and recognized court for an unresolved case cite."""

    snapshot: SnapshotVerdict | None = field(repr=False)
    court: str | None = field(repr=False)


def _out_of_corpus_courts(
    stated_scope: StatedScope | None, court_file: CourtFile,
) -> tuple[OutOfCorpusCourt, ...]:
    outside_courts = () if stated_scope is None else stated_scope.out_of_corpus
    return tuple(OutOfCorpusCourt(court, court_file.court_name(court)) for court in outside_courts)


def _named_courts(stated_scope: StatedScope | None, court_file: CourtFile) -> tuple[str, ...]:
    named = () if stated_scope is None else stated_scope.named
    return tuple(court_file.court_name(match.court) for match in named)


def _unseated_indices(final_set: FinalSet) -> Sequence[int]:
    return cast(Sequence[int], final_set.counts.get("objects_unseated", ()))


@dataclass(frozen=True, slots=True)
class StatusLineFacts:
    """The retrieval facts shown on the turn's status line."""

    lockfiles: tuple[str, ...] = field(repr=False)
    named_courts: tuple[str, ...] = field(repr=False)
    out_of_corpus_courts: tuple[str, ...] = field(repr=False)
    out_of_corpus_object_count: int
    fallback: bool
    passage_count: int
    budget_emptied: bool
    scope_emptied: bool
    overflow: OverflowCounts
    carried_count: int = 0
    cited_case_count: int = 0


def status_line_facts(
    *, lockfiles: Sequence[str], plan_outcome: PlanOutcome | None, objects: Sequence[TurnObject],
    object_leg: ObjectLegResult, stated_scope: StatedScope | None, final_set: FinalSet, court_file: CourtFile,
    out_of_corpus_scope: bool,
) -> StatusLineFacts:
    """Read the searched labels, named scope, unresolved references, and final set size."""

    passage_count = len(final_set.hits) - final_set.carried_count - final_set.cited_case_count
    return StatusLineFacts(
        lockfiles=tuple(lockfiles),
        named_courts=_named_courts(stated_scope, court_file),
        out_of_corpus_courts=tuple(court.name for court in _out_of_corpus_courts(stated_scope, court_file)),
        # A repeated reference shares its leg, so it counts once, as the overflow counts do.
        out_of_corpus_object_count=len({
            object_leg.owners.get(index, index) for index in _out_of_corpus_objects(objects, object_leg, stated_scope)
        }),
        fallback=plan_outcome is not None and plan_outcome.mode == "fallback",
        passage_count=passage_count,
        carried_count=final_set.carried_count,
        cited_case_count=final_set.cited_case_count,
        budget_emptied=passage_count == 0 and cast(int, final_set.counts["budget_dropped"]) > 0,
        scope_emptied=out_of_corpus_scope,
        overflow=OverflowCounts(
            searched=len(set(object_leg.owners.values())), past_cap=object_leg.past_cap_legs,
            unseated=len(_unseated_indices(final_set)),
        ),
    )


def looked_for_facts(
    *, objects: Sequence[TurnObject], object_leg: ObjectLegResult, stated_scope: StatedScope | None,
) -> LookedForFacts:
    """Read the question's own references over the completed objects the object leg ran on.

    A case named by its parties and searched by name is listed by kind, never as typed. A
    query plan's caption is left out, so the text never depends on the model's plan.
    """

    own = []
    for obj in objects:
        if obj.exact.pattern_id == casenames.CASE_NAME_PATTERN_ID:
            if obj.index in object_leg.owners:
                own.append((obj.index, LookedForItem("case_name")))
        elif (item := lookedfor.looked_for_item(obj.exact, obj.indexed_spelling)) is not None:
            own.append((obj.index, item))
    unresolved = _out_of_corpus_objects(objects, object_leg, stated_scope)
    past_cap = set(object_leg.past_cap)
    references = []
    for index, item in own:
        if index in past_cap:
            continue
        owner = object_leg.owners.get(index)
        references.append((item, owner, owner is not None and index in unresolved))
    return lookedfor.looked_for_facts(references, recognized=bool(own), scoped=stated_scope is not None)


def prompt_provenance(
    *, version: Instruction, lockfiles: Sequence[str], plan_outcome: PlanOutcome | None, objects: Sequence[TurnObject],
    object_leg: ObjectLegResult, stated_scope: StatedScope | None, final_set: FinalSet, court_file: CourtFile,
    searched_corpus: SearchedCorpus,
) -> PromptProvenance:
    """Describe the searched corpus and reference outcomes for the Legal prompt."""

    final_chunk_ids = {hit.chunk_id for hit in final_set.hits}
    unresolved = _out_of_corpus_objects(objects, object_leg, stated_scope)
    past_cap = set(object_leg.past_cap)
    unseated = set(_unseated_indices(final_set))
    filter_lines: tuple[str, ...] = ()
    if stated_scope is not None:
        named = _named_courts(stated_scope, court_file)
        filter_lines = (stated_scope_line(named, searched_corpus.court_names, version=version),)
    return PromptProvenance(
        lockfiles=tuple(lockfiles),
        plan_mode="off" if plan_outcome is None else plan_outcome.mode,
        filter_lines=filter_lines,
        out_of_corpus_objects=tuple(
            OutOfCorpusObject(index, obj.object_type, obj.resolved, not final_chunk_ids.isdisjoint(obj.citing_chunk_ids))
            for index, obj in unresolved.items()
        ),
        out_of_corpus_courts=_out_of_corpus_courts(stated_scope, court_file),
        unsearched_objects=tuple(ObjectReference(obj.index, obj.exact.type) for obj in objects if obj.index in past_cap),
        unseated_objects=tuple(
            ObjectReference(obj.index, obj.exact.type) for obj in objects if object_leg.owners.get(obj.index) in unseated
        ),
        carried_numbers=tuple(hit.number for hit in final_set.hits if hit.seat == "carried"),
        cited_case_numbers=tuple(hit.number for hit in final_set.hits if hit.seat == "cited_case"),
    )


def _stated_scope_provenance(stated_scope: StatedScope | None) -> dict[str, object] | None:
    if stated_scope is None:
        return None
    return {
        "named": [{"court": named.court, "start": named.start, "end": named.end} for named in stated_scope.named],
        "courts": list(stated_scope.courts),
        "out_of_corpus": list(stated_scope.out_of_corpus),
        "names_installed": stated_scope.names_installed,
    }


def _support_provenance(
    final_set: FinalSet, config: RetrievalConfig, *, every_instance: bool, exemption: SupportExemption | None,
    out_of_corpus_scope: bool,
) -> dict[str, object]:
    return {
        "level": final_set.support_level,
        "count": final_set.counts.get("own_hits", len(final_set.hits) - final_set.carried_count - final_set.cited_case_count),
        "thin_below": config["abstention.thin_below"],
        "floor": final_set.counts.get("floor"),
        "dropped": final_set.counts.get("floor_dropped", 0),
        "best_under_floor": final_set.counts.get("best_under_floor"),
        "question": {"kind": "law", "decided_by": "default", "every_instance": every_instance},
        "exemption": exemption,
        "out_of_corpus_scope": out_of_corpus_scope,
    }


def _amendment_provenance(run: AmendmentRun | None, final_set: FinalSet) -> dict[str, object]:
    run = run if run is not None else AmendmentRun()
    counts = final_set.counts if run.ran else {}
    return {
        **asdict(run),
        "triggering_objects": list(run.triggering_objects),
        **{key: counts.get(key, 0) for key in (
            "amendment_candidates", "amendment_seated", "amendment_under_floor", "amendment_repeats",
        )},
        "appended": sum(entry.appended for entry in final_set.appended_entries),
    }


def _matter_provenance(
    run: MatterRun | None, granted: Sequence[str], fusion: FusionResult, final_set: FinalSet, config: RetrievalConfig,
) -> dict[str, object]:
    """Credit each surviving seat to every grant that returned it, including shared chunks."""
    if run is None or not granted:
        return {"gen_id": None, "reservation": config["reservations.matter"], "by_kb": {}}

    pool_seats: Counter[str] = Counter()
    final_hits: Counter[str] = Counter()
    copies: dict[str, dict[str, object]] = {kb: {} for kb in granted}
    final_ids = {hit.chunk_id for hit in final_set.hits if hit.seat != "carried"}
    for entry in fusion.entries:
        if entry.matter_rank is None:
            continue
        ids = run.seats[entry.chunk_id]
        pool_seats.update(ids)
        for kb in ids:
            group = run.copies.get(entry.chunk_id, {}).get(kb)
            if kb in copies and group is not None and group.count:
                copies[kb][entry.chunk_id] = {
                    "count": group.count,
                    "unchecked": group.unchecked,
                    "members": [{"chunk_id": chunk, "doc_id": doc} for chunk, doc in group.members],
                }
        if entry.chunk_id in final_ids:
            final_hits.update(ids)

    return {
        "gen_id": run.gen_id,
        "reservation": run.reservation,
        "by_kb": {
            kb: {
                "dense": run.counts[kb]["dense"],
                "lexical": run.counts[kb]["lexical"],
                **({"documents": dict(run.documents[kb])} if kb in run.documents else {}),
                "pool_seats": pool_seats[kb],
                "final_hits": final_hits[kb],
                "copies": copies[kb],
            }
            for kb in granted
        },
    }


def _case_name_provenance(run: CaseNameRun, object_leg: ObjectLegResult) -> dict[str, object]:
    past_cap = set(object_leg.past_cap)
    newly_capped = 0
    rows: list[dict[str, object]] = []
    for row in run.rows:
        outcome = row.outcome
        if outcome == "searched" and any(occurrence.object_index in past_cap for occurrence in row.occurrences):
            outcome = "past_cap"
            newly_capped += 1
        rows.append({
            "occurrences": [asdict(occurrence) for occurrence in row.occurrences],
            "outcome": outcome,
            "candidates": row.candidates,
            "matched": row.matched,
            "form": row.form,
            "case_ids": list(row.case_ids),
        })
    return {
        "state": run.state,
        "names_read": run.names_read,
        "forms_sent": run.forms_sent,
        "candidates_read": run.candidates_read,
        "names_searched": run.names_searched - newly_capped,
        "no_case": run.no_case,
        "too_many": run.too_many,
        "past_bound": run.past_bound,
        "scope_moved": run.scope_moved,
        "rows": rows,
    }


def retrieval_provenance(
    *, config: RetrievalConfig, collection: str, legs: Mapping[str, LegRun], fusion: FusionResult,
    objects: Sequence[TurnObject], object_leg: ObjectLegResult, stated_scope: StatedScope | None, final_set: FinalSet,
    plan_outcome: PlanOutcome | None, route: PlanIntent | None, sub_queries: Sequence[Mapping[str, str | int]],
    exemption: SupportExemption | None, out_of_corpus_scope: bool, history_counts: HistoryCounts, every_instance: bool,
    carry: dict[str, object],
    attachments: dict[str, int],
    cited_cases: dict[str, object],
    case_cite_outcomes: Mapping[int, CaseCiteOutcome] | None = None,
    later_copies: dict[str, object] | None = None,
    prior_counts: Mapping[str, int] | None = None,
    amendment_run: AmendmentRun | None = None,
    matter_run: MatterRun | None = None,
    floor_collections: Collection[str] | None = None,
    granted: Collection[str] = (),
    case_name_run: CaseNameRun = CaseNameRun(),
) -> dict[str, object]:
    """Describe how the turn's search queries produced the pool and final set."""

    kb_ids = sorted(granted)
    counts = dict(final_set.counts)
    prior = {
        "read": 0, "counted": 0, "shared": 0, **(prior_counts or {}),
        "moved": counts.pop("prior_moved", 0), "unfactored": counts.pop("prior_unfactored", []),
    }
    seats = Counter(entry.object for entry in fusion.entries if entry.pinned)
    object_seats = cast(Mapping[int, int], final_set.counts.get("object_seats", {}))
    unresolved = _out_of_corpus_objects(objects, object_leg, stated_scope)
    object_entries: list[dict[str, object]] = []
    for obj in objects:
        exact = obj.exact
        results = object_leg.by_object.get(obj.index, ())
        hits = {name: len(found) for name, found in _hits_by_name(results).items()}
        owner = object_leg.owners.get(obj.index)
        object_entries.append({
            "index": obj.index,
            "type": exact.type,
            "start": exact.start,
            "end": exact.end,
            "pattern_id": exact.pattern_id,
            "fields": [result.search.field for result in results],
            "leg": owner,
            "searched": owner is not None,
            "hits": hits,
            "seats": seats[obj.index],
            "final_seats": object_seats.get(owner, 0) if owner is not None else 0,
            "out_of_corpus": obj.index in unresolved,
        })

    out_of_corpus_objects: list[dict[str, object]] = []
    for index, missing in unresolved.items():
        entry: dict[str, object] = {
            "index": index, "type": missing.object_type, "resolved": missing.resolved,
            "citing_hits": len(missing.citing_chunk_ids),
        }
        if (
            missing.object_type == "case_cite" and case_cite_outcomes is not None
            and (outcome := case_cite_outcomes.get(index)) is not None
        ):
            if outcome.snapshot is not None:
                entry["snapshot"] = outcome.snapshot
            if outcome.court is not None:
                entry["court"] = outcome.court
        out_of_corpus_objects.append(entry)
    if stated_scope is not None:
        out_of_corpus_objects.extend({"type": "court", "resolved": court} for court in stated_scope.out_of_corpus)

    scored = [entry for entry in fusion.entries if entry.stage2_score is not None]
    mode = config["hierarchy.mode"]
    ordered_by = "rank" if config["rerank.stage2"] == "off" else "score" if mode == "off" else mode
    return {
        "plan_mode": "off" if plan_outcome is None else plan_outcome.mode,
        "plan": plan_provenance(plan_outcome),
        "route": route,
        "history": history_counts.to_wire(),
        "sub_queries": list(sub_queries),
        "objects": object_entries,
        "out_of_corpus_objects": out_of_corpus_objects,
        "filters": {
            "floor": {
                "collections": [collection] if floor_collections is None else sorted(floor_collections),
                "kb_ids": kb_ids,
            },
            "user_stated_scope": _stated_scope_provenance(stated_scope),
            "narrowing": None,
        },
        "matters": _matter_provenance(matter_run, kb_ids, fusion, final_set, config),
        "legs": {
            **{name: asdict(run) for name, run in legs.items()},
            "objects": {
                "store": "opensearch", "limit": object_leg.limit,
                "returned": object_leg.returned, "searches": object_leg.searches,
                "cap": object_leg.cap, "past_cap": object_leg.past_cap_legs,
            },
        },
        "tools": [],
        "later_copies": later_copies if later_copies is not None else {"read": 0, "substituted": 0, "substitutions": []},
        "citation_prior": prior,
        "carry": carry,
        "attachments": attachments,
        "cited_cases": cited_cases,
        "amendment_search": _amendment_provenance(amendment_run, final_set),
        "case_names": _case_name_provenance(case_name_run, object_leg),
        "fusion": dict(fusion.counts),
        "rerank": {
            "stage1": config["rerank.stage1"],
            "stage2": config["rerank.stage2"],
            "depth": config["stage2_depth"],
            "scored": len(scored),
            "pinned_scored": sum(entry.pinned for entry in scored),
            "reserved_scored": sum(entry.reserved is not None and not entry.pinned for entry in scored),
        },
        "final_set": {
            "k": config["final_k"],
            "mode": mode,
            "ordered_by": ordered_by,
            "reserved_controlling": config["final_reserved_controlling"],
            "reserved_matter": config["final_reserved_matter"],
            "reserved_exact_object": config["final_reserved_exact_object"],
            "per_document_cap": config["per_document_cap"],
            "budget_tokens": config["context_budget_tokens"],
            **counts,
        },
        "support": _support_provenance(
            final_set, config, every_instance=every_instance, exemption=exemption, out_of_corpus_scope=out_of_corpus_scope,
        ),
    }


def reply_body(
    generation: _Generation, fusion: FusionResult, final_set: FinalSet, *, config: RetrievalConfig,
    legs: Mapping[str, LegRun], objects: Sequence[TurnObject], object_leg: ObjectLegResult,
    stated_scope: StatedScope | None, retrieval_config_hash: str, timings: TurnTimings,
    plan_outcome: PlanOutcome | None, route: PlanIntent | None, sub_queries: Sequence[Mapping[str, str | int]],
    exemption: SupportExemption | None, out_of_corpus_scope: bool, history_counts: HistoryCounts, every_instance: bool,
    carry: dict[str, object],
    attachments: dict[str, int],
    cited_cases: dict[str, object],
    case_cite_outcomes: Mapping[int, CaseCiteOutcome] | None = None,
    later_copies: dict[str, object] | None = None,
    prior_counts: Mapping[str, int] | None = None,
    amendment_run: AmendmentRun | None = None,
    matter_run: MatterRun | None = None,
    floor_collections: Collection[str] | None = None,
    granted: Collection[str] = (),
    case_name_run: CaseNameRun = CaseNameRun(),
) -> dict[str, object]:
    """Build the JSON-ready reply for a turn that reached retrieval."""

    return {
        "stage": "retrieve",
        "generation": {
            "gen_id": generation.gen_id,
            "collection": generation.collection,
            "lockfiles": list(generation.lockfiles),
            "embedding_space": generation.embedding_space,
        },
        "pool": [entry.to_wire() for entry in (*fusion.entries, *final_set.appended_entries)],
        "final_set": [hit.to_wire() for hit in final_set.hits],
        "support_level": final_set.support_level,
        "provenance": retrieval_provenance(
            config=config, collection=generation.collection, legs=legs, fusion=fusion,
            objects=objects, object_leg=object_leg, stated_scope=stated_scope, final_set=final_set,
            plan_outcome=plan_outcome, route=route, sub_queries=sub_queries, exemption=exemption,
            out_of_corpus_scope=out_of_corpus_scope, history_counts=history_counts, every_instance=every_instance,
            case_cite_outcomes=case_cite_outcomes,
            later_copies=later_copies, prior_counts=prior_counts, carry=carry, attachments=attachments,
            cited_cases=cited_cases,
            amendment_run=amendment_run,
            matter_run=matter_run, floor_collections=floor_collections, granted=granted,
            case_name_run=case_name_run,
        ),
        "retrieval_config_hash": retrieval_config_hash,
        "timings_ms": timings.to_milliseconds(),
    }


def frozen_reply_body(
    final_set: FinalSet, *, lockfiles: Sequence[str], config: RetrievalConfig, stated_scope: StatedScope | None,
    timings_ms: Mapping[str, float | None], history_counts: HistoryCounts, every_instance: bool,
) -> dict[str, object]:
    """Build the frozen turn's retrieve detail and the provenance kept in its row."""

    return {
        "final_set": [hit.to_wire() for hit in final_set.hits],
        "support_level": final_set.support_level,
        "timings_ms": dict(timings_ms),
        "provenance": {
            "evidence": "frozen",
            "corpus_lockfiles": list(lockfiles),
            "plan_mode": "off",
            "history": history_counts.to_wire(),
            "filters": {"user_stated_scope": _stated_scope_provenance(stated_scope)},
            "support": _support_provenance(
                final_set, config, every_instance=every_instance, exemption=None, out_of_corpus_scope=False,
            ),
        },
    }
