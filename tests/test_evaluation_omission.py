"""The omission definition over fictitious gold and fused-order chunks."""

import ast
import sys
import unittest
from collections.abc import Iterable, Mapping
from dataclasses import fields
from pathlib import Path

from gideon.evaluation import omission, rankmetrics
from gideon.evaluation.omission import Counts
from gideon.evaluation.rankmetrics import Coordinates


def coordinate(start: int, end: int, *, source: str = "fictional/opinion") -> Coordinates:
    return source, "a" * 64, start, end


class Definition(unittest.TestCase):
    def test_imports_and_depth(self) -> None:
        path = Path(omission.__file__)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = tuple(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                if node.module == "gideon.evaluation":
                    names = tuple(f"{node.module}.{alias.name}" for alias in node.names)
                else:
                    names = (node.module or "",)
            elif isinstance(node, ast.Constant) and type(node.value) is int:
                # Counts start at zero, one-based ranks at one, and shares round to six places.
                self.assertIn(node.value, (0, 1, 6), "Use the turn's effective depth.")
                continue
            else:
                continue
            for name in names:
                self.assertTrue(
                    name == rankmetrics.__name__ or name.split(".")[0] in sys.stdlib_module_names,
                    name,
                )

    def test_coordinate_and_document_matches(self) -> None:
        gold = coordinate(0, 10)
        chunk = coordinate(3, 7)
        other_source = coordinate(3, 7, source="fictional/other-opinion")
        other_text = (chunk[0], "b" * 64, chunk[2], chunk[3])
        self.assertTrue(omission.matches_gold(chunk, gold))
        self.assertFalse(omission.matches_gold(other_text, gold))
        self.assertFalse(omission.matches_gold(coordinate(10, 20), gold))
        self.assertTrue(omission.matches_gold(other_text, gold[0]))
        self.assertFalse(omission.matches_gold(other_source, gold[0]))


class OmissionCounts(unittest.TestCase):
    def _assert_invariants(self, counts: Counts) -> None:
        for field in fields(counts):
            value = getattr(counts, field.name)
            self.assertIs(type(value), int)
            self.assertGreaterEqual(value, 0)
        self.assertLessEqual(counts.absent_from_final_set, counts.counted_gold)
        self.assertLessEqual(counts.court_unknown, counts.counted_gold)
        outside_final_set = counts.absent_from_final_set - counts.absent_from_pool
        self.assertEqual(
            counts.outside_final_set_within_depth + counts.outside_final_set_beyond_depth,
            outside_final_set,
        )
        self.assertLessEqual(counts.outside_final_set_under_floor, outside_final_set)

    def _count(
        self, gold: Iterable[omission.GoldEntry], pool: Iterable[tuple[Coordinates, bool]],
        final_set: Iterable[Coordinates], *, depth: int,
        scope_courts: tuple[str, ...] | None = None, courts_by_source: Mapping[str, str] | None = None,
    ) -> Counts:
        counts = omission.count(
            gold, pool, final_set, depth=depth, scope_courts=scope_courts,
            courts_by_source={} if courts_by_source is None else courts_by_source,
        )
        self._assert_invariants(counts)
        if scope_courts is None:
            self.assertEqual((counts.out_of_scope, counts.court_unknown), (0, 0))
        return counts

    def test_each_placement_and_all_placements_at_depth_edges(self) -> None:
        final, within, beyond, absent = (coordinate(start, start + 10) for start in range(0, 40, 10))
        pool = ((final, False), (within, False), (beyond, False))
        depth = 2
        fixtures = (
            (final, Counts(counted_gold=1)),
            (within, Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1)),
            (beyond, Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_beyond_depth=1)),
            (absent, Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1)),
        )
        for entry, expected in fixtures:
            with self.subTest(entry=entry):
                self.assertEqual(self._count((entry,), pool, (final,), depth=depth), expected)

        counts = self._count((final, within, beyond, absent), iter(pool), iter((final,)), depth=depth)
        self.assertEqual(counts, Counts(
            counted_gold=4, absent_from_pool=1, absent_from_final_set=3,
            outside_final_set_within_depth=1, outside_final_set_beyond_depth=1,
        ))
        self.assertEqual(omission.shares(counts), (1 / 4, 3 / 4))

    def test_gold_held_only_by_an_appended_amendment_hit_is_found_in_both_sets(self) -> None:
        own = coordinate(0, 10)
        change = coordinate(20, 30)
        self.assertEqual(self._count((change,), ((own, False),), (own,), depth=1),
                         Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1))
        self.assertEqual(self._count((change,), ((own, False), (change, False)), (change, own), depth=1),
                         Counts(counted_gold=1))

    def test_document_level_gold_can_be_met_outside_the_final_set(self) -> None:
        chunk = coordinate(12, 16)
        final = coordinate(12, 16, source="fictional/final-opinion")
        self.assertEqual(
            self._count((chunk[0],), ((chunk, False), (final, False)), (final,), depth=2),
            Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1),
        )

    def test_two_matching_chunks_take_the_least_fused_rank(self) -> None:
        gold = coordinate(0, 20)
        first = coordinate(0, 5)
        second = coordinate(10, 15)
        final = coordinate(20, 30)
        self.assertEqual(
            self._count((gold,), ((final, False), (first, False), (second, False)), (final,), depth=2),
            Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1),
        )

    def test_zero_gold_has_null_shares(self) -> None:
        final = coordinate(0, 10)
        counts = self._count((), ((final, False),), (final,), depth=1)
        row = omission.row_mapping(counts, depth=1, scoped=False, scope_out_of_corpus=False, abstained=False)
        self.assertEqual(counts, Counts())
        self.assertEqual(omission.shares(counts), (None, None))
        self.assertIsNone(row["pool_share"])
        self.assertIsNone(row["final_set_share"])

    def test_scope_excludes_known_outside_gold_and_counts_unknown_courts(self) -> None:
        inside = coordinate(0, 10, source="fictional/inside")
        outside = coordinate(0, 10, source="fictional/outside")
        unknown = coordinate(0, 10, source="fictional/unknown")
        scope = ("fictitious1",)
        counts = self._count(
            (inside, outside[0], unknown), ((inside, False),), (inside,), depth=1,
            scope_courts=scope, courts_by_source={inside[0]: scope[0], outside[0]: "fictitious2"},
        )
        self.assertEqual(counts, Counts(
            counted_gold=2, out_of_scope=1, court_unknown=1, absent_from_pool=1, absent_from_final_set=1,
        ))
        self.assertEqual(omission.shares(counts), (1 / 2, 1 / 2))

    def test_all_gold_out_of_scope_leaves_zero_counted_gold_and_null_shares(self) -> None:
        outside = coordinate(0, 10, source="fictional/outside")
        other_passage = coordinate(10, 20, source=outside[0])
        inside = coordinate(0, 10, source="fictional/inside")
        depth = 1
        counts = self._count(
            (outside, other_passage), ((inside, False),), (inside,), depth=depth,
            scope_courts=("fictitious1",), courts_by_source={outside[0]: "fictitious2"},
        )
        self.assertEqual(counts, Counts(out_of_scope=2))
        self.assertEqual(omission.shares(counts), (None, None))
        row = omission.row_mapping(counts, depth=depth, scoped=True, scope_out_of_corpus=False, abstained=False)
        self.assertEqual((row["counted_gold"], row["pool_share"], row["final_set_share"]), (0, None, None))

    def test_scoped_empty_pool_leaves_in_scope_gold_absent_from_both_sets(self) -> None:
        inside = coordinate(0, 10, source="fictional/inside")
        outside = coordinate(0, 10, source="fictional/outside")
        scope = ("fictitious1",)
        counts = self._count(
            (inside, outside), (), (), depth=1,
            scope_courts=scope, courts_by_source={inside[0]: scope[0], outside[0]: "fictitious2"},
        )
        self.assertEqual(counts, Counts(counted_gold=1, out_of_scope=1, absent_from_pool=1, absent_from_final_set=1))
        self.assertEqual(omission.shares(counts), (1.0, 1.0))

    def test_pooled_shares_weight_by_gold_and_leave_out_abstentions(self) -> None:
        final, cap, absent, tail = (coordinate(start, start + 10) for start in range(0, 40, 10))
        depth = 2
        scope = ("fictitious1",)
        courts = {final[0]: scope[0]}
        answered = self._count((final,), ((final, False),), (final,), depth=depth)
        more_gold = self._count(
            (final, cap, absent), ((final, False), (cap, False)), (final,), depth=depth,
            scope_courts=scope, courts_by_source=courts,
        )
        abstained = self._count(
            (cap, tail, absent), ((cap, True), (final, True), (tail, False)), (), depth=depth,
            scope_courts=scope, courts_by_source=courts,
        )

        self.assertEqual(omission.shares(more_gold), (1 / 3, 2 / 3))
        pooled = omission.sum_counts(iter((answered, more_gold)))
        self._assert_invariants(pooled)
        self.assertEqual(pooled, Counts(
            counted_gold=4, absent_from_pool=1, absent_from_final_set=2,
            outside_final_set_within_depth=1,
        ))
        self.assertEqual(omission.shares(pooled), (1 / 4, 2 / 4))

        self.assertEqual(omission.report_lines((
            omission.CaseCounts("fictional-answered", answered, depth, scoped=False, abstained=False, route=None),
            omission.CaseCounts("fictional-abstained", abstained, depth, scoped=True, abstained=True, route="alpha"),
            omission.CaseCounts("fictional-more-gold", more_gold, depth, scoped=True, abstained=False, route="alpha"),
        ), vocabulary=("alpha", "empty")), (
            f"{omission.DEFINITION_ID} depth {depth}",
            "omission all: counted gold 4, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.250000, final set share 0.500000",
            "omission unscoped: counted gold 1, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.000000, final set share 0.000000",
            "omission scoped: counted gold 3, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.333333, final set share 0.666667",
            omission.pooled_line("route alpha", [more_gold]),
            omission.pooled_line("route empty", []),
            omission.pooled_line("route no-route", [answered]),
            "omission abstained 1: counted gold 3, absent from pool 1, within depth 1, "
            "beyond depth 1, under the floor 1, ids fictional-abstained",
            "omission route turns: alpha answered 1 abstained 1, empty answered 0 abstained 0, "
            "no-route answered 1 abstained 0",
        ))

    def test_routes_partition_all_eight_counts_and_pool_their_own_gold(self) -> None:
        first = Counts(counted_gold=1, out_of_scope=1, absent_from_pool=1, absent_from_final_set=1)
        second = Counts(counted_gold=3, court_unknown=1, absent_from_final_set=2,
                        outside_final_set_within_depth=1, outside_final_set_beyond_depth=1,
                        outside_final_set_under_floor=1)
        third = Counts(counted_gold=2)
        cases = (
            omission.CaseCounts("one", first, 1, True, False, "beta"),
            omission.CaseCounts("two", second, 1, True, False, "alpha"),
            omission.CaseCounts("three", third, 1, False, False, None),
            omission.CaseCounts("four", third, 1, False, False, "beta"),
            omission.CaseCounts("stopped", first, 1, True, True, "alpha"),
        )
        lines = omission.report_lines(iter(cases), vocabulary=("beta", "alpha"))
        self.assertEqual(lines[4:7], (
            omission.pooled_line("route beta", [first, third]),
            omission.pooled_line("route alpha", [second]),
            omission.pooled_line("route no-route", [third]),
        ))
        self.assertEqual(lines[-1], "omission route turns: beta answered 2 abstained 0, "
                         "alpha answered 1 abstained 1, no-route answered 1 abstained 0")

        def tallies(line: str) -> list[int]:
            return [int(item.split()[-1]) for item in line.split(", ")[:len(fields(Counts))]]

        self.assertEqual([sum(column) for column in zip(*map(tallies, lines[4:7]), strict=True)], tallies(lines[1]))

    def test_foreign_route_refused_even_on_abstention(self) -> None:
        for abstained in (False, True):
            case = omission.CaseCounts("fictional", Counts(), 1, False, abstained, "foreign")
            with self.subTest(abstained=abstained), self.assertRaises(ValueError):
                omission.report_lines([case], vocabulary=("alpha",))

    def test_abstention_with_only_an_unscored_tail_match(self) -> None:
        scored = coordinate(0, 10)
        tail = coordinate(10, 20)
        self.assertEqual(
            self._count((tail,), ((scored, True), (tail, False)), (), depth=1),
            Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_beyond_depth=1),
        )

    def test_abstention_with_scored_pins_dropped_by_the_budget(self) -> None:
        first_pin = coordinate(0, 10)
        second_pin = coordinate(10, 20)
        self.assertEqual(
            self._count((first_pin, second_pin), ((first_pin, False), (second_pin, False)), (), depth=2),
            Counts(counted_gold=2, absent_from_final_set=2, outside_final_set_within_depth=2),
        )

    def test_floor_counts_gold_separately_from_the_cap(self) -> None:
        final, capped, below = (coordinate(start, start + 10) for start in range(0, 30, 10))
        floor_match_for_final = coordinate(1, 3)
        second_floor_match = coordinate(21, 23)
        pool = (
            (final, False), (capped, False), (floor_match_for_final, True),
            (below, True), (second_floor_match, True),
        )
        self.assertEqual(
            self._count((final, capped, below), pool, (final,), depth=len(pool)),
            Counts(
                counted_gold=3, absent_from_final_set=2,
                outside_final_set_within_depth=2, outside_final_set_under_floor=1,
            ),
        )

    def test_effective_depth_can_put_rank_fifty_within_depth(self) -> None:
        gold = coordinate(0, 10)
        other_chunks = tuple(coordinate(rank, rank + 1, source="fictional/filler") for rank in range(49))
        pool = tuple((chunk, False) for chunk in other_chunks) + ((gold, False),)
        self.assertEqual(
            self._count((gold,), pool, other_chunks[:1], depth=60),
            Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1),
        )

    def test_unscoped_row_ignores_court_mapping_and_rounds_shares(self) -> None:
        final, within, absent = (coordinate(start, start + 10) for start in range(0, 30, 10))
        gold = final, within, absent
        pool = ((final, False), (within, True))
        depth = 2
        counts = self._count(gold, pool, (final,), depth=depth)
        with_court = self._count(
            gold, pool, (final,), depth=depth, courts_by_source={final[0]: "fictional-court"},
        )
        row = omission.row_mapping(counts, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False)
        self.assertEqual(row, omission.row_mapping(
            with_court, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False,
        ))
        expected = {
            "definition": "omission@1",
            "depth": depth,
            "counted_gold": 3,
            "out_of_scope": 0,
            "court_unknown": 0,
            "absent_from_pool": 1,
            "absent_from_final_set": 2,
            "outside_final_set_within_depth": 1,
            "outside_final_set_beyond_depth": 0,
            "outside_final_set_under_floor": 1,
            "pool_share": 0.333333,
            "final_set_share": 0.666667,
            "scoped": False,
            "scope_out_of_corpus": False,
            "abstained": False,
        }
        self.assertEqual(row, expected)
        self.assertEqual(tuple(row), tuple(expected))
