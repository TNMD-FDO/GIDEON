"""The ``omission@1`` definition over a turn's held gold, pool, and final set.

This docstring is the definition's one home. A rule that changes takes the
next ``@N``.

Coordinate gold is met under ``rankmetrics.meets``. Document-level gold is
met by any chunk with its source id. Each held gold entry is counted once.
When a turn states a court scope, gold from a known court outside that scope
is tallied separately and leaves both denominators. Gold with an unknown
court stays counted and is tallied as court unknown on scoped turns, since
nothing shows the filter removed it. An unscoped turn never reads the court
mapping, so its counts are the same whatever cases run beside it.

The pool and final-set shares are the number of counted gold entries missing
from each set divided by counted gold. Both shares are undefined with zero
counted gold. The final set is a subset of the pool. Gold met in the pool and
missing from the final set is split by its least fused rank. It is within
depth when that rank is at or below the turn's effective stage-2 depth and
beyond depth when it is greater.

Alongside the depth split, an entry missing from the final set counts under
the floor when any pool chunk meeting it was dropped by the floor. The caller
supplies the floor drops, which are scored, unpinned chunks below the effective
floor. Chunks lost solely to the cap or budget and unscored chunks do not
contribute to that tally.

Rows retain counts and shares for measured turns. A turn abstained when its
reply's support level is ``none``; the caller reads that level. Pooled shares
divide summed counts across answered turns, never averaging per-case shares.
Abstained turns have an empty final set and their own report line, kept out
of every pooled line. The measure is reported, never gates a run, and is never
added to or averaged with an abstention count.

The caller reads each reply's route. The report repeats the pooled line for
each route in the caller's vocabulary and for turns with no route. One line
lists answered and abstained turns for each group, including zero counts for
empty groups. These groups add no share or rule.
"""

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from typing import Final

from gideon.evaluation import rankmetrics

DEFINITION_ID: Final[str] = "omission@1"
NO_ROUTE: Final[str] = "no-route"

type GoldEntry = rankmetrics.Coordinates | str


@dataclass(frozen=True, slots=True)
class Counts:
    """Integer tallies of held gold for one turn or a group of turns."""

    counted_gold: int = 0
    out_of_scope: int = 0
    court_unknown: int = 0
    absent_from_pool: int = 0
    absent_from_final_set: int = 0
    outside_final_set_within_depth: int = 0
    outside_final_set_beyond_depth: int = 0
    outside_final_set_under_floor: int = 0


@dataclass(frozen=True, slots=True)
class CaseCounts:
    """A measured turn's counts and the facts used to group its report."""

    case_id: str
    counts: Counts
    depth: int
    scoped: bool
    abstained: bool
    route: str | None


def matches_gold(chunk: rankmetrics.Coordinates, gold: GoldEntry) -> bool:
    """Return whether a chunk meets a coordinate or document-level gold entry."""

    if isinstance(gold, str):
        return chunk[0] == gold
    return rankmetrics.meets(chunk, gold)


def count(
    held_gold: Iterable[GoldEntry],
    pool: Iterable[tuple[rankmetrics.Coordinates, bool]],
    final_set: Iterable[rankmetrics.Coordinates],
    *,
    depth: int,
    scope_courts: tuple[str, ...] | None,
    courts_by_source: Mapping[str, str],
) -> Counts:
    """Count held gold over a fused-order pool with floor-drop flags and its final set."""

    ranked = tuple(pool)
    selected = tuple(final_set)
    counted_gold = out_of_scope = court_unknown = 0
    absent_from_pool = absent_from_final_set = 0
    within_depth = beyond_depth = under_floor = 0
    for gold in held_gold:
        if scope_courts is not None:
            source_id = gold if isinstance(gold, str) else gold[0]
            court = courts_by_source.get(source_id)
            if court is None:
                court_unknown += 1
            elif court not in scope_courts:
                out_of_scope += 1
                continue
        counted_gold += 1
        if any(matches_gold(chunk, gold) for chunk in selected):
            continue

        absent_from_final_set += 1
        least_rank = None
        for rank, (chunk, floor_dropped) in enumerate(ranked, start=1):
            if not matches_gold(chunk, gold):
                continue
            if least_rank is None:
                least_rank = rank
            if floor_dropped:
                under_floor += 1
                break
        if least_rank is None:
            absent_from_pool += 1
        elif least_rank <= depth:
            within_depth += 1
        else:
            beyond_depth += 1

    return Counts(
        counted_gold=counted_gold,
        out_of_scope=out_of_scope,
        court_unknown=court_unknown,
        absent_from_pool=absent_from_pool,
        absent_from_final_set=absent_from_final_set,
        outside_final_set_within_depth=within_depth,
        outside_final_set_beyond_depth=beyond_depth,
        outside_final_set_under_floor=under_floor,
    )


