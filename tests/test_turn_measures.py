"""Turn observation rules and their Prometheus exposition bytes."""

import ast
import re
import sys
import unittest
from collections.abc import Sequence
from importlib.util import resolve_name
from itertools import pairwise, product
from pathlib import Path
from typing import get_args

from gideon.guardrail import writer
from gideon.turn import auditlog, denial, events, measures, turnaudit, turnlog
from gideon.turn.rerank import Gate
from gideon.turn.states import State
from gideon.worker.metrics import CONTENT_TYPE
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
SPEC = Path(".scratch/greenfield-spec/spec.md")


def _expected_histogram_samples(
    metric: str, edges: tuple[float, ...], values: Sequence[float], labels: tuple[str, ...] = (),
) -> list[str]:
    lines = []
    for edge in (*sorted(set(edges)), float("inf")):
        bound = "+Inf" if edge == float("inf") else repr(float(edge))
        bucket_labels = ",".join((*labels, f'le="{bound}"'))
        lines.append(f"{metric}_bucket{{{bucket_labels}}} {sum(value <= edge for value in values)}")
    series_labels = "{" + ",".join(labels) + "}" if labels else ""
    lines.extend((
        f"{metric}_sum{series_labels} {sum(values, 0.0)!r}",
        f"{metric}_count{series_labels} {len(values)}",
    ))
    return lines


def _expected_scrape(
    gate: Gate, readings: dict[tuple[str, str], list[float]], turns: dict[tuple[str, str, str], int],
    *, audit_counts: dict[tuple[str, str], int] | None = None, loop_lag: tuple[float, ...] = (),
) -> bytes:
    lines: list[str] = []
    for metric, help_text, tag, edges, kind, value in (
        (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_HELP, "M1", measures.RETRIEVAL_BUCKETS, "histogram", None),
        (measures.THROUGH_RERANK_METRIC, measures.THROUGH_RERANK_HELP, "M2", measures.THROUGH_RERANK_BUCKETS, "histogram", None),
        (measures.RERANK_IN_FLIGHT_METRIC, measures.RERANK_IN_FLIGHT_HELP, "M3", (), "gauge", gate.in_flight),
        (measures.RERANK_WAITING_METRIC, measures.RERANK_WAITING_HELP, "M3", (), "gauge", gate.waiters),
        (measures.RERANK_QUEUE_TIMEOUTS_METRIC, measures.RERANK_QUEUE_TIMEOUTS_HELP, "M3", (), "counter", gate.timeouts),
        (measures.FIRST_PARAGRAPH_METRIC, measures.FIRST_PARAGRAPH_HELP, "M4", measures.ANSWER_BUCKETS, "histogram", None),
        (measures.COMPLETE_METRIC, measures.COMPLETE_HELP, "M5", measures.ANSWER_BUCKETS, "histogram", None),
    ):
        if not help_text.startswith(f"{tag} "):
            raise AssertionError(f"{metric} help must start with {tag}")
        lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} {kind}"))
        if kind == "histogram":
            for source in writer.SOURCE_VOCABULARY:
                values = readings.get((metric, source), [])
                lines.extend(_expected_histogram_samples(metric, edges, values, (f'source="{source}"',)))
        else:
            lines.append(f"{metric} {value}")

    metric = measures.TURNS_METRIC
    lines.extend((f"# HELP {metric} {measures.TURNS_HELP}", f"# TYPE {metric} counter"))
    for source, outcome in product(writer.SOURCE_VOCABULARY, get_args(turnlog.Outcome)):
        for state in tuple(State) if outcome == "failed" else ("",):
            count = turns.get((source, outcome, state), 0)
            lines.append(f'{metric}{{source="{source}",outcome="{outcome}",state="{state}"}} {count}')

    metric = measures.AUDIT_ROWS_UNCONFIRMED_METRIC
    lines.extend((f"# HELP {metric} {measures.AUDIT_ROWS_UNCONFIRMED_HELP}", f"# TYPE {metric} counter"))
    counts = audit_counts or {}
    for kind, outcome in measures.AUDIT_UNCONFIRMED_PAIRS:
        lines.append(f'{metric}{{kind="{kind}",outcome="{outcome}"}} {counts.get((kind, outcome), 0)}')
    metric = measures.LOOP_LAG_METRIC
    lines.extend((f"# HELP {metric} {measures.LOOP_LAG_HELP}", f"# TYPE {metric} histogram"))
    lines.extend(_expected_histogram_samples(metric, measures.LOOP_LAG_BUCKETS, loop_lag))
    return "\n".join([*lines, ""]).encode()


class TurnMeasuresTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = Gate(2)
        self.collector = measures.TurnMeasures()

    def test_fresh_exposition_contains_the_whole_series_set_at_zero(self) -> None:
        self.assertEqual(measures.CONTENT_TYPE, CONTENT_TYPE)
        body = measures.format_metrics(self.collector, self.gate).encode()
        self.assertEqual(body, _expected_scrape(self.gate, {}, {}))

    def test_exposition_is_cumulative_and_reads_the_live_gate(self) -> None:
        eval_source = writer.EVAL_SOURCE
        user_source = writer.USER_SOURCE
        # Fictitious observations include zero, an exact edge, and overflow into +Inf.
        for milliseconds in (0, 250, 12_125):
            measures.observe_turn(
                self.collector, eval_source, "reply", None, {"retrieval": milliseconds}, None, generator_reached=False,
            )
        measures.observe_turn(
            self.collector, user_source, "complete", None, {"first_text": 1234.567, "total": 3500}, 725,
            generator_reached=True,
        )
        measures.observe_turn(self.collector, user_source, "complete", None, {"total": 750}, None, generator_reached=False)
        measures.observe_turn(
            self.collector, user_source, "unverified", None, {"total": 4500}, None, generator_reached=True,
        )
        measures.observe_turn(
            self.collector, eval_source, "failed", State.RERANK_QUEUE_TIMEOUT, {"retrieval": 500}, None, generator_reached=False,
        )
        self.gate.in_flight = 2
        self.gate.waiters = 3
        self.gate.timeouts = 1

        readings = {
            (measures.RETRIEVAL_METRIC, eval_source): [0.0, 0.25, 12.125, 0.5],
            (measures.THROUGH_RERANK_METRIC, user_source): [0.725],
            (measures.FIRST_PARAGRAPH_METRIC, user_source): [1.234567],
            (measures.COMPLETE_METRIC, user_source): [3.5, 4.5],
        }
        turns = {
            (eval_source, "reply", ""): 3,
            (eval_source, "failed", State.RERANK_QUEUE_TIMEOUT.value): 1,
            (user_source, "complete", ""): 2,
            (user_source, "unverified", ""): 1,
        }
        body = measures.format_metrics(self.collector, self.gate).encode()
        self.assertEqual(body, _expected_scrape(self.gate, readings, turns))

    def test_every_unconfirmed_audit_pair_counts_cumulatively(self) -> None:
        """The audit counter keeps each pair's count across scrapes."""
        pairs = measures.AUDIT_UNCONFIRMED_PAIRS
        counts: dict[tuple[str, str], int] = {}
        for pair in (*pairs, pairs[0]):
            with self.subTest(pair=pair, previous_count=counts.get(pair, 0)):
                measures.count_unconfirmed_audit_row(self.collector, *pair)
                counts[pair] = counts.get(pair, 0) + 1
                self.assertEqual(
                    measures.format_metrics(self.collector, self.gate).encode(),
                    _expected_scrape(self.gate, {}, {}, audit_counts=counts),
                )

    def test_loop_lag_counts_only_finite_nonnegative_numbers(self) -> None:
        edge = measures.LOOP_LAG_BUCKETS[-1]
        readings = (0, edge, edge + 0.25)
        for seconds in readings:
            measures.observe_loop_lag(self.collector, seconds)
        expected = _expected_scrape(self.gate, {}, {}, loop_lag=readings)
        self.assertEqual(measures.format_metrics(self.collector, self.gate).encode(), expected)
        for value in (None, "0.25", False, True, -3, -5e-324, float("nan"), float("inf"), float("-inf"), 10**400):
            with self.subTest(value=value):
                measures.observe_loop_lag(self.collector, value)
                self.assertEqual(measures.format_metrics(self.collector, self.gate).encode(), expected)

    def test_every_outcome_with_and_without_each_figure_and_generation(self) -> None:
        source = writer.EVAL_SOURCE
        terminal_outcomes = tuple(word for word in get_args(events.EndWord) if word != "abstained")
        for outcome, present, generator_reached in product(
            get_args(turnlog.Outcome), product((False, True), repeat=4), (False, True),
        ):
            with self.subTest(outcome=outcome, figures_present=present, generator_reached=generator_reached):
                retrieval, rerank, first_text, total = present
                collector = measures.TurnMeasures()
                timings = {
                    key: 1500
                    for key, reached in (("retrieval", retrieval), ("first_text", first_text), ("total", total))
                    if reached
                }
                measures.observe_turn(
                    collector, source, outcome, State.INTERNAL_ERROR, timings, 1500 if rerank else None,
                    generator_reached=generator_reached,
                )
                readings = {
                    (metric, source): [1.5]
                    for metric, observed in (
                        (measures.RETRIEVAL_METRIC, retrieval),
                        (measures.THROUGH_RERANK_METRIC, rerank),
                        (measures.FIRST_PARAGRAPH_METRIC, first_text),
                        (measures.COMPLETE_METRIC, generator_reached and total and outcome in terminal_outcomes),
                    )
                    if observed
                }
                state = State.INTERNAL_ERROR.value if outcome == "failed" else ""
                self.assertEqual(
                    measures.format_metrics(collector, self.gate).encode(),
                    _expected_scrape(self.gate, readings, {(source, outcome, state): 1}),
                )

    def test_bad_timings_are_skipped_without_losing_the_turn_count(self) -> None:
        source = writer.EVAL_SOURCE
        for value in (None, "fictitious-timing", "1750", True, -3, -5e-324, float("nan"), float("inf"), 10**400):
            with self.subTest(value=value):
                collector = measures.TurnMeasures()
                timings = dict.fromkeys(("retrieval", "first_text", "total"), value)
                measures.observe_turn(collector, source, "complete", None, timings, value, generator_reached=True)
                self.assertEqual(
                    measures.format_metrics(collector, self.gate).encode(),
                    _expected_scrape(self.gate, {}, {(source, "complete", ""): 1}),
                )

    def test_values_outside_the_vocabularies_add_no_series(self) -> None:
        sentinel = 'fictitious-private-label\n"'
        source = writer.EVAL_SOURCE
        measures.observe_turn(self.collector, sentinel, "complete", None, {"retrieval": 1700}, 2100, generator_reached=True)
        measures.observe_turn(self.collector, source, sentinel, None, {}, None, generator_reached=False)
        measures.observe_turn(self.collector, source, "failed", sentinel, {}, None, generator_reached=False)
        measures.observe_turn(self.collector, source, "failed", None, {}, None, generator_reached=False)
        measures.observe_turn(self.collector, source, "reply", sentinel, {sentinel: 2300}, sentinel, generator_reached=False)
        kind, outcome = measures.AUDIT_UNCONFIRMED_PAIRS[0]
        measures.count_unconfirmed_audit_row(self.collector, sentinel, outcome)
        measures.count_unconfirmed_audit_row(self.collector, kind, sentinel)
        measures.count_unconfirmed_audit_row(self.collector, denial.DENIAL_KIND, "not_built")
        body = measures.format_metrics(self.collector, self.gate)
        self.assertNotIn(sentinel, body)
        self.assertNotIn(sentinel, repr(self.collector))
        self.assertEqual(body.encode(), _expected_scrape(self.gate, {}, {(source, "reply", ""): 1}))

    def test_vocabulary_copies_match_their_owners(self) -> None:
        self.assertEqual(measures.SOURCE_VOCABULARY, writer.SOURCE_VOCABULARY)
        self.assertEqual(measures.OUTCOME_VOCABULARY, get_args(turnlog.Outcome))
        pairs = measures.AUDIT_UNCONFIRMED_PAIRS
        writer_outcomes = set(get_args(auditlog.Outcome.__value__)) - {"kept"}
        self.assertEqual({kind for kind, _ in pairs}, {turnaudit.TURN_KIND, denial.DENIAL_KIND})
        self.assertCountEqual([outcome for kind, outcome in pairs if kind == denial.DENIAL_KIND], writer_outcomes)
        self.assertCountEqual(
            [outcome for kind, outcome in pairs if kind == turnaudit.TURN_KIND],
            writer_outcomes | {"not_built"},
        )

    @unittest.skipIf(absent_from_export(SPEC, ROOT), "The build spec is omitted from the public export.")
    def test_buckets_include_the_appendix_b_bounds(self) -> None:
        _, _, appendix = (ROOT / SPEC).read_text(encoding="utf-8").partition("\n## Appendix B ")
        register = appendix.split("\n## ", 1)[0]
        bounds = dict(re.findall(r"^\| (M[1245]) \| [^|\n]*≤ ([\d.]+) s\b", register, re.MULTILINE))
        self.assertIn(float(bounds["M1"]), measures.RETRIEVAL_BUCKETS)
        self.assertIn(float(bounds["M2"]), measures.THROUGH_RERANK_BUCKETS)
        self.assertIn(float(bounds["M4"]), measures.ANSWER_BUCKETS)
        self.assertIn(float(bounds["M5"]), measures.ANSWER_BUCKETS)

    def test_answer_buckets_are_strictly_increasing_and_include_m4_and_m5_targets(self) -> None:
        self.assertTrue(all(lower < upper for lower, upper in pairwise(measures.ANSWER_BUCKETS)))
        self.assertIn(120.0, measures.ANSWER_BUCKETS)
        self.assertIn(300.0, measures.ANSWER_BUCKETS)

    def test_loop_lag_buckets_are_strictly_increasing_and_include_the_deadlines(self) -> None:
        from gideon.turn import canonical, generation, objects, opinions, risk

        edges = measures.LOOP_LAG_BUCKETS
        self.assertTrue(all(lower < upper for lower, upper in pairwise(edges)))
        self.assertLessEqual({
            generation.RECORD_TIMEOUT_SECONDS, opinions.OPINIONS_TIMEOUT_SECONDS, canonical.CANONICAL_TIMEOUT_SECONDS,
            risk.RISK_TIMEOUT_SECONDS, auditlog.WRITE_TIMEOUT_SECONDS, objects.EXTRACTION_TIMEOUT_SECONDS,
        }, set(edges))

    def test_imports_are_standard_library_and_turn_states(self) -> None:
        tree = ast.parse((ROOT / "gideon/turn/measures.py").read_text(encoding="utf-8"))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                name = "." * node.level + (node.module or "")
                imports.add(resolve_name(name, "gideon.turn"))
        internal = {name for name in imports if name.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(internal, {"gideon.turn.states"})
