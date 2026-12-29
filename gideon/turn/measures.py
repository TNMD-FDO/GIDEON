"""Collect research turn and API event-loop measures for Prometheus.

Turn observers, the lag probe, and scrapes access the collector synchronously
on the single uvicorn process's event loop, so the collector needs no lock.
Each process has its own counts.
"""

from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import accumulate
from math import isfinite
from typing import Final, Protocol

from .states import State

CONTENT_TYPE: Final = "text/plain; version=0.0.4; charset=utf-8"

# Copies of guardrail.writer.SOURCE_VOCABULARY and turnlog.Outcome.
SOURCE_VOCABULARY: Final = ("user", "eval")
OUTCOME_VOCABULARY: Final = ("reply", "complete", "truncated", "tripped", "abstained", "unverified", "failed", "disconnected")

# Kinds copy turnaudit.TURN_KIND and denial.DENIAL_KIND.
# Outcomes copy endpoint's not_built and auditlog.Outcome's not_kept and unknown.
AUDIT_UNCONFIRMED_PAIRS: Final = (
    ("research_turn", "not_built"),
    ("research_turn", "not_kept"),
    ("research_turn", "unknown"),
    ("conflicts_wall_denial", "not_kept"),
    ("conflicts_wall_denial", "unknown"),
)

RETRIEVAL_METRIC: Final = "gideon_turn_retrieval_seconds"
THROUGH_RERANK_METRIC: Final = "gideon_turn_through_rerank_seconds"
RERANK_IN_FLIGHT_METRIC: Final = "gideon_turn_rerank_in_flight"
RERANK_WAITING_METRIC: Final = "gideon_turn_rerank_waiting"
RERANK_QUEUE_TIMEOUTS_METRIC: Final = "gideon_turn_rerank_queue_timeouts_total"
FIRST_PARAGRAPH_METRIC: Final = "gideon_turn_first_paragraph_seconds"
COMPLETE_METRIC: Final = "gideon_turn_complete_seconds"
TURNS_METRIC: Final = "gideon_turn_turns_total"
AUDIT_ROWS_UNCONFIRMED_METRIC: Final = "gideon_turn_audit_rows_unconfirmed_total"
LOOP_LAG_METRIC: Final = "gideon_api_loop_lag_seconds"

RETRIEVAL_HELP: Final = "M1 Retrieval latency for stores and fusion in seconds."
THROUGH_RERANK_HELP: Final = "M2 Retrieval service latency through rerank in seconds."
RERANK_IN_FLIGHT_HELP: Final = "M3 Rerank seats in use."
RERANK_WAITING_HELP: Final = "M3 Turns waiting for a rerank seat."
RERANK_QUEUE_TIMEOUTS_HELP: Final = "M3 Turns that timed out waiting for a rerank seat."
FIRST_PARAGRAPH_HELP: Final = "M4 Time to the first paragraph in seconds."
COMPLETE_HELP: Final = "M5 Time to the end of a generated answer in seconds."
TURNS_HELP: Final = "Turns observed by source, outcome, and failure state."
AUDIT_ROWS_UNCONFIRMED_HELP: Final = "Audit rows not confirmed kept, by kind and outcome."
LOOP_LAG_HELP: Final = "Delay past the API event loop's scheduled wake-up in seconds."

# M1 and M2 include their bounds. Other edges are exempt: histogram resolution.
RETRIEVAL_BUCKETS: Final = (0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 5.0, 10.0)
THROUGH_RERANK_BUCKETS: Final = (0.25, 0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0, 20.0, 30.0)
# The M4 target of 120 s and the M5 target of 300 s are bounds.
# Other edges, including 240 s, are exempt: histogram resolution.
ANSWER_BUCKETS: Final = (1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 45.0, 60.0, 90.0, 120.0, 180.0, 240.0, 300.0, 600.0)
# Includes the read deadlines. Other edges are exempt: histogram resolution.
LOOP_LAG_BUCKETS: Final = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0)

_HISTOGRAMS: Final[dict[str, tuple[str, tuple[float, ...]]]] = {
    RETRIEVAL_METRIC: (RETRIEVAL_HELP, RETRIEVAL_BUCKETS),
    THROUGH_RERANK_METRIC: (THROUGH_RERANK_HELP, THROUGH_RERANK_BUCKETS),
    FIRST_PARAGRAPH_METRIC: (FIRST_PARAGRAPH_HELP, ANSWER_BUCKETS),
    COMPLETE_METRIC: (COMPLETE_HELP, ANSWER_BUCKETS),
}


class _GateMetrics(Protocol):
    in_flight: int
    waiters: int
    timeouts: int


@dataclass(slots=True)
class _Histogram:
    buckets: list[int]
    total: float = 0.0

    def observe(self, edges: tuple[float, ...], seconds: float) -> None:
        self.buckets[bisect_left(edges, seconds)] += 1
        self.total += seconds


class TurnMeasures:
    """Keep the service's counts and sums for turns and event-loop lag."""

    def __init__(self) -> None:
        self._histograms = {
            (metric, source): _Histogram([0] * (len(edges) + 1))
            for metric, (_, edges) in _HISTOGRAMS.items()
            for source in SOURCE_VOCABULARY
        }
        failed_states = tuple(state.value for state in State)
        self._turns = {
            (source, outcome, state): 0
            for source in SOURCE_VOCABULARY
            for outcome in OUTCOME_VOCABULARY
            for state in (failed_states if outcome == "failed" else ("",))
        }
        self._audit_rows_unconfirmed = dict.fromkeys(AUDIT_UNCONFIRMED_PAIRS, 0)
        self._loop_lag = _Histogram([0] * (len(LOOP_LAG_BUCKETS) + 1))


