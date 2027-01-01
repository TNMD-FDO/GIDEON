"""Final-set selection, ordering, and support exemptions."""

import json
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace

from gideon.turn import finalset
from gideon.turn.amendment import AMENDMENT_SEATS
from gideon.turn.casenames import CASE_NAME_MAX_CASES
from gideon.turn.config import OverrideRefusal, RetrievalConfig, effective_config
from gideon.turn.finalset import choose, emptied_by_scope, support_exemption
from gideon.turn.fusion import PoolEntry
from gideon.turn.passages import Passage
from gideon.turn.plan import PLAN_INTENTS, PlanIntent


def entry(
    chunk_id: str, pool_rank: int, score: float | None, *, pinned: bool = False, tier: str = "persuasive",
) -> PoolEntry:
    return PoolEntry(
        chunk_id, pool_rank, 1.0 / pool_rank, (), chunk_id, False, tier, rank=pool_rank,
        pinned=pinned, object=0 if pinned else None, stage2_score=score,
    )


def documents(entries: Sequence[PoolEntry], doc_ids: Mapping[str, str] | None = None) -> dict[str, Passage]:
    text = "A fictitious candidate passage."
    doc_ids = doc_ids or {}
    return {
        hit.chunk_id: Passage(
            hit.chunk_id, hit.pool_rank, "majority", text, doc_id=doc_ids.get(hit.chunk_id, f"opinion-{hit.chunk_id}"),
            section_id=f"section-{hit.chunk_id}", token_count=len(text.split()),
        )
        for hit in entries
    }


def config_for(overrides: Mapping[str, object] | None = None, *, stage_scored: bool) -> RetrievalConfig:
    config = effective_config(overrides, reranker=stage_scored)
    assert not isinstance(config, OverrideRefusal)
    return config


def found_pins(entries: Sequence[PoolEntry]) -> dict[int, set[str]]:
    """Build object matches for fixtures where each pin belongs to just one object."""

    found: dict[int, set[str]] = {}
    for entry in entries:
        if entry.pinned and entry.object is not None:
            found.setdefault(entry.object, set()).add(entry.chunk_id)
    return found


