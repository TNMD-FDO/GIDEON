"""Select and order a research turn's evidence and determine its support exemption.

Surviving protected pins with pin seats lead in message order.
"""

from __future__ import annotations

import builtins
from collections import Counter, deque
from collections.abc import Collection, Iterator, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, field, replace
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
    seat: Literal["pin", "controlling", "matter", "score", "frozen", "amendment", "cited_case", "carried"]
    object: int | None
    doc_id: str
    tokens: int

    def to_wire(self) -> dict[str, builtins.object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FinalSet:
    """Ordered final hits, selection counts, support level, ids dropped by the floor, and the pool's appended tail."""

    hits: tuple[FinalHit, ...]
    counts: dict[str, object]
    support_level: SupportLevel
    floor_dropped: tuple[str, ...]
    carried_count: int = 0
    appended_entries: tuple[PoolEntry, ...] = field(default=(), repr=False)
    cited_case_count: int = 0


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
        "matter_seated": 0,
        "by_tier": {},
        "tokens": 0,
        "budget_dropped": 0,
        "objects_unseated": [],
        "scope_dropped": len(final_set.hits),
    }
    if "prior_unfactored" in counts:
        counts["prior_unfactored"] = []
    for key in ("amendment_seated", "own_hits", "prior_moved"):
        if key in counts:
            counts[key] = 0
    return FinalSet((), counts, "none", final_set.floor_dropped)


def _raw_score(entry: PoolEntry) -> float:
    score = entry.stage2_score
    assert score is not None
    return score


def _seat_amendments(
    entries: Sequence[PoolEntry], passages: Mapping[str, _PassageMetadata], selected: Sequence[PoolEntry],
    seats: int, floor: float, *, stage_scored: bool,
) -> tuple[list[PoolEntry], dict[str, object]]:
    """Seat the amendment search's best candidates that repeat no selected chunk or dupe cluster."""

    candidates = [entry for entry in entries if entry.chunk_id in passages]
    if stage_scored:
        candidates.sort(key=lambda entry: (-_raw_score(entry), entry.pool_rank, entry.chunk_id))
    else:
        candidates.sort(key=lambda entry: (entry.pool_rank, entry.chunk_id))
    taken_ids = {entry.chunk_id for entry in selected}
    taken_clusters = {entry.dupe_cluster for entry in selected}
    seated: list[PoolEntry] = []
    under_floor = repeats = 0
    # A set with no evidence of its own takes no amendment seat.
    for entry in candidates if selected else ():
        if len(seated) == seats:
            break
        if stage_scored and _raw_score(entry) < floor:
            under_floor += 1
        elif entry.chunk_id in taken_ids or entry.dupe_cluster in taken_clusters:
            repeats += 1
        else:
            seated.append(entry)
            taken_ids.add(entry.chunk_id)
            taken_clusters.add(entry.dupe_cluster)
    return seated, {
        "amendment_candidates": len(candidates), "amendment_under_floor": under_floor, "amendment_repeats": repeats,
    }


