"""The release research config, its eval overrides, and the turn hash."""

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final, Literal, TypeGuard

from gideon.turn.config import config_hash
from gideon.turn.states import RequestWord

THINKING_BUDGET: Final = "thinking_budget"
REPAIR_THINKING: Final = "repair_thinking"
ANALYSIS_REPAIR: Final = "analysis_repair"
PARAPHRASE_PINCITE: Final = "paraphrase_pincite"
RELEASE_UNIT: Final = "release_unit"
SAMPLING: Final = "sampling"
INSTRUCTION: Final = "instruction"
RESEARCH_OVERRIDE_KEYS: Final[tuple[RequestWord, ...]] = (
    THINKING_BUDGET, REPAIR_THINKING, ANALYSIS_REPAIR, PARAPHRASE_PINCITE, SAMPLING, INSTRUCTION, RELEASE_UNIT,
)
type ThinkingArm = int | Literal["off"] | None
type AnalysisRepairArm = Literal["off", "on"]
ANALYSIS_REPAIR_ARMS: Final[tuple[AnalysisRepairArm, AnalysisRepairArm]] = ("off", "on")
type ParaphrasePinciteArm = Literal["off", "on"]
PARAPHRASE_PINCITE_ARMS: Final[tuple[ParaphrasePinciteArm, ParaphrasePinciteArm]] = ("off", "on")
type ReleaseUnit = Literal["paragraph", "sentence"]
RELEASE_UNITS: Final[tuple[ReleaseUnit, ReleaseUnit]] = ("paragraph", "sentence")
SAMPLING_IDS: Final = ("card-thinking@1", "card-instruct@1", "card-instruct-no-penalty@1")

INSTRUCTION_IDS: Final = ("legal-instruction@3", "legal-instruction-cannot-tell@2", "legal-instruction-answer-first@1")
INSTRUCTION_PATTERN: Final = re.compile(r"legal-instruction(?:-[a-z0-9]+){0,4}@[1-9][0-9]{0,2}")

RESEARCH_CONFIG: Final[Mapping[str, object]] = MappingProxyType({
    "tag_grammar": "off",  # E27 measures structured source tags.
    RELEASE_UNIT: "sentence",  # E28 decided for sentence; paragraph is an eval arm.
    "repair_bound": 1,  # E31 measures the bounded repair attempt count.
    "max_tokens": 16_384,  # E30 measures space for reasoning and the answer in one stream.
    THINKING_BUDGET: "off",  # E40 measures the Legal answer's thinking; off is its safety exit, a budget an eval arm alone.
    REPAIR_THINKING: "off",  # E50 measures the repair call's thinking arm.
    ANALYSIS_REPAIR: "off",  # E57 measures holding analysis-rule breaks for repair.
    PARAPHRASE_PINCITE: "off",  # E98 measures narrowing paraphrase pincites to matched words.
    SAMPLING: "card-thinking@1",  # E42 measures Legal sampling. Other sets are for eval arms alone.
    INSTRUCTION: "legal-instruction-cannot-tell@2",  # E89 names Legal's release instruction. Other versions are eval-only.
    "evidence_order": "tier",  # E29 measures the order of evidence in the prompt.
    "history_form": "name_only",  # exempt: the prompt carries earlier answers without citation strings.
    "analysis_marker": "on",  # exempt: the gate marks the sentences it classifies as analysis.
    "chip_document": "chunk",  # exempt: a source chip opens the evidence chunk.
    "nested_citations": "strict",  # exempt: the gate verifies citations inside quoted text.
})


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def valid_thinking_budget(value: object) -> TypeGuard[int | Literal["off"]]:
    """Allow off or a budget through max_tokens. A budget of 1 leaves no reasoning."""

    max_tokens = RESEARCH_CONFIG["max_tokens"]
    assert type(max_tokens) is int
    return (type(value) is int and 1 <= value <= max_tokens) or (isinstance(value, str) and value == "off")


