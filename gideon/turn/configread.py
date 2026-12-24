"""Answer a configuration request over standard input from the serving tree."""

import json
import sys
from collections.abc import Mapping
from typing import Literal

from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.research import ThinkingArm, effective_research_config, turn_hash


def answer(
    overrides: Mapping[str, object] | None, *, reranker: bool,
    thinking_budget: ThinkingArm, sampling: str | None,
) -> tuple[str, Literal["on", "off"]] | OverrideRefusal:
    effective = effective_config(overrides, reranker=reranker)
    if isinstance(effective, OverrideRefusal):
        return effective
    return turn_hash(effective, effective_research_config(thinking_budget, sampling=sampling)), effective["query_plan"]


def main() -> int:
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict) or request.keys() != {"overrides", "reranker", "thinking_budget", "sampling"}:
            return 2
        overrides, reranker, budget, sampling = (
            request["overrides"], request["reranker"], request["thinking_budget"], request["sampling"],
        )
        if (overrides is not None and not isinstance(overrides, dict)
                or type(reranker) is not bool
                or budget is not None and type(budget) is not int and budget != "off"
                or sampling is not None and not isinstance(sampling, str)):
            return 2
        result = answer(overrides, reranker=reranker, thinking_budget=budget, sampling=sampling)
    except (OSError, ValueError, TypeError, RecursionError):
        return 2
    if isinstance(result, OverrideRefusal):
        print("refused", result.state)
    else:
        print(*result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