def _deal_pins(
    candidates: Sequence[PoolEntry], held_chunk_ids: Mapping[int, Set[str]], found_chunk_ids: Mapping[int, Set[str]],
    seats: int, *, stage_scored: bool,
    case_groups: Mapping[int, Sequence[Collection[str]]] | None = None,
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

    groups = case_groups or {}
    turns: deque[Iterator[str]] = deque()
    for index in sorted(found_chunk_ids):
        found = [pin.chunk_id for pin in pins if pin.chunk_id in found_chunk_ids[index]]
        if not found:
            continue
        held = held_chunk_ids.get(index, frozenset())
        best = next((chunk_id for chunk_id in found if chunk_id in held), found[0])
        protected[index] = best
        found.remove(best)
        first_pins = [best]
        for group in groups.get(index, ()):
            if best in group:
                continue
            first = next((chunk_id for chunk_id in found if chunk_id in group), None)
            if first is not None and first not in first_pins:
                first_pins.append(first)
        turns.append(iter([*first_pins, *(chunk_id for chunk_id in found if chunk_id not in first_pins)]))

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
    amendment_entries: Sequence[PoolEntry] | None = None,
    amendment_passages: Mapping[str, _PassageMetadata] | None = None, amendment_seats: int = 0,
    case_groups: Mapping[int, Sequence[Collection[str]]] | None = None,
    prior_factors: Mapping[str, float] | None = None,
) -> FinalSet:
    """Select from read passages, with held and found chunk ids grouped by object.

    After budget eviction in the mode's order, surviving protected pins that hold
    a pin seat lead once each in message order. Citation factors order the remaining
    own hits only after both budget fits.

    The amendment search's ranked entries, read against their own passages, take up to
    ``amendment_seats`` seats after that selection. They follow the protected pins, leave
    the budget after the other hits and before the protected pins, and leave with the last
    of the set's own hits. A seat the first pool lacks is appended past the pool's tail.
    """

    assert prior_factors is None or stage_scored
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
        case_groups=case_groups,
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
    controlling_reserve = config["final_reserved_controlling"] if mode != "off" else 0
    matter_reserve = min(config["final_reserved_matter"], max(0, config["final_k"] - controlling_reserve))

    reserved: dict[str, Literal["controlling", "matter"]] = {}

    def reserve(
        seat: Literal["controlling", "matter"], eligible: Sequence[PoolEntry], seats: int, protected_ids: set[str],
    ) -> None:
        own_ids = {entry.chunk_id for entry in eligible}
        needed = seats - len(chosen & own_ids)
        if needed <= 0 or own_ids <= chosen:
            return
        victims = chosen - own_ids - protected_ids
        for victim in reversed(score_candidates):
            if victim.chunk_id not in victims:
                continue
            freed_document = passages[victim.chunk_id].doc_id
            replacement = next((
                entry for entry in eligible
                if entry.chunk_id not in chosen and cap_admits(entry.chunk_id, freeing=freed_document)
            ), None)
            if replacement is None:
                break
            chosen.remove(victim.chunk_id)
            document_counts[freed_document] -= 1
            chosen.add(replacement.chunk_id)
            document_counts[passages[replacement.chunk_id].doc_id] += 1
            reserved[replacement.chunk_id] = seat
            needed -= 1
            if needed == 0:
                break

    controlling = [entry for entry in score_candidates if entry.authority_tier in CONTROLLING_TIERS]
    matters = [entry for entry in score_candidates if entry.authority_tier == "matter"]

    def protected_seats(entries: Sequence[PoolEntry], seats: int) -> set[str]:
        # Only the best already chosen hits up to the reserve are safe from replacement.
        selected_ids = [entry.chunk_id for entry in entries if entry.chunk_id in chosen]
        return set(selected_ids[:seats])

    reserve("matter", matters, matter_reserve, protected_seats(controlling, controlling_reserve))
    reserve("controlling", controlling, controlling_reserve, protected_seats(matters, matter_reserve))

    weights = config["hierarchy.weights"]
    tier_ranks = {
        tier: rank for rank, tier in enumerate(sorted(AUTHORITY_TIERS, key=weights.__getitem__, reverse=True))
    } if stage_scored and mode == "lexicographic" else {}

    def final_priority(entry: PoolEntry, factor: float = 1.0) -> tuple[int, float, int, str]:
        if not stage_scored and entry.pinned and entry.chunk_id not in pin_seats:
            return 1, 0.0, entry.pool_rank, entry.chunk_id
        score = _raw_score(entry) if stage_scored else 0.0
        if stage_scored and mode == "weighted":
            score *= weights[entry.authority_tier]
        # The ranked pool's rank breaks a tie, so a zero weight keeps the stage's own order.
        return tier_ranks.get(entry.authority_tier, 0), -score * factor, entry.rank, entry.chunk_id

    selected = pin_seats | chosen
    ordered = sorted((entry for entry in candidates if entry.chunk_id in selected), key=final_priority)
    budget = config["context_budget_tokens"]
    token_counts = {entry.chunk_id: passages[entry.chunk_id].token_count for entry in ordered}
    tokens = sum(token_counts.values())

    def evict(bottom_up: Sequence[PoolEntry]) -> set[str]:
        nonlocal tokens
        evicted: set[str] = set()
        for entry in bottom_up:
            if tokens <= budget:
                break
            evicted.add(entry.chunk_id)
            tokens -= token_counts[entry.chunk_id]
        return evicted

    def own_bottom_up(own: Sequence[PoolEntry]) -> list[PoolEntry]:
        # The stable partition keeps each group's bottom-to-top order, the protected pins last.
        bottom_up = list(reversed(own))
        bottom_up.sort(key=lambda entry: entry.chunk_id in protected_order)
        return bottom_up

    # The set is fitted to the budget before any amendment seat is read, so a passage
    # the budget dropped from it can return as an amendment seat.
    dropped = evict(own_bottom_up(ordered))
    first_set = [entry for entry in ordered if entry.chunk_id not in dropped]
    amendments: list[PoolEntry] = []
    amendment_counts: dict[str, object] = {}
    amendment_passages = amendment_passages or {}
    amendment_dropped: set[str] = set()
    if amendment_entries is not None:
        amendments, amendment_counts = _seat_amendments(
            amendment_entries, amendment_passages, first_set, amendment_seats, floor, stage_scored=stage_scored,
        )
        for entry in amendments:
            token_counts[entry.chunk_id] = amendment_passages[entry.chunk_id].token_count
            tokens += token_counts[entry.chunk_id]
        bottom_up = own_bottom_up(first_set)
        unprotected = sum(entry.chunk_id not in protected_order for entry in bottom_up)
        refit = evict([*bottom_up[:unprotected], *reversed(amendments), *bottom_up[unprotected:]])
        # An amendment seat repeats no chunk of the fitted set, so each id evicted here belongs to one group.
        amendment_dropped = refit & {entry.chunk_id for entry in amendments}
        dropped |= refit - amendment_dropped

    surviving_ids = selected - dropped
    surviving_pins = pin_seats - dropped
    survivors = [entry for entry in ordered if entry.chunk_id in surviving_ids]
    survivors.sort(key=lambda entry: protected_order.get(entry.chunk_id, len(protected_order)))
    seated_amendments = [entry for entry in amendments if entry.chunk_id not in amendment_dropped]
    if not survivors:
        for entry in seated_amendments:
            amendment_dropped.add(entry.chunk_id)
            tokens -= token_counts[entry.chunk_id]
        seated_amendments = []
    # A passage the first fit dropped and an amendment seat returned is in the set, so it is no budget drop.
    budget_dropped = len((dropped | amendment_dropped) - {entry.chunk_id for entry in seated_amendments})
    leading = sum(entry.chunk_id in protected_order for entry in survivors)

    prior_counts: dict[str, object] = {}
    if prior_factors is not None:
        unfactored = survivors[leading:]
        survivors[leading:] = sorted(
            unfactored, key=lambda entry: final_priority(entry, prior_factors.get(entry.chunk_id, 1.0)),
        )
        prefix = leading + len(seated_amendments)
        numbers = {entry.chunk_id: number for number, entry in enumerate(survivors[leading:], start=prefix + 1)}
        order = [*range(1, prefix + 1), *(numbers[entry.chunk_id] for entry in unfactored)]
        prior_counts = {
            "prior_unfactored": order,
            "prior_moved": sum(number != position for position, number in enumerate(order, start=1)),
        }

    pool = {entry.chunk_id: entry for entry in entries}
    tail = max((entry.pool_rank for entry in entries), default=0)
    appended: list[PoolEntry] = []
    for entry in seated_amendments:
        if entry.chunk_id not in pool:
            tail += 1
            appended.append(replace(
                entry, pool_rank=tail, rank=tail, leg_ranks=(), pinned=False, object=None, controlling_rank=None,
                appended=True,
            ))
    placed = {entry.chunk_id: entry for entry in appended}

    def hit(number: int, entry: PoolEntry, passage: _PassageMetadata, seat: Literal[
        "pin", "controlling", "matter", "score", "amendment",
    ], ranks: PoolEntry) -> FinalHit:
        return FinalHit(
            number=number, chunk_id=entry.chunk_id, pool_rank=ranks.pool_rank, rank=ranks.rank,
            stage2_score=entry.stage2_score if stage_scored else None, authority_tier=entry.authority_tier,
            seat=seat, object=entry.object, doc_id=passage.doc_id, tokens=passage.token_count,
        )

    hits: list[FinalHit] = []
    for entry in survivors[:leading]:
        hits.append(hit(len(hits) + 1, entry, passages[entry.chunk_id], "pin", entry))
    for entry in seated_amendments:
        ranks = pool.get(entry.chunk_id) or placed[entry.chunk_id]
        hits.append(hit(len(hits) + 1, entry, amendment_passages[entry.chunk_id], "amendment", ranks))
    for entry in survivors[leading:]:
        seat: Literal["pin", "controlling", "matter", "score"] = (
            "pin" if entry.chunk_id in pin_seats else reserved.get(entry.chunk_id, "score")
        )
        hits.append(hit(len(hits) + 1, entry, passages[entry.chunk_id], seat, entry))
    size = len(hits)
    own_hits = len(survivors)
    if amendment_entries is not None:
        amendment_counts |= {"amendment_seated": len(seated_amendments), "own_hits": own_hits}
    return FinalSet(tuple(hits), {
        "candidates": candidate_count,
        "size": size,
        "pinned": len(surviving_pins),
        "pins_past_share": sum(entry.pinned for entry in candidates) - len(pin_seats),
        "object_seats": {index: len(surviving_pins & found_chunk_ids[index]) for index in protected},
        "controlling_seated": sum(hit.seat == "controlling" for hit in hits),
        "matter_seated": sum(hit.seat == "matter" for hit in hits),
        "by_tier": dict(Counter(hit.authority_tier for hit in hits)),
        "tokens": tokens,
        "document_capped": len(capped - chosen),  # A replacement can recover an earlier cap refusal.
        "document_cap_exemption": document_cap_exemption,
        "exempt_documents": len(exempt_documents),
        "budget_dropped": budget_dropped,
        "scope_dropped": 0,
        "objects_unseated": [
            index for index in protected
            if not pin_seats.isdisjoint(found_chunk_ids[index]) and surviving_ids.isdisjoint(found_chunk_ids[index])
        ],
        "floor": floor,
        "floor_dropped": len(under_floor),
        "best_under_floor": _raw_score(under_floor[0]) if under_floor else None,
        **amendment_counts,
        **prior_counts,
    }, support_level(own_hits, config["abstention.thin_below"]), tuple(entry.chunk_id for entry in under_floor),
        appended_entries=tuple(appended))
