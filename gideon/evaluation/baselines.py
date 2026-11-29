"""Named eval baselines and the turn configuration hash each run expects.

The off baseline disables query planning and reranking and sets the abstention
floor to zero. The plan-off baseline disables query planning alone. A
model-driven key added to the turn's whitelist adds its off value to the off
baseline. A run's ``thinking_budget`` override joins the research config when
computing the expected hash.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from gideon.host.report import Problem
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.research import ThinkingArm, effective_research_config, turn_hash

BASELINES: Final[Mapping[str, Mapping[str, str | int]]] = MappingProxyType({
    "off": MappingProxyType({
        "query_plan": "off", "rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0,
    }),
    "plan-off": MappingProxyType({"query_plan": "off"}),
})


def expected_config_hash(
    overrides: Mapping[str, object] | None, *, reranker: bool, thinking_budget: ThinkingArm = None,
) -> str | Problem:
    """Return the hash the checkout expects, or a content-free override refusal."""

    effective = effective_config(overrides, reranker=reranker)
    if isinstance(effective, OverrideRefusal):
        return Problem(
            f"the checkout's retrieval configuration refused the overrides ({effective.state})",
            "Use overrides allowed by this checkout's retrieval whitelist, then retry.",
        )
    return turn_hash(effective, effective_research_config(thinking_budget))
