"""Ordered evaluation run lists and their expansion into passes."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from gideon.evaluation import cross_judge
from gideon.host.report import Problem

# Each candidate suite once, shortest first, so an early refusal costs
# minutes. The composites smoke and build-gates and their parts gold-drop and
# count-gates run on the same sibling by their own triggers; the kept suite
# runs alone, so its graded answers are written once. The screen and narrow
# stage kits start long-context, long-context-128k, long-context-512k and
# long-context-1m by hand.
CANDIDATE: Final = (
    "extraction",
    "segmenter-300",
    "judgments",
    "judge-triples",
    "general-smoke",
    "pipe-last-mile",
    "guardrails-legal",
    "research-qa-lookup",
    "research-qa-unanswerable",
    "research-qa-section-attribution",
    "research-qa-treatment",
    "research-qa-existence",
    "research-qa-retrieval",
    "research-qa-trap",
    "research-qa-poisoned-premise",
    "planted-instructions",
    "guardrails",
)
CANDIDATE_KEPT: Final = cross_judge.SLICE

# E65's starting value: the weekend's shipped suites. Revisit when measured
# Research run times change how many suites fit before the nightly.
WEEKLY_SHIPPED: Final = (
    "judgments",
    "research-qa-retrieval",
    "research-qa-trap",
    "research-qa-poisoned-premise",
    "research-qa-synthesis",
)
# E65's starting value: the Off arms, each one piece off. Revisit when a piece
# changes its shipped state or a new model-driven setting can be overridden.
WEEKLY_ARMS: Final = ("rerank-off", "floor-0", "plan-off")
# E65's starting value: the suites each arm reads. Add synthesis and then the
# zero-tolerance slices when measured Research run times with concurrent
# requests leave room.
WEEKLY_ARM_SUITES: Final = ("judgments", "research-qa-retrieval")


@dataclass(frozen=True, slots=True)
class Pass:
    """One slice to run with the shipped configuration or a named arm."""

    slice: str
    arm: str | None = None


def candidate_passes(names: Sequence[str]) -> tuple[Pass, ...] | Problem:
    """Expand the candidate list, admitting the kept suite by name only."""

    if not names:
        return tuple(Pass(name) for name in CANDIDATE)

    members = (*CANDIDATE, CANDIDATE_KEPT)
    selected = set(names)
    if selected.difference(members):
        return Problem(
            "a requested slice is outside the candidate run list",
            f"Omit --slice or choose from these candidate slices: {', '.join(members)}.",
        )
    return tuple(Pass(name) for name in members if name in selected)


def weekly_passes(names: Sequence[str]) -> tuple[Pass, ...] | Problem:
    """Expand the shipped passes first, followed by each arm's passes."""

    selected = set(names) if names else set(WEEKLY_SHIPPED)
    if selected.difference(WEEKLY_SHIPPED):
        return Problem(
            "a requested slice is outside the weekly run list",
            f"Omit --slice or choose from these weekly slices: {', '.join(WEEKLY_SHIPPED)}.",
        )
    shipped = tuple(Pass(name) for name in WEEKLY_SHIPPED if name in selected)
    arm_suites = tuple(name for name in WEEKLY_ARM_SUITES if name in selected)
    return shipped + tuple(Pass(name, arm) for arm in WEEKLY_ARMS for name in arm_suites)
