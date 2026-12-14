"""Select named generator sampling sets and build streamed completion requests."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from gideon.turn.research import RESEARCH_CONFIG


@dataclass(frozen=True, slots=True)
class GeneratorSampling:
    """Default sampling held to the digest of its generation config."""

    config_digest: str
    fields: Mapping[str, int | float]


@dataclass(frozen=True, slots=True)
class GeneratorSamplingEntry:
    """A repository's generation config digest and sampling fields by set id."""

    config_digest: str
    sets: Mapping[str, Mapping[str, int | float]]


# exempt: the pinned model card's settings, corrected at a generator bump; E42 reads sampling per branch.
# Each entry carries the digest of the generation_config.json it was read from, so a bump that moves the file is
# refused until the entry is read again; a file without min_p leaves the engine's zero, set here explicitly.
# The instruct sets come from README.md at the pinned model card revision and are candidates for E42.
# A generator bump that moves the digest requires reading all three sets again.
GENERATOR_SAMPLING: Final[Mapping[str, GeneratorSamplingEntry]] = {
    "Qwen/Qwen3.8-27B-FP8": GeneratorSamplingEntry(
        config_digest="sha256:e70c136c1b78ddc1fb0905bac8e733a4dc448d4f852a5dd75143fffc70be550e",
        sets={
            "card-thinking@1": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0},
            "card-instruct@1": {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0, "presence_penalty": 1.5},
            "card-instruct-no-penalty@1": {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0},
        },
    ),
}


def sampling_digest(set_id: str) -> str:
    """Hash one sampling set's id and fields across the repositories that hold it."""

    document = {
        "id": set_id,
        "repositories": {
            repository: dict(entry.sets[set_id])
            for repository, entry in GENERATOR_SAMPLING.items() if set_id in entry.sets
        },
    }
    encoded = json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


# A changed set takes a new @N id and a new pinned digest.
SAMPLING_DIGESTS: Final[Mapping[str, str]] = {
    "card-thinking@1": "0b2d3148ecc4141063e89312677f8e3515db08d767640ad6c8e5b8983e9f8476",
    "card-instruct@1": "e5611365881dff23c990cef407cd535869e4e36a5e78524465071c50ab685213",
    "card-instruct-no-penalty@1": "3ec45b02cf02e2666d82fe5806849164708944b9d378b4520d0402ca9ac30498",
}


def sampling_for(repository: str, set_id: str) -> GeneratorSampling | None:
    """Look up a repository's fields for the named sampling set."""

    entry = GENERATOR_SAMPLING.get(repository)
    if entry is None or (fields := entry.sets.get(set_id)) is None:
        return None
    return GeneratorSampling(entry.config_digest, fields)


def request_body(
    served_model_name: str, messages: Sequence[Mapping[str, str]], sampling: GeneratorSampling,
    *, thinking_off: bool = False, thinking_budget: int | None = None,
) -> dict[str, object]:
    """Build the request with the model's defaults and the attempt's thinking control."""

    if RESEARCH_CONFIG["tag_grammar"] != "off":
        raise ValueError("unsupported tag_grammar")
    if thinking_off and thinking_budget is not None:
        raise ValueError("thinking_budget requires thinking to be enabled")

    body: dict[str, object] = {
        "model": served_model_name,
        "messages": [dict(message) for message in messages],
        "max_tokens": RESEARCH_CONFIG["max_tokens"],
        **sampling.fields,
        "stream": True,
        "stream_options": {"include_usage": True, "continuous_usage_stats": True},
    }
    if thinking_off:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if thinking_budget is not None:
        body["thinking_token_budget"] = thinking_budget
    return body
