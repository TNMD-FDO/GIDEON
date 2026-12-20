"""Select and order a research turn's evidence and determine its support exemption.

Surviving protected pins with pin seats lead in message order.
"""

from __future__ import annotations

import builtins
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Final, Literal, Protocol, cast, get_args

from gideon.turn.tier import AUTHORITY_TIERS, CONTROLLING_TIERS

if TYPE_CHECKING:
    from gideon.turn.config import RetrievalConfig
    from gideon.turn.fusion import PoolEntry
    from gideon.turn.plan import PlanIntent

SupportLevel = Literal["none", "thin", "ok"]
SUPPORT_LEVELS: Final[tuple[SupportLevel, ...]] = get_args(SupportLevel)
SupportExemption = Literal["existence"]
SUPPORT_EXEMPTIONS: Final[tuple[SupportExemption, ...]] = get_args(SupportExemption)


class _PassageMetadata(Protocol):
    @property
    def doc_id(self) -> str: ...

    @property
    def token_count(self) -> int: ...


@dataclass(frozen=True, slots=True)
class FinalHit:
    """A numbered chunk in the final set, with its pool and passage metadata."""

    number: int
    chunk_id: str
    pool_rank: int
    rank: int
    stage2_score: float | None
    authority_tier: str
    seat: Literal["pin", "controlling", "score", "frozen", "carried"]
    object: int | None
    doc_id: str
    tokens: int

    def to_wire(self) -> dict[str, builtins.object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FinalSet:
    """Ordered final hits, selection counts, support level, and ids dropped by the floor."""

    hits: tuple[FinalHit, ...]
    counts: dict[str, object]
    support_level: SupportLevel
    floor_dropped: tuple[str, ...]
    carried_count: int = 0
    appended_entries: tuple[PoolEntry, ...] = field(default=(), repr=False)


def support_level(size: int, thin_below: int) -> SupportLevel:
    """Classify support by the number of passages in the final set."""

    if size == 0:
        return "none"
    return "thin" if size < thin_below else "ok"


def support_exemption(route: PlanIntent | None, final_set: FinalSet) -> SupportExemption | None:
    """Name the exemption for an empty existence result with no budget evictions.

    The pinned exact-object exemption from the floor belongs to choose.
    """

    if route == "existence" and final_set.support_level == "none" and final_set.counts["budget_dropped"] == 0:
        return "existence"
    return None


def emptied_by_scope(final_set: FinalSet) -> FinalSet:
    """Remove all evidence while retaining the selection's floor and candidate facts."""

    object_seats = cast(Mapping[int, int], final_set.counts["object_seats"])
    counts = {
        **final_set.counts,
        "size": 0,
        "pinned": 0,
        "object_seats": dict.fromkeys(object_seats, 0),
        "controlling_seated": 0,
        "by_tier": {},
        "tokens": 0,
        "budget_dropped": 0,
        "objects_unseated": [],
        "scope_dropped": len(final_set.hits),
    }
    return FinalSet((), counts, "none", final_set.floor_dropped)


def _raw_score(entry: PoolEntry) -> float:
    score = entry.stage2_score
    assert score is not None
    return score


def _deal_pins(
    candidates: Sequence[PoolEntry], held_chunk_ids: Mapping[int, Set[str]], found_chunk_ids: Mapping[int, Set[str]],
    seats: int, *, stage_scored: bool,
) -> tuple[set[str], dict[int, str]]:
    """Deal unique pin seats in object order and return each object's protected pin."""

    seated: set[str] = set()
    protected: dict[int, str] = {}
    if not seats:
        return seated, protected

    pins = [entry for entry in candidates if entry.pinned]
    if stage_scored:
        # A stable sort keeps pool rank and chunk id as the tie-breakers.
        pins.sort(key=_raw_score, reverse=True)

    turns: deque[Iterator[str]] = deque()
    for index in sorted(found_chunk_ids):
        found = [pin.chunk_id for pin in pins if pin.chunk_id in found_chunk_ids[index]]
        if not found:
            continue
        held = held_chunk_ids.get(index, frozenset())
        best = next((chunk_id for chunk_id in found if chunk_id in held), found[0])
        protected[index] = best
        found.remove(best)
        turns.append(iter([best, *found]))

    while turns and len(seated) < seats:
        pins_for_object = turns.popleft()
        chunk_id = next((chunk_id for chunk_id in pins_for_object if chunk_id not in seated), None)
        if chunk_id is not None:
            seated.add(chunk_id)
            turns.append(pins_for_object)
    return seated, protected


def choose(
    entries: Sequence[PoolEntry], passages: Mapping[str, _PassageMetadata], config: RetrievalConfig,
    held_chunk_ids: Mapping[int, Set[str]], found_chunk_ids: Mapping[int, Set[str]], *,
    stage_scored: bool, route: PlanIntent | None = None,
) -> FinalSet:
    """Select from read passages, with held and found chunk ids grouped by object.

    After budget eviction in the mode's order, surviving protected pins that hold
    a pin seat lead once each in message order. The other hits keep their relative order.
    """

    candidates = sorted(
        (entry for entry in entries if entry.chunk_id in passages), key=lambda entry: (entry.pool_rank, entry.chunk_id),
    )
    candidate_count = len(candidates)
    floor = config["abstention.floor"]
    under_floor: list[PoolEntry] = []
    if stage_scored:
        eligible: list[PoolEntry] = []
        for entry in candidates:
            if not entry.pinned and _raw_score(entry) < floor:
                under_floor.append(entry)
            else:
                eligible.append(entry)
        candidates = eligible
        under_floor.sort(key=lambda entry: (-_raw_score(entry), entry.chunk_id))

    pin_seats, protected = _deal_pins(
        candidates, held_chunk_ids, found_chunk_ids, config["final_reserved_exact_object"], stage_scored=stage_scored,
    )
    protected_order: dict[str, int] = {}
    for chunk_id in protected.values():
        if chunk_id in pin_seats:
            protected_order.setdefault(chunk_id, len(protected_order))

    cap = config["per_document_cap"]
    exempt_documents: set[str] = set()
    if route == "lookup":
        cap = 0
        document_cap_exemption = "turn"
    elif route is None:
        document_cap_exemption = "cite"
        for held_ids in held_chunk_ids.values():
            held_documents = Counter(passages[entry.chunk_id].doc_id for entry in candidates if entry.chunk_id in held_ids)
            if held_documents:
                # Counter keeps the order of first encounter for equal counts.
                (document, _), = held_documents.most_common(1)
                exempt_documents.add(document)
    else:
        document_cap_exemption = "none"

    score_candidates = [entry for entry in candidates if entry.chunk_id not in pin_seats]
    if stage_scored:
        score_candidates.sort(key=_raw_score, reverse=True)
    else:
        score_candidates.sort(key=lambda entry: entry.pinned)

    document_counts: Counter[str] = Counter()
    capped: set[str] = set()

    def cap_admits(chunk_id: str, *, freeing: str | None = None) -> bool:
        document = passages[chunk_id].doc_id
        occupied = document_counts[document] - int(document == freeing)
        if cap and document not in exempt_documents and occupied >= cap:
            capped.add(chunk_id)
            return False
        return True

    chosen: set[str] = set()
    for entry in score_candidates:
        if len(chosen) == config["final_k"]:
            break
        if cap_admits(entry.chunk_id):
            chosen.add(entry.chunk_id)
            document_counts[passages[entry.chunk_id].doc_id] += 1

    mode = config["hierarchy.mode"]
    seated: set[str] = set()
    if mode != "off":
        controlling = [entry for entry in score_candidates if entry.authority_tier in CONTROLLING_TIERS]
        needed = config["final_reserved_controlling"] - sum(entry.chunk_id in chosen for entry in controlling)
        if needed > 0:
            replaceable = [
                entry for entry in reversed(score_candidates)
                if entry.chunk_id in chosen and entry.authority_tier not in CONTROLLING_TIERS
            ]
            for victim in replaceable[:needed]:
                freed_document = passages[victim.chunk_id].doc_id
                replacement = next((
                    entry for entry in controlling
                    if entry.chunk_id not in chosen and cap_admits(entry.chunk_id, freeing=freed_document)
                ), None)
                if replacement is None:
                    break
                chosen.remove(victim.chunk_id)
                document_counts[freed_document] -= 1
                chosen.add(replacement.chunk_id)
                document_counts[passages[replacement.chunk_id].doc_id] += 1
                seated.add(replacement.chunk_id)

    weights = config["hierarchy.weights"]
    tier_ranks = {
        tier: rank for rank, tier in enumerate(sorted(AUTHORITY_TIERS, key=weights.__getitem__, reverse=True))
    } if stage_scored and mode == "lexicographic" else {}

    def final_priority(entry: PoolEntry) -> tuple[int, float, int, str]:
        if not stage_scored and entry.pinned and entry.chunk_id not in pin_seats:
            return 1, 0.0, entry.pool_rank, entry.chunk_id
        score = _raw_score(entry) if stage_scored else 0.0
        if stage_scored and mode == "weighted":
            score *= weights[entry.authority_tier]
        # The ranked pool's rank breaks a tie, so a zero weight keeps the stage's own order.
        return tier_ranks.get(entry.authority_tier, 0), -score, entry.rank, entry.chunk_id

    selected = pin_seats | chosen
    ordered = sorted((entry for entry in candidates if entry.chunk_id in selected), key=final_priority)
    budget = config["context_budget_tokens"]
    tokens = sum(passages[entry.chunk_id].token_count for entry in ordered)
    dropped: set[str] = set()
    if tokens > budget:
        # The stable partition keeps each group's bottom-to-top order.
        bottom_up = list(reversed(ordered))
        bottom_up.sort(key=lambda entry: entry.chunk_id in protected_order)
        for entry in bottom_up:
            dropped.add(entry.chunk_id)
            tokens -= passages[entry.chunk_id].token_count
            if tokens <= budget:
                break

    surviving_ids = selected - dropped
    surviving_pins = pin_seats - dropped
    survivors = [entry for entry in ordered if entry.chunk_id in surviving_ids]
    survivors.sort(key=lambda entry: protected_order.get(entry.chunk_id, len(protected_order)))
    hits: list[FinalHit] = []
    for number, entry in enumerate(survivors, start=1):
        passage = passages[entry.chunk_id]
        hits.append(FinalHit(
            number=number, chunk_id=entry.chunk_id, pool_rank=entry.pool_rank, rank=entry.rank,
            stage2_score=entry.stage2_score if stage_scored else None, authority_tier=entry.authority_tier,
            seat="pin" if entry.chunk_id in pin_seats else "controlling" if entry.chunk_id in seated else "score",
            object=entry.object,
            doc_id=passage.doc_id, tokens=passage.token_count,
        ))
    size = len(hits)
    return FinalSet(tuple(hits), {
        "candidates": candidate_count,
        "size": size,
        "pinned": len(surviving_pins),
        "pins_past_share": sum(entry.pinned for entry in candidates) - len(pin_seats),
        "object_seats": {index: len(surviving_pins & found_chunk_ids[index]) for index in protected},
        "controlling_seated": sum(hit.seat == "controlling" for hit in hits),
        "by_tier": dict(Counter(hit.authority_tier for hit in hits)),
        "tokens": tokens,
        "document_capped": len(capped - chosen),  # A replacement can recover an earlier cap refusal.
        "document_cap_exemption": document_cap_exemption,
        "exempt_documents": len(exempt_documents),
        "budget_dropped": len(dropped),
        "scope_dropped": 0,
        "objects_unseated": [
            index for index in protected
            if not pin_seats.isdisjoint(found_chunk_ids[index]) and surviving_ids.isdisjoint(found_chunk_ids[index])
        ],
        "floor": floor,
        "floor_dropped": len(under_floor),
        "best_under_floor": _raw_score(under_floor[0]) if under_floor else None,
    }, support_level(size, config["abstention.thin_below"]), tuple(entry.chunk_id for entry in under_floor))
