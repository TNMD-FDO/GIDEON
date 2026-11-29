"""Named eval baselines and the retrieval configuration hash each run expects.

The off baseline disables query planning and reranking and sets the abstention
floor to zero. The plan-off baseline disables query planning alone. A
model-driven key added to the turn's whitelist adds its off value to the off
baseline. The research-side ``thinking_budget`` key is outside the retrieval
whitelist, so both baselines keep the release thinking.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from gideon.host.report import Problem
from gideon.turn.config import OverrideRefusal, config_hash, effective_config

BASELINES: Final[Mapping[str, Mapping[str, str | int]]] = MappingProxyType({
    "off": MappingProxyType({
        "query_plan": "off", "rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0,
    }),
    "plan-off": MappingProxyType({"query_plan": "off"}),
})


def expected_config_hash(overrides: Mapping[str, object] | None, *, reranker: bool) -> str | Problem:
    """Return the hash the checkout expects, or a content-free override refusal."""

    effective = effective_config(overrides, reranker=reranker)
    if isinstance(effective, OverrideRefusal):
        return Problem(
            f"the checkout's retrieval configuration refused the overrides ({effective.state})",
            "Use overrides allowed by this checkout's retrieval whitelist, then retry.",
        )
    return config_hash(effective)
