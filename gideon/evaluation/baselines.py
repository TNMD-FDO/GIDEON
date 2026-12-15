"""Eval baselines, retrieval overrides, run labels, and expected turn hashes.

The off baseline disables query planning, reranking, and the out-of-corpus
scope abstention (``abstention.out_of_corpus_scope``) and sets the abstention
floor to zero. It leaves dense search rescoring on. The plan-off and plan-on
baselines set query planning alone. The rerank-off baseline disables both
rerank stages and states the zero floor that the turn requires with reranking
off. The floor-0 baseline sets only the abstention floor to zero. The
rescore-off baseline disables dense search rescoring alone.
A model-driven key added to the turn's whitelist adds its off value to the off
baseline. ``read_override_value`` reads JSON or keeps the original text.
``merge_overrides`` combines a named baseline with explicit retrieval settings
and checks the turn's whitelist with the reranker present. The turn applies the
result over its shipped configuration. ``merge_required_overrides`` adds a
slice's required settings to an arm and refuses conflicting values.
``override_flag`` reprints one value as a flag that reads back to it, and
``arm_flags`` rebuilds a recorded arm's flags
when the merge reproduces its set. ``expected_config_hash`` checks the set
for the selected profile and includes the run's ``thinking_budget`` and
``sampling`` in the research config. ``query_plan_on`` reads the effective plan
with the reranker present to admit overrides for either stack membership. ``baseline_label``
names the baseline and any override keys in the run's stage detail and reports.
"""

import json
import math
import shlex
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Final

from gideon.host.report import Problem
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.research import ThinkingArm, effective_research_config, turn_hash

BASELINES: Final[Mapping[str, Mapping[str, str | int]]] = MappingProxyType({
    "off": MappingProxyType({
        "query_plan": "off", "rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0,
        "abstention.out_of_corpus_scope": "off",
    }),
    "plan-off": MappingProxyType({"query_plan": "off"}),
    "plan-on": MappingProxyType({"query_plan": "on"}),
    "rerank-off": MappingProxyType({"rerank.stage1": "off", "rerank.stage2": "off", "abstention.floor": 0}),
    "floor-0": MappingProxyType({"abstention.floor": 0}),
    "rescore-off": MappingProxyType({"dense.rescore": "off"}),
})


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-JSON constant")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("repeated JSON key")
    return value


def read_override_value(text: str) -> object:
    """Read a JSON value or return the original text."""

    try:
        return json.loads(
            text, parse_constant=_reject_json_constant, parse_float=_finite_float, object_pairs_hook=_unique_object,
        )
    except (ValueError, RecursionError):
        return text


def _whitelist_problem(refusal: OverrideRefusal) -> Problem:
    return Problem(
        f"the checkout's retrieval configuration refused the overrides ({refusal.state})",
        "Use overrides allowed by this checkout's retrieval whitelist, then retry.",
    )


def merge_overrides(
    baseline: str | None, pairs: Sequence[tuple[str, object]],
) -> Mapping[str, object] | None | Problem:
    """Combine a known baseline and explicit pairs, validating with the reranker present."""

    overrides = dict(pairs)
    if len(overrides) != len(pairs):
        return Problem(
            "an override key is named more than once",
            "Name each key once as --override <KEY=VALUE>.",
        )
    baseline_overrides = None if baseline is None else BASELINES[baseline]
    if not overrides:
        return baseline_overrides
    if baseline_overrides is not None:
        if baseline_overrides.keys() & overrides.keys():
            return Problem(
                "an override key is set by both --baseline and --override",
                "Drop the --override for a key the --baseline word sets, or drop the word.",
            )
        overrides = {**baseline_overrides, **overrides}
    effective = effective_config(overrides, reranker=True)
    if isinstance(effective, OverrideRefusal):
        return _whitelist_problem(effective)
    return overrides


def merge_required_overrides[Value](
    slice_name: str, arm: Mapping[str, Value] | None, required: Mapping[str, Value],
    *, retry_without: Callable[[str], str] | None = None,
) -> Mapping[str, Value] | None | Problem:
    """Add a slice's requirements to a validated arm, or name the conflicting key."""

    if not required:
        return arm
    supplied = arm or {}
    for key, value in required.items():
        if key in supplied and supplied[key] != value:
            fix = f"Remove the flag that sets {key!r}, then retry." if retry_without is None else retry_without(key)
            return Problem(f"slice {slice_name!r} requires {key}={value!r}, but the arm sets {supplied[key]!r}", fix)
    overrides = {**supplied, **required}
    effective = effective_config(overrides, reranker=True)
    return _whitelist_problem(effective) if isinstance(effective, OverrideRefusal) else overrides


def override_flag(key: str, value: object) -> str:
    """Reprint one override as a one-line flag whose value reads back unchanged."""

    if isinstance(value, str) and read_override_value(value) == value:
        rendered = value
    else:
        rendered = json.dumps(value, separators=(",", ":"))
    return f" --override {shlex.quote(f'{key}={rendered}')}"


def arm_flags(baseline: str | None, overrides: Mapping[str, object]) -> str | None:
    """Rebuild an arm's flags from its word and merged set, or None when no flags rebuild it."""

    if baseline is not None and baseline not in BASELINES:
        return None
    baseline_overrides = {} if baseline is None else BASELINES[baseline]
    pairs = tuple((key, value) for key, value in overrides.items() if key not in baseline_overrides)
    merged = merge_overrides(baseline, pairs)
    if merged is None or isinstance(merged, Problem) or dict(merged) != dict(overrides):
        return None
    word = "" if baseline is None else f" --baseline {baseline}"
    return word + "".join(override_flag(key, value) for key, value in pairs)


def baseline_label(baseline: str | None, override_keys: tuple[str, ...]) -> str:
    """Name the run's baseline and sorted override keys without their values."""

    if not override_keys:
        return f"baseline {baseline or 'shipped'}"
    overrides = f"overrides {', '.join(sorted(override_keys))}"
    return overrides if baseline is None else f"baseline {baseline}, {overrides}"


def query_plan_on(overrides: Mapping[str, object] | None) -> bool:
    """Return whether valid overrides leave the checkout's query plan on."""

    effective = effective_config(overrides, reranker=True)
    return not isinstance(effective, OverrideRefusal) and effective["query_plan"] == "on"


def expected_config_hash(
    overrides: Mapping[str, object] | None, *, reranker: bool, thinking_budget: ThinkingArm = None,
    sampling: str | None = None,
) -> str | Problem:
    """Return the hash the checkout expects, or a content-free override refusal."""

    effective = effective_config(overrides, reranker=reranker)
    if isinstance(effective, OverrideRefusal):
        return _whitelist_problem(effective)
    return turn_hash(effective, effective_research_config(thinking_budget, sampling=sampling))