def shares(counts: Counts) -> tuple[float | None, float | None]:
    """Return the pool and final-set omission shares at full precision."""

    if not counts.counted_gold:
        return None, None
    return (
        counts.absent_from_pool / counts.counted_gold,
        counts.absent_from_final_set / counts.counted_gold,
    )


def sum_counts(cases: Iterable[Counts]) -> Counts:
    """Sum the integer counts across cases."""

    values = tuple(cases)
    return Counts(**{
        field.name: sum(getattr(case, field.name) for case in values)
        for field in fields(Counts)
    })


def row_mapping(
    counts: Counts, *, depth: int, scoped: bool, scope_out_of_corpus: bool, abstained: bool,
) -> dict[str, str | int | float | bool | None]:
    """Render the content-free omission mapping for a measured case."""

    pool_share, final_set_share = shares(counts)
    # exempt: display precision.
    return {
        "definition": DEFINITION_ID,
        "depth": depth,
        **asdict(counts),
        "pool_share": None if pool_share is None else round(pool_share, 6),
        "final_set_share": None if final_set_share is None else round(final_set_share, 6),
        "scoped": scoped,
        "scope_out_of_corpus": scope_out_of_corpus,
        "abstained": abstained,
    }


def pooled_line(label: str, counts: Iterable[Counts]) -> str:
    """Render one group of answered turns from its summed counts."""

    pooled = sum_counts(counts)
    pool_share, final_set_share = shares(pooled)
    pool_text = "none" if pool_share is None else f"{pool_share:.6f}"
    final_set_text = "none" if final_set_share is None else f"{final_set_share:.6f}"
    return (
        f"omission {label}: counted gold {pooled.counted_gold}, out of scope {pooled.out_of_scope}, "
        f"court unknown {pooled.court_unknown}, absent from pool {pooled.absent_from_pool}, "
        f"absent from final set {pooled.absent_from_final_set}, "
        f"within depth {pooled.outside_final_set_within_depth}, "
        f"beyond depth {pooled.outside_final_set_beyond_depth}, "
        f"under the floor {pooled.outside_final_set_under_floor}, "
        f"pool share {pool_text}, final set share {final_set_text}"
    )


def out_of_corpus_line(case_ids: Iterable[str]) -> str:
    """List measured cases whose scopes name an out-of-corpus court."""

    return f"omission out-of-corpus scope: {' '.join(case_ids) or 'none'}"


def report_lines(
    cases: Iterable[CaseCounts], *, vocabulary: tuple[str, ...], extra_pooled_lines: Iterable[str] = (),
) -> tuple[str, ...]:
    """Render pooled groups, abstentions, and turn counts by route."""

    measured = tuple(cases)
    for case in measured:
        if case.route is not None and case.route not in vocabulary:
            raise ValueError("omission route outside vocabulary")
    answered = tuple(case for case in measured if not case.abstained)
    abstained = tuple(case for case in measured if case.abstained)
    route_lines = []
    turns = []
    for route in (*vocabulary, None):
        label = NO_ROUTE if route is None else route
        group = [case.counts for case in answered if case.route == route]
        stopped_count = sum(case.route == route for case in abstained)
        route_lines.append(pooled_line(f"route {label}", group))
        turns.append(f"{label} answered {len(group)} abstained {stopped_count}")
    depths = sorted({case.depth for case in measured})
    depth_text = ", ".join(str(depth) for depth in depths) or "none"
    stopped = sum_counts(case.counts for case in abstained)
    abstained_ids = " ".join(case.case_id for case in abstained) or "none"
    return (
        f"{DEFINITION_ID} depth {depth_text}",
        pooled_line("all", (case.counts for case in answered)),
        pooled_line("unscoped", (case.counts for case in answered if not case.scoped)),
        pooled_line("scoped", (case.counts for case in answered if case.scoped)),
        *extra_pooled_lines,
        *route_lines,
        f"omission abstained {len(abstained)}: counted gold {stopped.counted_gold}, "
        f"absent from pool {stopped.absent_from_pool}, "
        f"within depth {stopped.outside_final_set_within_depth}, "
        f"beyond depth {stopped.outside_final_set_beyond_depth}, "
        f"under the floor {stopped.outside_final_set_under_floor}, "
        f"ids {abstained_ids}",
        f"omission route turns: {', '.join(turns)}",
    )