class FinalSet(unittest.TestCase):
    def test_prior_orders_only_survivors_and_records_the_same_turn_without_factors(self) -> None:
        pool = (
            entry("pin", 1, 0.1, pinned=True), entry("high", 2, 0.75, tier="scotus"),
            entry("first", 3, 0.80), entry("lifted", 4, 0.79), entry("evicted", 5, 0.74),
            entry("unselected", 6, 0.73), entry("below", 7, 0.49),
        )
        passages = documents(pool)
        amendment = (entry("added", 1, 0.6),)
        factors = {"lifted": 1.08, "evicted": 1.08, "unselected": 1.08, "below": 1.08, "added": 1.08}
        weights = {**config_for(stage_scored=True)["hierarchy.weights"], "scotus": 1.0, "persuasive": 0.94}
        for mode, expected in (
            ("weighted", ["lifted", "first", "high"]),
            ("lexicographic", ["high", "lifted", "first"]),
            ("off", ["lifted", "first", "high"]),
        ):
            with self.subTest(mode=mode):
                config = config_for({
                    "hierarchy.mode": mode, "hierarchy.weights": weights, "citation_prior": "on",
                    "final_k": 4, "final_reserved_controlling": 0, "abstention.floor": 0.5,
                    "context_budget_tokens": 5 * passages["pin"].token_count,
                }, stage_scored=True)

                def select(settings: RetrievalConfig, mapping: Mapping[str, float] | None = None) -> finalset.FinalSet:
                    return choose(
                        pool, passages, settings, {}, found_pins(pool), stage_scored=True,
                        amendment_entries=amendment, amendment_passages=documents(amendment), amendment_seats=1,
                        prior_factors=mapping,
                    )

                off = select({**config, "citation_prior": "off"})
                self.assertEqual(select(config), off)
                self.assertFalse({"prior_unfactored", "prior_moved"} & off.counts.keys())
                self.assertEqual(off.floor_dropped, ("below",))
                self.assertEqual(off.counts["budget_dropped"], 1)
                result = select(config, factors)
                self.assertEqual([hit.chunk_id for hit in result.hits], ["pin", "added", *expected])
                numbers = {hit.chunk_id: hit.number for hit in result.hits}
                order = [numbers[hit.chunk_id] for hit in off.hits]
                self.assertEqual(result.counts, {
                    **off.counts, "prior_unfactored": order,
                    "prior_moved": sum(hit.number != number for hit, number in zip(off.hits, order, strict=True)),
                })
                self.assertEqual(tuple(replace(result.hits[n - 1], number=i) for i, n in enumerate(order, 1)), off.hits)
                self.assertEqual((result.support_level, result.floor_dropped), (off.support_level, off.floor_dropped))
                empty = emptied_by_scope(result)
                self.assertEqual((empty.counts["prior_unfactored"], empty.counts["prior_moved"]), ([], 0))
                self.assertNotIn("prior_unfactored", emptied_by_scope(off).counts)

    def test_prior_keeps_every_number_above_release_depth_and_requires_scores(self) -> None:
        pool = [entry(f"fixture-{rank}", rank, 0.8) for rank in range(1, 71)]
        config = config_for({"final_k": len(pool), "citation_prior": "on"}, stage_scored=True)
        result = choose(pool, documents(pool), config, {}, {}, stage_scored=True, prior_factors={pool[-1].chunk_id: 1.05})
        self.assertEqual(result.counts["prior_unfactored"], [*range(2, len(pool) + 1), 1])
        self.assertEqual(result.counts["prior_moved"], len(pool))
        with self.assertRaises(AssertionError):
            choose((), {}, config_for(stage_scored=False), {}, {}, stage_scored=False, prior_factors={})

    def test_own_set_defaults_and_carried_fields(self) -> None:
        config = config_for(stage_scored=False)
        pool = (entry("fixture-own", 1, None),)
        own = choose(pool, documents(pool), config, {}, {}, stage_scored=False)
        self.assertEqual((own.carried_count, own.appended_entries), (0, ()))
        appended = replace(pool[0], chunk_id="fixture-carried", pool_rank=2, rank=2, carried=True)
        hit = replace(own.hits[0], number=2, chunk_id=appended.chunk_id, pool_rank=2, rank=2, seat="carried")
        extended = replace(own, hits=(*own.hits, hit), carried_count=1, appended_entries=(appended,))
        self.assertEqual(extended.hits[-1].to_wire()["seat"], "carried")
        self.assertEqual((extended.carried_count, extended.appended_entries), (1, (appended,)))
        self.assertEqual((extended.counts, extended.support_level, extended.floor_dropped), (own.counts, own.support_level, own.floor_dropped))

    def test_cited_case_count_and_seat_preserve_the_own_set(self) -> None:
        config = config_for(stage_scored=False)
        pool = (entry("fixture-own", 1, None),)
        own = choose(pool, documents(pool), config, {}, {}, stage_scored=False)
        self.assertEqual(own.cited_case_count, 0)
        appended = replace(pool[0], chunk_id="fixture-cited-case", pool_rank=2, rank=2, cited_case=True)
        hit = replace(own.hits[0], number=2, chunk_id=appended.chunk_id, pool_rank=2, rank=2, seat="cited_case")
        extended = replace(own, hits=(*own.hits, hit), cited_case_count=1, appended_entries=(appended,))
        self.assertEqual(extended.hits[-1].to_wire()["seat"], "cited_case")
        self.assertEqual((extended.cited_case_count, extended.appended_entries), (1, (appended,)))
        self.assertEqual(extended.hits[:1], own.hits)
        self.assertEqual((extended.counts, extended.support_level), (own.counts, own.support_level))

    def test_amendment_seats_score_their_own_read_candidates_and_keep_first_pool_ranks(self) -> None:
        config = config_for({
            "pool_cap": 6, "final_k": 1, "final_reserved_controlling": 0, "final_reserved_exact_object": 1,
            "per_document_cap": 1, "abstention.floor": 0.5, "abstention.thin_below": 3,
        }, stage_scored=True)
        pin = entry("fixture-pin", 1, 0.1, pinned=True)
        score = replace(entry("fixture-score", 6, 0.8), rank=2)
        tail = replace(entry("fixture-tail", 2, None), rank=3)
        other_tail = tuple(replace(entry(f"fixture-other-tail-{rank}", rank, None), rank=rank + 1) for rank in (3, 4, 5))
        first = (pin, tail, *other_tail, score)
        first_map = documents((pin, score))
        repeated_chunk = replace(score, pool_rank=1, stage2_score=1.0)
        repeated_cluster = replace(entry("fixture-copy", 2, 0.99), dupe_cluster=pin.dupe_cluster)
        new = replace(entry("fixture-new", 5, 0.95), leg_ranks=(("dense", 1),), controlling_rank=1)
        held = replace(tail, pool_rank=3, rank=3, stage2_score=0.9, authority_tier="scotus")
        below = entry("fixture-low", 4, 0.4)
        unread = entry("fixture-unread", 6, 1.0)
        additions = (repeated_chunk, repeated_cluster, held, below, new, unread)
        other_map = documents(additions[:-1], {item.chunk_id: first_map[score.chunk_id].doc_id for item in additions})
        own = choose(first, first_map, config, {}, found_pins(first), stage_scored=True)
        self.assertEqual([hit.chunk_id for hit in own.hits], [pin.chunk_id, score.chunk_id])
        self.assertEqual(choose(first, first_map, config, {}, found_pins(first), stage_scored=True,
                                amendment_entries=None, amendment_passages=other_map), own)
        self.assertFalse({"amendment_candidates", "amendment_seated", "amendment_under_floor", "amendment_repeats", "own_hits"}
                         & own.counts.keys())
        result = choose(first, first_map, config, {}, found_pins(first), stage_scored=True,
                        amendment_entries=additions, amendment_passages=other_map, amendment_seats=AMENDMENT_SEATS)
        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
            (pin.chunk_id, "pin"), (new.chunk_id, "amendment"), (tail.chunk_id, "amendment"), (score.chunk_id, "score"),
        ])
        self.assertEqual([(hit.pool_rank, hit.rank, hit.stage2_score) for hit in result.hits[1:3]], [
            (score.pool_rank + 1, score.pool_rank + 1, new.stage2_score), (tail.pool_rank, tail.rank, held.stage2_score),
        ])
        self.assertEqual(result.appended_entries, (replace(new, pool_rank=score.pool_rank + 1, rank=score.pool_rank + 1,
                                                   leg_ranks=(), controlling_rank=None, appended=True),))
        self.assertEqual([hit.doc_id for hit in result.hits[1:]], [first_map[score.chunk_id].doc_id] * 3)
        self.assertEqual({key: result.counts[key] for key in (
            "amendment_candidates", "amendment_seated", "amendment_under_floor", "amendment_repeats", "own_hits", "size",
        )}, {"amendment_candidates": 5, "amendment_seated": 2, "amendment_under_floor": 1,
             "amendment_repeats": 2, "own_hits": 2, "size": 4})
        self.assertEqual(result.support_level, "thin")
        cleared = emptied_by_scope(result)
        self.assertEqual((cleared.hits, cleared.appended_entries, cleared.support_level), ((), (), "none"))
        self.assertEqual(cleared.counts, {**result.counts, "size": 0, "pinned": 0, "object_seats": {0: 0},
                                         "controlling_seated": 0, "matter_seated": 0, "by_tier": {}, "tokens": 0, "budget_dropped": 0,
                                         "objects_unseated": [], "scope_dropped": 4, "amendment_seated": 0, "own_hits": 0})

    def test_amendment_seats_follow_pool_order_with_stage_off(self) -> None:
        config = config_for(stage_scored=False)
        own = entry("fixture-own", 1, None)
        additions = [entry(f"fixture-extra-{rank}", rank, None) for rank in range(1, AMENDMENT_SEATS + 2)]
        result = choose((own,), documents((own,)), config, {}, {}, stage_scored=False,
                        amendment_entries=tuple(reversed(additions)), amendment_passages=documents(additions),
                        amendment_seats=AMENDMENT_SEATS)
        expected = additions[:AMENDMENT_SEATS]
        self.assertEqual([hit.chunk_id for hit in result.hits], [*(item.chunk_id for item in expected), own.chunk_id])
        self.assertEqual([hit.pool_rank for hit in result.hits[:-1]], list(range(2, AMENDMENT_SEATS + 2)))
        self.assertEqual([item.chunk_id for item in result.appended_entries], [item.chunk_id for item in expected])
        self.assertTrue(all(hit.stage2_score is None for hit in result.hits))

    def test_budget_drops_own_scores_then_amendments_then_protected_pins(self) -> None:
        config = config_for({"final_k": 1, "final_reserved_controlling": 0, "final_reserved_exact_object": 1}, stage_scored=True)
        pin = entry("fixture-pin", 1, 0.1, pinned=True)
        score = entry("fixture-score", 2, 0.9)
        additions = (entry("fixture-change", 1, 0.9), entry("fixture-second-change", 2, 0.8))
        own = (pin, score)
        own_map, other_map = documents(own), documents(additions)
        cost = own_map[pin.chunk_id].token_count
        for size, expected in ((4, (pin, *additions, score)), (3, (pin, *additions)),
                               (2, (pin, additions[0])), (1, (pin,)), (0, ())):
            with self.subTest(size=size):
                config["context_budget_tokens"] = max(1, size * cost)
                result = choose(own, own_map, config, {}, found_pins(own), stage_scored=True,
                                amendment_entries=additions, amendment_passages=other_map, amendment_seats=AMENDMENT_SEATS)
                self.assertEqual([hit.chunk_id for hit in result.hits], [item.chunk_id for item in expected])
                # A set the budget empties seats no amendment, so only its own two hits are dropped.
                self.assertEqual(result.counts["budget_dropped"], 4 - size if size else 2)
                self.assertEqual([item.chunk_id for item in result.appended_entries],
                                 [item.chunk_id for item in additions if item in expected])
        config["context_budget_tokens"] = 2 * cost
        result = choose((score,), own_map, config, {}, {}, stage_scored=True,
                        amendment_entries=additions, amendment_passages=other_map, amendment_seats=AMENDMENT_SEATS)
        self.assertEqual((result.hits, result.appended_entries, result.support_level), ((), (), "none"))
        self.assertEqual((result.counts["own_hits"], result.counts["amendment_seated"], result.counts["tokens"]), (0, 0, 0))
        self.assertEqual(result.counts["budget_dropped"], 3)

    def test_a_passage_the_budget_dropped_returns_as_an_amendment_seat(self) -> None:
        config = config_for({"final_k": 3, "final_reserved_controlling": 0}, stage_scored=True)
        first, second, change = entry("fixture-a", 1, 0.9), entry("fixture-b", 2, 0.8), entry("fixture-c", 3, 0.7)
        own = (first, second, change)
        own_map = documents(own)
        cost = own_map[first.chunk_id].token_count
        config["context_budget_tokens"] = 2 * cost
        fitted = choose(own, own_map, config, {}, {}, stage_scored=True)
        self.assertEqual([hit.chunk_id for hit in fitted.hits], [first.chunk_id, second.chunk_id])
        ranked_first = replace(change, pool_rank=1, stage2_score=0.99)
        result = choose(own, own_map, config, {}, {}, stage_scored=True, amendment_entries=(ranked_first,),
                        amendment_passages=documents((ranked_first,)), amendment_seats=AMENDMENT_SEATS)
        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits],
                         [(change.chunk_id, "amendment"), (first.chunk_id, "score")])
        self.assertEqual((result.hits[0].pool_rank, result.appended_entries), (change.pool_rank, ()))
        self.assertEqual((result.counts["amendment_repeats"], result.counts["budget_dropped"]), (0, 1))
        config["context_budget_tokens"] = cost
        emptied = choose(own, own_map, config, {}, {}, stage_scored=True, amendment_entries=(ranked_first,),
                         amendment_passages=documents((ranked_first,)), amendment_seats=AMENDMENT_SEATS)
        self.assertEqual((emptied.hits, emptied.counts["budget_dropped"]), ((), len(own)))

    def test_support_exemption_by_route_level_and_reason_for_an_empty_set(self) -> None:
        config = config_for({"abstention.floor": 0.5, "abstention.thin_below": 2}, stage_scored=True)
        under_floor = entry("fixture-under-floor", 1, 0.25)
        first = entry("fixture-first", 2, 0.75)
        second = entry("fixture-second", 3, 0.75)
        passages = documents((under_floor, first, second))
        short_budget: RetrievalConfig = {**config, "context_budget_tokens": passages[first.chunk_id].token_count - 1}
        for entries, settings, level, existence_exemption in (
            ((), config, "none", "existence"),
            ((under_floor,), config, "none", "existence"),
            ((first,), short_budget, "none", None),
            ((first,), config, "thin", None),
            ((first, second), config, "ok", None),
        ):
            for route in (*PLAN_INTENTS, None):
                with self.subTest(route=route, level=level, entries=entries):
                    result = choose(entries, passages, settings, {}, {}, stage_scored=True, route=route)
                    self.assertEqual(result.support_level, level)
                    self.assertEqual(support_exemption(route, result), existence_exemption if route == "existence" else None)
                    self.assertEqual(result.counts["scope_dropped"], 0)
                    self.assertEqual(
                        support_exemption(route, emptied_by_scope(result)), "existence" if route == "existence" else None,
                    )

    def test_scope_empties_pin_and_controlling_seats_and_keeps_selection_facts(self) -> None:
        config = config_for({
            "abstention.floor": 0.5, "final_k": 1, "final_reserved_controlling": 1, "final_reserved_exact_object": 1,
        }, stage_scored=True)
        pin = entry("fixture-pin", 1, 0.25, pinned=True)
        extra = replace(entry("fixture-extra-pin", 2, 0.25, pinned=True), object=2)
        persuasive = entry("fixture-persuasive", 3, 0.9)
        controlling = entry("fixture-controlling", 4, 0.75, tier="state_home")
        below_floor = entry("fixture-below-floor", 5, 0.25)
        entries = (pin, extra, persuasive, controlling, below_floor)
        result = choose(entries, documents(entries), config, {0: {pin.chunk_id}}, found_pins(entries), stage_scored=True)
        self.assertEqual({hit.seat for hit in result.hits}, {"pin", "controlling"})
        self.assertEqual(result.counts["object_seats"], {0: 1, 2: 0})
        self.assertEqual(result.floor_dropped, (below_floor.chunk_id,))
        original_counts = dict(result.counts)

        emptied = emptied_by_scope(result)

        self.assertEqual(emptied.hits, ())
        self.assertEqual(emptied.support_level, "none")
        self.assertEqual(emptied.floor_dropped, result.floor_dropped)
        self.assertEqual(emptied.counts, {
            **original_counts, "size": 0, "pinned": 0, "object_seats": {0: 0, 2: 0}, "controlling_seated": 0, "matter_seated": 0,
            "by_tier": {}, "tokens": 0, "budget_dropped": 0, "objects_unseated": [], "scope_dropped": len(result.hits),
        })
        self.assertEqual(result.counts, original_counts)
        self.assertEqual(result.counts["object_seats"], {0: 1, 2: 0})

    def test_picks_the_highest_raw_scores_of_the_read_candidates(self) -> None:
        config = config_for(stage_scored=True)
        limit = config["final_k"]
        floor = config["abstention.floor"]
        entries = [
            entry(f"fixture-chunk-{rank}", rank, floor + (1 - floor) * rank / (limit + 3))
            for rank in range(1, limit + 3)
        ]
        unread = entry("fixture-unread", len(entries) + 1, 1.0)
        passages = documents(entries)

        result = choose([*entries, unread], passages, config, {}, {}, stage_scored=True)

        expected = list(reversed(entries))[:limit]
        self.assertEqual([hit.chunk_id for hit in result.hits], [item.chunk_id for item in expected])
        self.assertEqual(result.counts, {
            "candidates": len(entries), "size": limit, "pinned": 0, "by_tier": {"persuasive": limit},
            "pins_past_share": 0, "object_seats": {},
            "tokens": sum(passages[item.chunk_id].token_count for item in expected),
            "controlling_seated": 0, "matter_seated": 0, "document_capped": 0, "document_cap_exemption": "cite", "exempt_documents": 0,
            "budget_dropped": 0, "scope_dropped": 0, "objects_unseated": [],
            "floor": floor, "floor_dropped": 0, "best_under_floor": None,
        })

    def test_floor_leaves_only_survivors_for_the_pick_seats_cap_and_budget(self) -> None:
        config = config_for({"final_k": 2, "final_reserved_controlling": 1, "per_document_cap": 1}, stage_scored=True)
        floor = config["abstention.floor"]
        step = (1 - floor) / 4
        best = entry("fixture-best", 1, floor + 2 * step)
        duplicate = entry("fixture-duplicate", 2, floor + step)
        boundary = entry("fixture-boundary", 3, floor)
        home = entry("fixture-z-home", 4, floor / 2, tier="state_home")
        tied = entry("fixture-a-tied", 5, floor / 2)
        weakest = entry("fixture-weakest", 6, floor / 4)
        entries = [best, duplicate, boundary, home, tied, weakest]
        passages = documents(entries, dict.fromkeys((best.chunk_id, duplicate.chunk_id, home.chunk_id), "fixture-shared"))
        config["context_budget_tokens"] = passages[best.chunk_id].token_count + passages[boundary.chunk_id].token_count

        # The discarded held hit cannot exempt the shared opinion from the cap.
        result = choose(entries, passages, config, {0: {home.chunk_id}}, {}, stage_scored=True)

        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
            (best.chunk_id, "score"), (boundary.chunk_id, "score"),
        ])
        self.assertEqual(result.floor_dropped, (tied.chunk_id, home.chunk_id, weakest.chunk_id))
        self.assertEqual(result.counts, {
            "candidates": len(entries), "size": 2, "pinned": 0, "controlling_seated": 0, "matter_seated": 0, "by_tier": {"persuasive": 2},
            "pins_past_share": 0, "object_seats": {},
            "tokens": config["context_budget_tokens"], "document_capped": 1, "document_cap_exemption": "cite",
            "exempt_documents": 0,
            "budget_dropped": 0, "scope_dropped": 0, "objects_unseated": [],
            "floor": floor, "floor_dropped": 3, "best_under_floor": tied.stage2_score,
        })

    def test_support_counts_pins_against_the_default_and_overridden_threshold(self) -> None:
        config = config_for({"abstention.floor": 1}, stage_scored=True)
        overridden: RetrievalConfig = {**config, "abstention.thin_below": 1}
        threshold = config["abstention.thin_below"]
        pins = [entry(f"fixture-pin-{i}", i, 0.0, pinned=True) for i in range(1, threshold + 1)]
        unpinned = entry("fixture-unpinned", threshold + 1, 0.0)
        passages = documents([*pins, unpinned])
        for count, level in ((0, "none"), (1, "thin"), (threshold - 1, "thin"), (threshold, "ok")):
            with self.subTest(count=count):
                entries = [*pins[:count], unpinned]
                result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)
                self.assertEqual([hit.chunk_id for hit in result.hits], [pin.chunk_id for pin in pins[:count]])
                self.assertEqual(result.floor_dropped, (unpinned.chunk_id,))
                self.assertEqual(result.support_level, level)
                self.assertEqual(
                    choose(entries, passages, overridden, {}, found_pins(entries), stage_scored=True).support_level,
                    "ok" if count else "none",
                )

    def test_the_protected_pin_leads_and_other_seats_follow_score_order(self) -> None:
        low_pin = entry("fixture-low-pin", 1, 0.1, pinned=True)
        high_pin = entry("fixture-high-pin", 2, 0.9, pinned=True)
        unseated = entry("fixture-unseated", 3, 0.3)
        best = replace(entry("fixture-best", 4, 0.7), rank=3)
        entries = [low_pin, high_pin, unseated, best]
        passages = documents(entries)

        config = config_for({"final_k": 1, "final_reserved_controlling": 0}, stage_scored=True)
        result = choose(entries, passages, config, {
            0: frozenset({low_pin.chunk_id}),
        }, found_pins(entries), stage_scored=True)

        self.assertEqual([hit.to_wire() for hit in result.hits], [
            {
                "number": number, "chunk_id": item.chunk_id, "pool_rank": item.pool_rank, "rank": item.rank,
                "stage2_score": item.stage2_score, "authority_tier": item.authority_tier,
                "seat": seat, "object": item.object,
                "doc_id": passages[item.chunk_id].doc_id, "tokens": passages[item.chunk_id].token_count,
            }
            for number, (item, seat) in enumerate(((low_pin, "pin"), (high_pin, "pin"), (best, "score")), start=1)
        ])
        self.assertEqual(result.counts["pinned"], 2)

    def test_the_protected_pin_leads_over_score_and_tier_in_every_mode(self) -> None:
        high_score = entry("fixture-high-score", 1, 0.9)
        high_tier = entry("fixture-high-tier", 2, 0.6, tier="scotus")
        pin = entry("fixture-protected", 3, 0.2, pinned=True)
        entries = [high_score, high_tier, pin]
        passages = documents(entries)
        weights = {**config_for(stage_scored=True)["hierarchy.weights"], "scotus": 1.0, "persuasive": 0.5}
        for mode in ("weighted", "lexicographic", "off"):
            for stage_scored in (True, False):
                with self.subTest(mode=mode, stage_scored=stage_scored):
                    config = config_for({
                        "hierarchy.mode": mode, "hierarchy.weights": weights, "final_k": 2,
                        "final_reserved_exact_object": 1, "final_reserved_controlling": 0,
                    }, stage_scored=stage_scored)
                    candidates = entries if stage_scored else [replace(item, stage2_score=None) for item in entries]
                    result = choose(candidates, passages, config, {}, found_pins(entries), stage_scored=stage_scored)

                    tail = (high_tier, high_score) if stage_scored and mode != "off" else (high_score, high_tier)
                    self.assertEqual([(hit.number, hit.chunk_id, hit.seat) for hit in result.hits], [
                        (1, pin.chunk_id, "pin"), (2, tail[0].chunk_id, "score"), (3, tail[1].chunk_id, "score"),
                    ])

    def test_a_held_pin_leads_over_a_higher_scored_citing_pin(self) -> None:
        citing = entry("fixture-citing", 1, 0.9, pinned=True)
        held = entry("fixture-held", 2, 0.2, pinned=True)
        entries = [citing, held]
        config = config_for({"final_reserved_exact_object": 1}, stage_scored=True)

        result = choose(entries, documents(entries), config, {0: {held.chunk_id}}, found_pins(entries), stage_scored=True)

        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
            (held.chunk_id, "pin"), (citing.chunk_id, "score"),
        ])

    def test_protected_pins_lead_in_message_order_for_two_and_five_objects(self) -> None:
        for object_count in (2, 5):
            with self.subTest(object_count=object_count):
                pins = [
                    replace(entry(
                        f"fixture-object-{index}", object_count - index + 1, 0.2 + index / 10, pinned=True,
                    ), object=index)
                    for index in range(object_count)
                ]
                score = entry("fixture-score", 1, 0.9)
                entries = [score, *reversed(pins)]
                config = config_for({"final_reserved_exact_object": object_count}, stage_scored=True)

                result = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=True)

                self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [
                    (number, item.chunk_id) for number, item in enumerate([*pins, score], start=1)
                ])

    def test_a_shared_protected_pin_leads_once_at_the_first_objects_place(self) -> None:
        separate = replace(entry("fixture-separate", 1, 0.8, pinned=True), object=1)
        shared = entry("fixture-shared", 2, 0.4, pinned=True)
        entries = [separate, shared]
        found = {0: {shared.chunk_id}, 1: {separate.chunk_id}, 2: {shared.chunk_id}}
        config = config_for({"final_reserved_exact_object": 2}, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, found, stage_scored=True)

        self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [
            (1, shared.chunk_id), (2, separate.chunk_id),
        ])
        self.assertEqual(result.counts["object_seats"], {0: 1, 1: 1, 2: 1})

    def test_mode_order_stands_when_no_pin_seat_is_dealt(self) -> None:
        pin = entry("fixture-unseated-pin", 1, 0.6, pinned=True)
        score = entry("fixture-score", 2, 0.9)
        entries = [pin, score]
        for seats, found in ((0, found_pins(entries)), (1, {})):
            with self.subTest(seats=seats):
                config = config_for({"final_reserved_exact_object": seats}, stage_scored=True)
                result = choose(entries, documents(entries), config, {}, found, stage_scored=True)

                self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
                    (score.chunk_id, "score"), (pin.chunk_id, "score"),
                ])

    def test_budget_drops_the_weaker_protected_pin_even_when_it_would_lead(self) -> None:
        first = entry("fixture-first-protected", 1, 0.2, pinned=True)
        second = replace(entry("fixture-second-protected", 2, 0.9, pinned=True), object=1)
        entries = [first, second]
        passages = documents(entries)
        config = config_for({"final_reserved_exact_object": 2}, stage_scored=True)
        found = found_pins(entries)

        result = choose(entries, passages, config, {}, found, stage_scored=True)
        self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [
            (1, first.chunk_id), (2, second.chunk_id),
        ])

        config["context_budget_tokens"] = passages[second.chunk_id].token_count
        result = choose(entries, passages, config, {}, found, stage_scored=True)
        self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [(1, second.chunk_id)])
        self.assertEqual(result.counts["objects_unseated"], [0])

    def test_pin_seats_are_dealt_evenly_in_message_order_and_bound_the_final_set(self) -> None:
        config = config_for(stage_scored=True)
        reservation = config["reservations.exact_object"]
        seats = config["final_reserved_exact_object"]
        final_k = config["final_k"]
        for object_count in range(1, config["exact_object_cap"] + 2):
            with self.subTest(object_count=object_count):
                pins = [
                    replace(entry(
                        f"fixture-pin-{index}-{offset}", index * reservation + offset + 1,
                        1 - offset / (2 * reservation), pinned=True,
                    ), object=index)
                    for index in range(object_count) for offset in range(reservation)
                ]
                entries = [*pins, *(
                    entry(f"fixture-score-{offset}", len(pins) + offset + 1, config["abstention.floor"])
                    for offset in range(final_k)
                )]
                found = found_pins(pins)
                result = choose(entries, documents(entries), config, {}, found, stage_scored=True)

                dealt = min(len(pins), seats)
                share, extra = divmod(dealt, object_count)
                shares = {index: share + int(index < extra) for index in range(object_count)}
                self.assertEqual(result.counts["object_seats"], shares)
                self.assertEqual(result.counts["pinned"], dealt)
                self.assertEqual(result.counts["pins_past_share"], len(pins) - dealt)
                self.assertEqual({hit.chunk_id for hit in result.hits if hit.seat == "pin"}, {
                    pins[index * reservation + offset].chunk_id
                    for index, count in shares.items() for offset in range(count)
                })
                self.assertEqual(len(result.hits), final_k + dealt)
                self.assertLessEqual(len(result.hits), final_k + seats)

    def test_a_short_object_passes_unfilled_pin_seats_to_the_next_object(self) -> None:
        first = entry("fixture-first-object", 1, 0.8, pinned=True)
        others = [
            replace(entry(f"fixture-second-object-{rank}", rank, 1 / rank, pinned=True), object=1)
            for rank in (2, 3, 4)
        ]
        entries = [first, *others]
        config = config_for({"final_reserved_exact_object": 3}, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=True)

        self.assertEqual(result.counts["object_seats"], {0: 1, 1: 2})
        self.assertEqual(result.counts["pins_past_share"], 1)
        self.assertEqual([hit.chunk_id for hit in result.hits if hit.seat == "pin"], [
            first.chunk_id, others[0].chunk_id, others[1].chunk_id,
        ])

    def test_a_matched_name_deals_one_pin_per_case_before_second_pins(self) -> None:
        # The best-ranked case comes last in case order and has two pins ranked
        # above every other case's pins. Each other case must get its turn first.
        cases = tuple(range(CASE_NAME_MAX_CASES))
        ranked = tuple(
            entry(f"fixture-case-{case}-pin-{offset}", rank, 1 - rank / (2 * len(cases) + 1), pinned=True)
            for rank, (case, offset) in enumerate(
                ((case, offset) for case in reversed(cases) for offset in (1, 2)), start=1,
            )
        )
        groups = tuple(
            tuple(item.chunk_id for item in reversed(ranked) if item.chunk_id.startswith(f"fixture-case-{case}-"))
            for case in cases
        )
        best = {case: f"fixture-case-{case}-pin-1" for case in cases}
        deal = (best[cases[-1]], *(best[case] for case in cases[:-1]), *(
            item.chunk_id for item in ranked if item.chunk_id not in best.values()
        ))
        for stage_scored in (True, False):
            entries = ranked if stage_scored else tuple(replace(item, stage2_score=None) for item in ranked)
            for seats in range(1, len(deal) + 1):
                with self.subTest(stage_scored=stage_scored, seats=seats):
                    config = config_for({
                        "final_reserved_exact_object": seats, "final_reserved_controlling": 0, "final_k": 1,
                    }, stage_scored=stage_scored)
                    result = choose(
                        entries, documents(entries), config, {}, found_pins(entries),
                        stage_scored=stage_scored, case_groups={0: groups},
                    )
                    self.assertEqual({hit.chunk_id for hit in result.hits if hit.seat == "pin"}, set(deal[:seats]))
                    self.assertEqual(result.hits[0].chunk_id, deal[0])
                    self.assertEqual(result.counts["object_seats"], {0: seats})
                    self.assertEqual(result.counts["pins_past_share"], len(deal) - seats)

    def test_an_object_without_case_groups_keeps_its_deal_beside_a_name(self) -> None:
        name_first = entry("fixture-name-first", 1, 0.95, pinned=True)
        name_second = entry("fixture-name-second", 2, 0.9, pinned=True)
        name_other_case = entry("fixture-name-other-case", 3, 0.1, pinned=True)
        ordinary = tuple(
            replace(entry(f"fixture-ordinary-{rank}", rank, score, pinned=True), object=1)
            for rank, score in ((4, 0.8), (5, 0.7), (6, 0.6))
        )
        entries = (name_first, name_second, name_other_case, *ordinary)
        passages = documents(entries)
        found = found_pins(entries)
        config = config_for({"final_reserved_exact_object": 4, "final_reserved_controlling": 0}, stage_scored=True)
        baseline = choose(entries, passages, config, {}, found, stage_scored=True)
        self.assertEqual(choose(entries, passages, config, {}, found, stage_scored=True, case_groups={}), baseline)
        result = choose(
            entries, passages, config, {}, found, stage_scored=True,
            case_groups={0: ({name_first.chunk_id, name_second.chunk_id}, {name_other_case.chunk_id})},
        )
        ordinary_pins = {item.chunk_id for item in ordinary[:2]}
        self.assertEqual({hit.chunk_id for hit in baseline.hits if hit.seat == "pin"},
                         {name_first.chunk_id, name_second.chunk_id, *ordinary_pins})
        self.assertEqual({hit.chunk_id for hit in result.hits if hit.seat == "pin"},
                         {name_first.chunk_id, name_other_case.chunk_id, *ordinary_pins})
        self.assertEqual(result.hits[:2], baseline.hits[:2])
        self.assertEqual(result.counts, baseline.counts)

    def test_three_pin_seats_go_to_the_first_three_objects_in_message_order(self) -> None:
        pins = [
            replace(entry(f"fixture-pin-{index}", offset + 1, 0.9, pinned=True), object=index)
            for offset, index in enumerate((7, 5, 3, 1))
        ]
        config = config_for({"final_reserved_exact_object": 3}, stage_scored=True)

        result = choose(pins, documents(pins), config, {}, found_pins(pins), stage_scored=True)

        self.assertEqual([hit.object for hit in result.hits if hit.seat == "pin"], [1, 3, 5])
        self.assertEqual(result.counts["object_seats"], {1: 1, 3: 1, 5: 1, 7: 0})
        self.assertEqual(result.counts["objects_unseated"], [])

    def test_stage_off_seats_pins_in_pool_order_and_places_excess_pins_after_unpinned_hits(self) -> None:
        first = entry("fixture-first-pin", 1, None, pinned=True)
        excess = entry("fixture-excess-pin", 2, None, pinned=True)
        unpinned = entry("fixture-unpinned", 3, None)
        later = entry("fixture-later-pin", 4, None, pinned=True)
        entries = [later, unpinned, excess, first]
        config = config_for({
            "final_reserved_exact_object": 1, "final_k": 2, "final_reserved_controlling": 0,
        }, stage_scored=False)

        result = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=False)

        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
            (first.chunk_id, "pin"), (unpinned.chunk_id, "score"), (excess.chunk_id, "score"),
        ])

    def test_pins_past_their_share_keep_the_floor_exemption_and_follow_the_document_cap(self) -> None:
        floor = 0.5
        best = entry("fixture-best-pin", 1, floor * 0.8, pinned=True)
        next_pin = entry("fixture-next-pin", 2, floor * 0.6, pinned=True)
        lowest = entry("fixture-lowest-pin", 3, floor * 0.4, pinned=True)
        above = entry("fixture-above-floor", 4, 0.9)
        below = entry("fixture-below-floor", 5, floor / 2)
        entries = [best, next_pin, lowest, above, below]
        passages = documents(entries, dict.fromkeys((best.chunk_id, next_pin.chunk_id, lowest.chunk_id), "fixture-cited"))
        for seats, expected, capped in (
            (0, [(above.chunk_id, "score"), (best.chunk_id, "score")], 2),
            (1, [(best.chunk_id, "pin"), (above.chunk_id, "score"), (next_pin.chunk_id, "score")], 1),
        ):
            with self.subTest(seats=seats):
                config = config_for({
                    "final_reserved_exact_object": seats, "per_document_cap": 1, "abstention.floor": floor,
                }, stage_scored=True)
                result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)

                self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], expected)
                self.assertEqual(result.floor_dropped, (below.chunk_id,))
                self.assertEqual(result.counts["floor_dropped"], 1)
                self.assertEqual(result.counts["document_capped"], capped)
                self.assertEqual(result.counts["pins_past_share"], 3 - seats)
                self.assertEqual(result.counts["pinned"], seats)
                self.assertEqual(result.counts["objects_unseated"], [])

    def test_a_pin_past_its_share_can_take_a_controlling_seat(self) -> None:
        first = entry("fixture-score", 1, 0.9)
        controlling = entry("fixture-controlling-pin", 2, 0.1, pinned=True, tier="scotus")
        entries = [first, controlling]
        config = config_for({
            "final_k": 1, "final_reserved_controlling": 1, "final_reserved_exact_object": 0,
        }, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=True)

        self.assertEqual([(hit.chunk_id, hit.seat, hit.object) for hit in result.hits], [
            (controlling.chunk_id, "controlling", controlling.object),
        ])
        self.assertEqual(result.floor_dropped, ())

    def test_equal_scores_break_by_pool_rank_then_chunk_id(self) -> None:
        config = config_for({"final_k": 2, "final_reserved_controlling": 0}, stage_scored=True)
        floor = config["abstention.floor"]
        first = entry("fixture-z", 1, floor)
        second = entry("fixture-a", 2, floor)
        third = entry("fixture-b", 2, floor)
        entries = [third, second, first]

        result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)

        self.assertEqual([hit.chunk_id for hit in result.hits], [first.chunk_id, second.chunk_id])

    def test_stage_off_takes_unpinned_candidates_in_pool_order_beside_pins(self) -> None:
        unread = entry("fixture-unread", 1, None)
        first = entry("fixture-first", 2, None)
        pin = entry("fixture-pin", 3, None, pinned=True)
        last = entry("fixture-last", 4, None)
        passages = documents([first, pin, last])

        config = config_for({"final_k": 1, "final_reserved_controlling": 0}, stage_scored=False)
        result = choose([last, unread, pin, first], passages, config, {}, found_pins([last, unread, pin, first]), stage_scored=False)

        self.assertEqual([(hit.chunk_id, hit.stage2_score) for hit in result.hits], [(pin.chunk_id, None), (first.chunk_id, None)])
        self.assertEqual(result.floor_dropped, ())
        self.assertEqual(result.counts["floor"], config["abstention.floor"])
        self.assertEqual(result.counts["floor_dropped"], 0)
        self.assertIsNone(result.counts["best_under_floor"])

    def test_document_cap_passes_over_a_chunk_and_does_not_count_pins(self) -> None:
        cap = config_for(stage_scored=True)["per_document_cap"]
        config = config_for({"final_k": cap + 1, "final_reserved_controlling": 0, "abstention.floor": 0}, stage_scored=True)
        pin = entry("fixture-pin", 1, 1.0, pinned=True)
        repeated = [entry(f"fixture-repeated-{rank}", rank, 1 / rank) for rank in range(2, cap + 3)]
        next_opinion = entry("fixture-next-opinion", cap + 3, 0.0)
        entries = [pin, *repeated, next_opinion]
        passages = documents(entries, dict.fromkeys((item.chunk_id for item in [pin, *repeated]), "fixture-shared"))

        for limit, expected, capped in (
            (cap, [pin, *repeated[:cap], next_opinion], 1),
            (0, [pin, *repeated], 0),
        ):
            with self.subTest(limit=limit):
                result = choose(entries, passages, {**config, "per_document_cap": limit}, {}, found_pins(entries), stage_scored=True)
                self.assertEqual([hit.chunk_id for hit in result.hits], [item.chunk_id for item in expected])
                self.assertEqual(result.counts["pinned"], 1)
                self.assertEqual(result.counts["document_capped"], capped)

    def test_reporter_exempts_the_document_with_more_held_hits_or_the_best_pool_rank(self) -> None:
        config = config_for({"abstention.floor": 0}, stage_scored=True)
        cap = config["per_document_cap"]
        early = [entry(f"fixture-early-{rank}", rank, 0.4) for rank in range(1, cap + 2)]
        later = [entry(f"fixture-later-{rank}", rank, 0.8) for rank in range(cap + 2, 2 * cap + 3)]
        unread = entry("fixture-unread", 2 * cap + 3, 1.0)
        entries = [*early, *later, unread]
        passages = documents(entries[:-1], {
            **dict.fromkeys((item.chunk_id for item in early), "fixture-first-opinion"),
            **dict.fromkeys((item.chunk_id for item in later), "fixture-second-opinion"),
        })
        most_held = {early[0].chunk_id, later[0].chunk_id, later[1].chunk_id}
        for held_by_object, kept, exemptions, capped in (
            ({0: most_held, 1: most_held, 2: {unread.chunk_id}}, [*later, *early[:cap]], 1, 1),
            ({0: {early[0].chunk_id, later[0].chunk_id}}, [*later[:cap], *early], 1, 1),
            ({0: {early[0].chunk_id}, 1: {later[0].chunk_id}}, [*later, *early], 2, 0),
        ):
            with self.subTest(held_by_object=held_by_object):
                result = choose(entries, passages, config, held_by_object, {}, stage_scored=True)
                self.assertEqual([hit.chunk_id for hit in result.hits], [item.chunk_id for item in kept])
                self.assertEqual(result.counts["exempt_documents"], exemptions)
                self.assertEqual(result.counts["document_capped"], capped)

    def test_route_controls_document_exemptions_and_the_cap_counts_only_unpinned_hits(self) -> None:
        cap = 3
        pin = entry("fixture-pin", 1, 1.0, pinned=True)
        cited = [entry(f"fixture-cited-{rank}", rank, 1 / rank) for rank in range(2, cap + 3)]
        other = [entry(f"fixture-other-{rank}", rank, 1 / rank) for rank in range(cap + 3, 2 * cap + 4)]
        entries = [pin, *cited, *other]
        passages = documents(entries, {
            **dict.fromkeys((item.chunk_id for item in [pin, *cited]), "fixture-cited-opinion"),
            **dict.fromkeys((item.chunk_id for item in other), "fixture-other-opinion"),
        })
        config = config_for({
            "per_document_cap": cap, "final_k": len(cited) + len(other),
            "final_reserved_controlling": 0, "abstention.floor": 0,
        }, stage_scored=True)
        held = {0: {pin.chunk_id}}
        capped_hits = [pin, *cited[:cap], *other[:cap]]
        cases: tuple[tuple[PlanIntent | None, list[PoolEntry], str, int, int], ...] = (
            ("lookup", entries, "turn", 0, 0),
            (None, [pin, *cited, *other[:cap]], "cite", 1, 1),
            ("doctrinal", capped_hits, "none", 0, 2),
            ("standard", capped_hits, "none", 0, 2),
            ("existence", capped_hits, "none", 0, 2),
        )
        for route, kept, rule, exempt_documents, document_capped in cases:
            with self.subTest(route=route):
                result = choose(entries, passages, config, held, found_pins(entries), stage_scored=True, route=route)
                self.assertEqual([hit.chunk_id for hit in result.hits], [item.chunk_id for item in kept])
                self.assertEqual(result.hits[0].seat, "pin")
                self.assertEqual(result.counts["document_cap_exemption"], rule)
                self.assertEqual(result.counts["exempt_documents"], exempt_documents)
                self.assertEqual(result.counts["document_capped"], document_capped)

    def test_controlling_seats_displace_the_lowest_unpinned_hits_and_admit_state_home(self) -> None:
        pin = entry("fixture-pin", 1, 1.0, pinned=True, tier="scotus")
        best = entry("fixture-best", 2, 0.9)
        matter = entry("fixture-matter", 3, 0.8, tier="matter")
        low = entry("fixture-low", 4, 0.7)
        other_matter = entry("fixture-other-matter", 5, 0.6, tier="matter")
        other_persuasive = entry("fixture-other-persuasive", 6, 0.5)
        state = entry("fixture-state", 7, 0.4, tier="state_home")
        circuit = entry("fixture-circuit", 8, 0.3, tier="circuit_published")
        entries = [pin, best, matter, low, other_matter, other_persuasive, state, circuit]
        config = config_for({"final_k": 3, "final_reserved_controlling": 3, "abstention.floor": 0}, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=True)

        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
            pin.chunk_id: "pin", best.chunk_id: "score", state.chunk_id: "controlling", circuit.chunk_id: "controlling",
        })
        self.assertEqual(result.counts["controlling_seated"], 2)

    def test_matter_reserve_respects_the_floor_and_keeps_score_seats(self) -> None:
        config = config_for({
            "final_k": 3, "final_reserved_controlling": 0, "final_reserved_matter": 3, "abstention.floor": 0.4,
        }, stage_scored=True)
        entries = [
            entry("direct", 1, 0.95, tier="matter"), entry("first", 2, 0.9), entry("last", 3, 0.8),
            entry("below", 4, 0.3, tier="matter"), entry("eligible", 5, 0.4, tier="matter"),
        ]
        result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)
        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
            "direct": "score", "first": "score", "eligible": "matter",
        })
        self.assertEqual(result.floor_dropped, ("below",))
        self.assertEqual(result.counts["matter_seated"], 1)
        empty = emptied_by_scope(result)
        self.assertEqual(empty.hits, ())
        self.assertEqual(empty.counts["matter_seated"], 0)
        self.assertEqual(empty.counts["scope_dropped"], len(result.hits))

    def test_matter_replacement_uses_the_freed_document_slot_and_skips_a_full_document(self) -> None:
        config = config_for({
            "final_k": 2, "final_reserved_controlling": 0, "final_reserved_matter": 1,
            "per_document_cap": 1, "abstention.floor": 0,
        }, stage_scored=True)
        entries = [
            entry("best", 1, 0.9), entry("victim", 2, 0.8), entry("later", 3, 0.4, tier="matter"),
            entry("blocked", 4, 0.7, tier="matter"), entry("freed", 5, 0.6, tier="matter"),
        ]
        passages = documents(entries, {"best": "full", "blocked": "full", "victim": "shared", "freed": "shared"})
        result = choose(entries, passages, config, {}, {}, stage_scored=True)
        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {"best": "score", "freed": "matter"})
        self.assertEqual(result.counts["document_capped"], 1)

    def test_controlling_and_matter_replacements_protect_each_others_needed_hits(self) -> None:
        entries = [
            entry("best", 1, 0.95), entry("second", 2, 0.9), entry("court", 3, 0.8, tier="scotus"),
            entry("upload", 4, 0.7, tier="matter"), entry("other", 5, 0.6, tier="matter"),
            entry("home", 6, 0.5, tier="state_home"),
        ]
        for mode in ("weighted", "lexicographic"):
            with self.subTest(mode=mode):
                config = config_for({
                    "final_k": 3, "final_reserved_controlling": 2, "final_reserved_matter": 2,
                    "hierarchy.mode": mode, "abstention.floor": 0,
                }, stage_scored=True)
                result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)
                self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
                    "court": "score", "home": "controlling", "upload": "matter",
                })
                self.assertEqual((result.counts["matter_seated"], result.counts["controlling_seated"]), (1, 1))

    def test_only_the_best_chosen_hit_up_to_each_reserve_is_protected(self) -> None:
        config = config_for({
            "final_k": 3, "final_reserved_controlling": 1, "final_reserved_matter": 1,
        }, stage_scored=False)
        for held, incoming, seat in (("matter", "scotus", "controlling"), ("scotus", "matter", "matter")):
            with self.subTest(held=held):
                entries = [
                    entry("first", 1, None), entry("needed", 2, None, tier=held),
                    entry("extra", 3, None, tier=held), entry("incoming", 4, None, tier=incoming),
                ]
                result = choose(entries, documents(entries), config, {}, {}, stage_scored=False)
                self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
                    ("first", "score"), ("needed", "score"), ("incoming", seat),
                ])

    def test_pool_order_and_what_the_hierarchy_leaves_of_a_small_final_k(self) -> None:
        size = 5
        corpus = [entry(f"corpus-{i}", i, None, tier="scotus") for i in range(1, size + 1)]
        uploads = [entry(f"upload-{i}", size + i, None, tier="matter") for i in range(1, size + 2)]
        entries = [*corpus, *uploads]
        for mode in ("weighted", "off"):
            with self.subTest(mode=mode):
                config = config_for({"final_k": size, "hierarchy.mode": mode}, stage_scored=False)
                held = config["final_reserved_controlling"] if mode != "off" else 0
                seats = min(config["final_reserved_matter"], size - held)
                result = choose(entries, documents(entries), config, {}, {}, stage_scored=False)
                self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [
                    *((item.chunk_id, "score") for item in corpus[:size - seats]),
                    *((item.chunk_id, "matter") for item in uploads[:seats]),
                ])
                self.assertEqual(result.counts["matter_seated"], seats)
                self.assertEqual(result.support_level, "thin" if size < config["abstention.thin_below"] else "ok")

    def test_corpus_only_selection_is_independent_of_the_matter_reserve(self) -> None:
        entries = [entry("first", 1, None), entry("last", 2, None), entry("court", 3, None, tier="scotus")]
        config = config_for({"final_k": 2, "final_reserved_controlling": 1}, stage_scored=False)
        passages = documents(entries)
        result = choose(entries, passages, config, {}, {}, stage_scored=False)
        disabled: RetrievalConfig = {**config, "final_reserved_matter": 0}
        self.assertEqual(result, choose(entries, passages, disabled, {}, {}, stage_scored=False))
        self.assertEqual(result.counts["matter_seated"], 0)

    def test_controlling_replacements_respect_the_cap_and_can_use_the_vacated_document_slot(self) -> None:
        best = entry("fixture-best", 1, 0.9)
        next_best = entry("fixture-next-best", 2, 0.8)
        lowest = entry("fixture-lowest", 3, 0.7)
        blocked = entry("fixture-blocked", 4, 0.6, tier="scotus")
        from_same_doc = entry("fixture-same-doc", 5, 0.5, tier="state_home")
        from_new_doc = entry("fixture-new-doc", 6, 0.4, tier="state_home")
        entries = [best, next_best, lowest, blocked, from_same_doc, from_new_doc]
        passages = documents(entries, {
            best.chunk_id: "fixture-full", blocked.chunk_id: "fixture-full",
            lowest.chunk_id: "fixture-vacated", from_same_doc.chunk_id: "fixture-vacated",
        })
        config = config_for({
            "final_k": 3, "final_reserved_controlling": 2, "per_document_cap": 1, "abstention.floor": 0,
        }, stage_scored=True)

        result = choose(entries, passages, config, {}, {}, stage_scored=True)

        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
            best.chunk_id: "score", from_same_doc.chunk_id: "controlling", from_new_doc.chunk_id: "controlling",
        })
        self.assertEqual(result.counts["document_capped"], 1)

        # One more seat frees the first opinion's slot, so the earlier blocked hit can enter.
        result = choose(entries, passages, {**config, "final_reserved_controlling": 3}, {}, {}, stage_scored=True)
        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
            blocked.chunk_id: "controlling", from_same_doc.chunk_id: "controlling", from_new_doc.chunk_id: "controlling",
        })
        self.assertEqual(result.counts["document_capped"], 0)

        lookup = choose(entries, passages, config, {}, {}, stage_scored=True, route="lookup")
        self.assertEqual({hit.chunk_id: hit.seat for hit in lookup.hits}, {
            best.chunk_id: "score", blocked.chunk_id: "controlling", from_same_doc.chunk_id: "controlling",
        })
        self.assertEqual(lookup.counts["document_cap_exemption"], "turn")
        self.assertEqual(lookup.counts["document_capped"], 0)

    def test_circuit_split_keeps_the_out_of_circuit_hits_that_outrank_marginal_home_hits(self) -> None:
        config = config_for(stage_scored=True)
        seats = config["final_reserved_controlling"]
        unreserved = config["final_k"] - seats
        strong_home = [entry(f"fixture-home-{i}", i, 0.95, tier="circuit_published") for i in range(1, seats + 1)]
        on_point = [entry(f"fixture-split-{i}", seats + i, 0.7) for i in range(1, unreserved + 1)]
        marginal_home = entry("fixture-marginal-home", seats + unreserved + 1, 0.55, tier="circuit_published")
        entries = [*strong_home, *on_point, marginal_home]

        result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)

        self.assertEqual({hit.chunk_id: hit.seat for hit in result.hits}, {
            item.chunk_id: "score" for item in [*strong_home, *on_point]
        })
        self.assertEqual(result.counts["controlling_seated"], 0)

    def test_orders_apply_to_the_same_selection_including_pins(self) -> None:
        persuasive = entry("fixture-persuasive", 1, 0.95, pinned=True)
        matter = entry("fixture-matter", 2, 0.8, tier="matter")
        circuit = entry("fixture-circuit", 3, 0.55, tier="circuit_published")
        scotus = entry("fixture-scotus", 4, 0.48, tier="scotus")
        district = entry("fixture-district", 5, 0.3, tier="district_home")
        state = entry("fixture-state", 6, 0.29, tier="state_home")
        best_circuit = entry("fixture-best-circuit", 7, 0.62, tier="circuit_published")
        entries = [persuasive, matter, circuit, scotus, district, state, best_circuit]
        passages = documents(entries)
        config = config_for(stage_scored=True)
        weights = config["hierarchy.weights"]

        def weighted(item: PoolEntry) -> float:
            assert item.stage2_score is not None
            return item.stage2_score * weights[item.authority_tier]

        for mode, expected in (
            ("weighted", [persuasive, *sorted(entries[1:], key=weighted, reverse=True)]),
            ("lexicographic", [persuasive, scotus, matter, best_circuit, circuit, district, state]),
            ("off", [persuasive, matter, best_circuit, circuit, scotus, district, state]),
        ):
            with self.subTest(mode=mode):
                config = config_for({"hierarchy.mode": mode, "abstention.floor": 0}, stage_scored=True)
                result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)
                self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [
                    (number, item.chunk_id) for number, item in enumerate(expected, start=1)
                ])

    def test_equal_weighted_scores_keep_pool_order_and_zero_weight_does_not_remove_a_hit(self) -> None:
        first = entry("fixture-first", 1, 0.25, tier="scotus")
        second = entry("fixture-second", 2, 0.5, tier="circuit_published")
        zero = entry("fixture-zero", 3, 1.0)
        entries = [second, zero, first]
        config = config_for(stage_scored=True)
        weights = {**config["hierarchy.weights"], "scotus": 1.0, "circuit_published": 0.5, "persuasive": 0.0}
        config = config_for({"hierarchy.weights": weights, "abstention.floor": 0}, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)

        self.assertEqual([hit.chunk_id for hit in result.hits], [first.chunk_id, second.chunk_id, zero.chunk_id])

    def test_zero_weighted_ties_keep_the_ranked_order_and_the_budget_drops_the_weaker(self) -> None:
        # Fused order puts the weaker hit first; the stage's rank puts the stronger one first.
        weaker = replace(entry("fixture-weaker", 1, 0.2), rank=2)
        stronger = replace(entry("fixture-stronger", 2, 0.9), rank=1)
        entries = [weaker, stronger]
        passages = documents(entries)
        release = config_for(stage_scored=True)
        weights = {**release["hierarchy.weights"], "persuasive": 0.0}
        budget = passages[stronger.chunk_id].token_count
        config = config_for({"hierarchy.weights": weights, "context_budget_tokens": budget, "abstention.floor": 0}, stage_scored=True)

        result = choose(entries, passages, config, {}, {}, stage_scored=True)

        self.assertEqual([hit.chunk_id for hit in result.hits], [stronger.chunk_id])
        self.assertEqual(result.counts["budget_dropped"], 1)

    def test_scored_off_mode_leaves_the_low_controlling_hit_below_the_cutoff(self) -> None:
        best = entry("fixture-best", 1, 0.9)
        home = entry("fixture-home", 2, 0.1, tier="state_home")
        entries = [best, home]
        config = config_for({
            "final_k": 1, "final_reserved_controlling": 1, "hierarchy.mode": "off", "abstention.floor": 0,
        }, stage_scored=True)

        result = choose(entries, documents(entries), config, {}, {}, stage_scored=True)

        self.assertEqual([(hit.chunk_id, hit.seat) for hit in result.hits], [(best.chunk_id, "score")])

    def test_stage_off_keeps_pool_order_under_the_cap_and_the_modes_control_reservations(self) -> None:
        first = entry("fixture-first", 1, None)
        capped = entry("fixture-capped", 2, None)
        matter = entry("fixture-matter", 3, None, tier="matter")
        pin = entry("fixture-pin", 4, None, pinned=True)
        state = entry("fixture-state", 5, None, tier="state_home")
        circuit = entry("fixture-circuit", 6, None, tier="circuit_published")
        entries = [first, capped, matter, pin, state, circuit]
        passages = documents(entries, {first.chunk_id: "fixture-shared", capped.chunk_id: "fixture-shared"})
        for mode, expected in (
            ("weighted", [(pin, "pin"), (matter, "score"), (state, "controlling")]),
            ("lexicographic", [(pin, "pin"), (matter, "score"), (state, "controlling")]),
            ("off", [(pin, "pin"), (first, "score"), (matter, "score")]),
        ):
            with self.subTest(mode=mode):
                config = config_for({
                    "final_k": 2, "final_reserved_controlling": 1, "per_document_cap": 1, "hierarchy.mode": mode,
                }, stage_scored=False)
                result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=False)
                self.assertEqual([(hit.chunk_id, hit.seat, hit.stage2_score) for hit in result.hits], [
                    (item.chunk_id, seat, None) for item, seat in expected
                ])
                self.assertEqual(result.counts["document_capped"], 1)

    def test_budget_keeps_exact_fit_and_drops_the_bottom_chunk_whole_one_token_over(self) -> None:
        first = entry("fixture-first", 1, 0.9)
        second = entry("fixture-second", 2, 0.8)
        displaced = entry("fixture-displaced", 3, 0.7)
        state = entry("fixture-state", 4, 0.2, tier="state_home")
        entries = [first, second, displaced, state]
        passages = documents(entries)
        selected = (first, second, state)
        total = sum(passages[item.chunk_id].token_count for item in selected)
        config = config_for({
            "final_k": len(selected), "final_reserved_controlling": 1, "abstention.floor": 0,
        }, stage_scored=True)

        for budget, expected, dropped, seats, level in (
            (total, selected, 0, 1, "ok"), (total - 1, selected[:-1], 1, 0, "thin"),
        ):
            with self.subTest(budget=budget):
                result = choose(entries, passages, {**config, "context_budget_tokens": budget}, {}, {}, stage_scored=True)
                self.assertEqual([(hit.number, hit.chunk_id, hit.tokens) for hit in result.hits], [
                    (number, item.chunk_id, passages[item.chunk_id].token_count)
                    for number, item in enumerate(expected, start=1)
                ])
                self.assertEqual(result.counts, {
                    "candidates": len(entries), "size": len(expected), "pinned": 0, "controlling_seated": seats, "matter_seated": 0,
                    "pins_past_share": 0, "object_seats": {},
                    "by_tier": {tier: sum(item.authority_tier == tier for item in expected)
                                for tier in {item.authority_tier for item in expected}},
                    "tokens": sum(passages[item.chunk_id].token_count for item in expected),
                    "document_capped": 0, "document_cap_exemption": "cite", "exempt_documents": 0,
                    "budget_dropped": dropped, "scope_dropped": 0, "objects_unseated": [],
                    "floor": config["abstention.floor"], "floor_dropped": 0, "best_under_floor": None,
                })
                self.assertEqual(result.support_level, level)
                self.assertEqual(json.loads(json.dumps(result.counts)), result.counts)

    def test_budget_passes_over_a_protected_pin_and_drops_a_lower_pin_before_a_stronger_score_hit(self) -> None:
        best = entry("fixture-score", 1, 0.9)
        protected = entry("fixture-protected", 2, 0.4, pinned=True)
        lower = entry("fixture-lower-pin", 3, 0.2, pinned=True)
        entries = [best, protected, lower]
        passages = documents(entries)
        budget = passages[best.chunk_id].token_count + passages[protected.chunk_id].token_count
        config = config_for({"context_budget_tokens": budget}, stage_scored=True)

        result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)
        self.assertEqual([hit.chunk_id for hit in result.hits], [protected.chunk_id, best.chunk_id])
        self.assertEqual(result.counts["budget_dropped"], 1)

        config["context_budget_tokens"] = passages[protected.chunk_id].token_count
        result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)
        self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [(1, protected.chunk_id)])
        self.assertEqual(result.counts["pinned"], 1)
        self.assertEqual(result.counts["objects_unseated"], [])

    def test_budget_protects_each_reporter_cites_own_held_pin(self) -> None:
        shared = entry("fixture-first-cites-second-held", 1, 0.95, pinned=True, tier="scotus")
        first_held = entry("fixture-first-held", 2, 0.2, pinned=True)
        second_citing = replace(entry("fixture-second-citing", 3, 0.8, pinned=True), object=1)
        second_held = replace(entry("fixture-second-held", 4, 0.1, pinned=True), object=1)
        entries = [shared, first_held, second_citing, second_held]
        passages = documents(entries)
        budget = passages[first_held.chunk_id].token_count + passages[second_held.chunk_id].token_count
        config = config_for({"context_budget_tokens": budget}, stage_scored=True)
        found = found_pins(entries)
        found[1].add(shared.chunk_id)

        result = choose(entries, passages, config, {
            0: {first_held.chunk_id}, 1: {shared.chunk_id, second_held.chunk_id},
        }, found, stage_scored=True)

        self.assertEqual([(hit.number, hit.chunk_id, hit.object) for hit in result.hits], [
            (1, first_held.chunk_id, 0), (2, shared.chunk_id, 0),
        ])
        self.assertEqual(result.counts["object_seats"], {0: 2, 1: 1})
        self.assertEqual(result.counts["pinned"], 2)
        self.assertEqual(result.counts["budget_dropped"], 2)
        self.assertEqual(result.counts["objects_unseated"], [])

    def test_budget_protects_by_raw_score_pool_rank_and_chunk_id_or_by_pool_order_with_the_stage_off(self) -> None:
        first = entry("fixture-first", 1, 0.4, pinned=True, tier="scotus")
        better_weighted = entry("fixture-b", 2, 0.8, pinned=True, tier="scotus")
        best_pin = entry("fixture-a", 2, 0.8, pinned=True)
        later = entry("fixture-later", 3, 0.8, pinned=True, tier="scotus")
        entries = [first, better_weighted, best_pin, later]
        passages = documents(entries)
        budget = passages[first.chunk_id].token_count
        held = {0: {"fixture-uncandidated-held-chunk"}}
        for scored, expected in ((True, best_pin), (False, first)):
            with self.subTest(scored=scored):
                config = config_for({"context_budget_tokens": budget}, stage_scored=scored)
                candidates = entries if scored else [replace(item, stage2_score=None) for item in entries]
                result = choose(candidates, passages, config, held, found_pins(candidates), stage_scored=scored)
                self.assertEqual([(hit.number, hit.chunk_id) for hit in result.hits], [(1, expected.chunk_id)])
                self.assertEqual(result.counts["objects_unseated"], [])

    def test_budget_keeps_both_references_seated_when_only_their_shared_passage_survives(self) -> None:
        exclusive = entry("fixture-first-object-held", 1, 0.2, pinned=True)
        shared = entry("fixture-both-objects", 2, 0.9, pinned=True)
        entries = [exclusive, shared]
        passages = documents(entries)
        held = {0: {exclusive.chunk_id}}
        found = {0: {exclusive.chunk_id, shared.chunk_id}, 1: {shared.chunk_id}}
        config = config_for({"final_reserved_exact_object": 2}, stage_scored=True)

        before = choose(entries, passages, config, held, found, stage_scored=True)
        self.assertEqual(before.counts["object_seats"], {0: 2, 1: 1})
        self.assertEqual(before.counts["pinned"], 2)

        config["context_budget_tokens"] = passages[shared.chunk_id].token_count
        result = choose(entries, passages, config, held, found, stage_scored=True)

        self.assertEqual([(hit.chunk_id, hit.seat, hit.object) for hit in result.hits], [(shared.chunk_id, "pin", 0)])
        self.assertEqual(result.counts["object_seats"], {0: 1, 1: 1})
        self.assertEqual(result.counts["objects_unseated"], [])
        self.assertEqual(result.counts["budget_dropped"], 1)

    def test_budget_drops_protected_pins_bottom_first_and_names_their_unseated_objects(self) -> None:
        highest = replace(entry("fixture-highest", 1, 0.7, pinned=True, tier="scotus"), object=7)
        middle = replace(entry("fixture-middle", 2, 0.9, pinned=True), object=11)
        lowest = replace(entry("fixture-lowest", 3, 0.5, pinned=True), object=2)
        entries = [highest, middle, lowest]
        passages = documents(entries)
        tokens = passages[highest.chunk_id].token_count
        for budget, expected, unseated in (
            (tokens, [highest.chunk_id], [2, 11]), (tokens - 1, [], [2, 7, 11]),
        ):
            with self.subTest(budget=budget):
                config = config_for({"context_budget_tokens": budget}, stage_scored=True)
                result = choose(entries, passages, config, {}, found_pins(entries), stage_scored=True)
                self.assertEqual([hit.chunk_id for hit in result.hits], expected)
                self.assertEqual(result.counts["objects_unseated"], unseated)
                self.assertEqual(result.counts["size"], len(expected))
                self.assertEqual(result.counts["pinned"], len(expected))
                self.assertEqual(result.counts["tokens"], len(expected) * tokens)
                self.assertEqual(result.counts["budget_dropped"], len(unseated))
                self.assertEqual(result.support_level, "thin" if expected else "none")