def _nonnegative_seconds(value: object, divisor: int) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    try:
        seconds = value / divisor
    except OverflowError:
        return None
    return seconds if isfinite(seconds) else None


def observe_turn(
    measures: TurnMeasures,
    source: object,
    outcome: object,
    failure_state: object,
    timings_ms: Mapping[str, object],
    through_rerank_ms: object,
    *,
    generator_reached: bool,
) -> None:
    """Count an admitted turn and record the figures for the stages it reached."""

    if not isinstance(source, str) or source not in SOURCE_VOCABULARY:
        return

    state = failure_state if outcome == "failed" else ""
    if isinstance(outcome, str) and isinstance(state, str):
        turn = (source, outcome, state)
        if turn in measures._turns:
            measures._turns[turn] += 1

    complete_ms = (
        timings_ms.get("total") if generator_reached and outcome in ("complete", "truncated", "tripped", "unverified") else None
    )
    for metric, milliseconds in (
        (RETRIEVAL_METRIC, timings_ms.get("retrieval")),
        (THROUGH_RERANK_METRIC, through_rerank_ms),
        (FIRST_PARAGRAPH_METRIC, timings_ms.get("first_text")),
        (COMPLETE_METRIC, complete_ms),
    ):
        seconds = _nonnegative_seconds(milliseconds, 1000)
        if seconds is not None:
            _, edges = _HISTOGRAMS[metric]
            measures._histograms[metric, source].observe(edges, seconds)


def observe_loop_lag(measures: TurnMeasures, seconds: object) -> None:
    """Record a finite, non-negative delay in seconds."""

    lag = _nonnegative_seconds(seconds, 1)
    if lag is not None:
        measures._loop_lag.observe(LOOP_LAG_BUCKETS, lag)


def count_unconfirmed_audit_row(measures: TurnMeasures | None, kind: object, outcome: object) -> None:
    """Count an unconfirmed audit row for a supported kind and outcome."""

    if measures is None or not isinstance(kind, str) or not isinstance(outcome, str):
        return
    pair = (kind, outcome)
    if pair in measures._audit_rows_unconfirmed:
        measures._audit_rows_unconfirmed[pair] += 1


def _format_histogram_samples(
    lines: list[str], metric: str, edges: tuple[float, ...], histogram: _Histogram, labels: str = "",
) -> None:
    bucket_labels = f"{labels}," if labels else ""
    series_labels = f"{{{labels}}}" if labels else ""
    for edge, count in zip((*edges, "+Inf"), accumulate(histogram.buckets), strict=True):
        lines.append(f'{metric}_bucket{{{bucket_labels}le="{edge}"}} {count}')
    lines.extend((
        f"{metric}_sum{series_labels} {histogram.total!r}",
        f"{metric}_count{series_labels} {sum(histogram.buckets)}",
    ))


def _format_histogram(lines: list[str], measures: TurnMeasures, metric: str) -> None:
    help_text, edges = _HISTOGRAMS[metric]
    lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} histogram"))
    for source in SOURCE_VOCABULARY:
        _format_histogram_samples(lines, metric, edges, measures._histograms[metric, source], f'source="{source}"')


def format_metrics(measures: TurnMeasures, gate: _GateMetrics) -> str:
    """Format the turn collector and the live gate as Prometheus text."""

    lines: list[str] = []
    _format_histogram(lines, measures, RETRIEVAL_METRIC)
    _format_histogram(lines, measures, THROUGH_RERANK_METRIC)
    for metric, help_text, metric_type, value in (
        (RERANK_IN_FLIGHT_METRIC, RERANK_IN_FLIGHT_HELP, "gauge", gate.in_flight),
        (RERANK_WAITING_METRIC, RERANK_WAITING_HELP, "gauge", gate.waiters),
        (RERANK_QUEUE_TIMEOUTS_METRIC, RERANK_QUEUE_TIMEOUTS_HELP, "counter", gate.timeouts),
    ):
        lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} {metric_type}", f"{metric} {value}"))
    _format_histogram(lines, measures, FIRST_PARAGRAPH_METRIC)
    _format_histogram(lines, measures, COMPLETE_METRIC)
    lines.extend((f"# HELP {TURNS_METRIC} {TURNS_HELP}", f"# TYPE {TURNS_METRIC} counter"))
    for (source, outcome, state), count in measures._turns.items():
        lines.append(f'{TURNS_METRIC}{{source="{source}",outcome="{outcome}",state="{state}"}} {count}')
    lines.extend((
        f"# HELP {AUDIT_ROWS_UNCONFIRMED_METRIC} {AUDIT_ROWS_UNCONFIRMED_HELP}",
        f"# TYPE {AUDIT_ROWS_UNCONFIRMED_METRIC} counter",
    ))
    for (kind, outcome), count in measures._audit_rows_unconfirmed.items():
        lines.append(f'{AUDIT_ROWS_UNCONFIRMED_METRIC}{{kind="{kind}",outcome="{outcome}"}} {count}')
    lines.extend((f"# HELP {LOOP_LAG_METRIC} {LOOP_LAG_HELP}", f"# TYPE {LOOP_LAG_METRIC} histogram"))
    _format_histogram_samples(lines, LOOP_LAG_METRIC, LOOP_LAG_BUCKETS, measures._loop_lag)
    return "\n".join(lines) + "\n"