def _released_thinking_budget(value: object) -> bool:
    return (isinstance(value, str) and value == "unset") or valid_thinking_budget(value)


def valid_analysis_repair(value: object) -> TypeGuard[AnalysisRepairArm]:
    """Allow the two analysis repair arms."""

    return isinstance(value, str) and value in ANALYSIS_REPAIR_ARMS


def valid_paraphrase_pincite(value: object) -> TypeGuard[ParaphrasePinciteArm]:
    """Allow the two paraphrase pincite arms."""

    return isinstance(value, str) and value in PARAPHRASE_PINCITE_ARMS


def valid_sampling(value: object) -> TypeGuard[str]:
    """Allow a registered sampling set id."""

    return isinstance(value, str) and value in SAMPLING_IDS


def valid_instruction(value: object) -> TypeGuard[str]:
    """Allow a registered Legal instruction id."""

    return isinstance(value, str) and value in INSTRUCTION_IDS


def valid_release_unit(value: object) -> TypeGuard[ReleaseUnit]:
    """Allow the two release units."""

    return isinstance(value, str) and value in RELEASE_UNITS


ADMITTED_VALUES: Final[Mapping[str, tuple[str | int, ...] | Callable[[object], bool]]] = MappingProxyType({
    "tag_grammar": ("off",),
    RELEASE_UNIT: valid_release_unit,
    "repair_bound": (1,),
    "max_tokens": _positive_int,
    THINKING_BUDGET: _released_thinking_budget,
    REPAIR_THINKING: valid_thinking_budget,
    ANALYSIS_REPAIR: valid_analysis_repair,
    PARAPHRASE_PINCITE: valid_paraphrase_pincite,
    SAMPLING: valid_sampling,
    INSTRUCTION: valid_instruction,
    "evidence_order": ("tier",),
    "history_form": ("name_only",),
    "analysis_marker": ("on",),
    "chip_document": ("chunk",),
    "nested_citations": ("strict",),
})


def thinking_arm(override: ThinkingArm) -> ThinkingArm:
    """Use the admitted override or the release's setting, if set."""

    if override is not None:
        return override
    released = RESEARCH_CONFIG.get(THINKING_BUDGET, "unset")
    if released == "unset":
        return None
    if valid_thinking_budget(released):
        return released
    raise ValueError("unsupported thinking_budget")


def effective_research_config(
    override: ThinkingArm, *, repair_thinking: ThinkingArm = None, analysis_repair: AnalysisRepairArm | None = None,
    paraphrase_pincite: ParaphrasePinciteArm | None = None,
    sampling: str | None = None, instruction: str | None = None, release_unit: ReleaseUnit | None = None,
) -> Mapping[str, object]:
    """Apply admitted research overrides to the release config."""

    overrides = {
        key: value for key, value in (
            (THINKING_BUDGET, override), (REPAIR_THINKING, repair_thinking), (ANALYSIS_REPAIR, analysis_repair),
            (PARAPHRASE_PINCITE, paraphrase_pincite), (SAMPLING, sampling), (INSTRUCTION, instruction), (RELEASE_UNIT, release_unit),
        )
        if value is not None
    }
    return MappingProxyType({**RESEARCH_CONFIG, **overrides}) if overrides else RESEARCH_CONFIG


def check_research_config(config: Mapping[str, object]) -> str | None:
    """Return the first missing, unsupported, or unknown key, if any."""

    for key, admitted in ADMITTED_VALUES.items():
        if key not in config:
            return key
        value = config[key]
        valid = (
            admitted(value) if callable(admitted)
            else any(type(value) is type(option) and value == option for option in admitted)
        )
        if not valid:
            return key
    return next((key for key in config if key not in ADMITTED_VALUES), None)


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def turn_hash(retrieval: Mapping[str, object], research: Mapping[str, object] = RESEARCH_CONFIG) -> str:
    """Hash the effective retrieval and research settings in separate JSON entries."""

    return config_hash({"retrieval": _json_value(retrieval), "research": _json_value(research)})
