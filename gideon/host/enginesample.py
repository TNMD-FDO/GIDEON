"""Loading and validating the engine-verification sample artifact."""

import difflib
import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, TypeGuard, cast

import yaml  # type: ignore[import-untyped]

from gideon.host import report
from gideon.host.render.engine import RERANK
from gideon.host.sysio import Host, PathLike
from gideon.turn.plan import PLAN_MAX_SUB_QUERIES, PLAN_MIN_SUB_QUERIES


@dataclass(frozen=True, slots=True)
class SmokeCase:
    """The bounded open-prompt smoke case sent to the serving engine."""

    id: str
    prompt: str
    max_tokens: int


@dataclass(frozen=True, slots=True)
class NeedleCase:
    """The planted-text recall case sent at several prompt lengths."""

    id: str
    filler: str
    planted: str
    question: str
    expected: str
    depth: float


@dataclass(frozen=True, slots=True)
class StructuredCase:
    """The JSON-schema response case sent to the serving engine."""

    id: str
    prompt: str
    schema_name: str
    schema: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PlanCase:
    """An invented query-plan message and its expected counts by profile."""

    id: str
    message: str = field(repr=False)
    sub_queries: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class FrontendCase:
    """A managed frontend turn in the engine-verification sample."""

    id: str
    prompt: str


@dataclass(frozen=True, slots=True)
class FrontendSection:
    """The positive and trip managed-turn cases in the sample."""

    positives: tuple[FrontendCase, ...]
    trip: FrontendCase


@dataclass(frozen=True, slots=True)
class ResearchCase:
    """A Research question, its ordered frozen passages, and its rendered citation forms."""

    id: str
    question: str = field(repr=False)
    passages: tuple[Mapping[str, object], ...] = field(repr=False)
    citations: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class EmbedVectorsCase:
    """Texts sent together to the embedding server for a vector check."""

    id: str
    texts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EmbedThroughputCase:
    """One numbered batch of embedding texts for a throughput reading."""

    id: str
    filler: str
    paragraphs: int
    inputs: int


@dataclass(frozen=True, slots=True)
class EmbedLatencyCase:
    """One instructed embedding query for a latency reading."""

    id: str
    instruction: str
    query: str


@dataclass(frozen=True, slots=True)
class EmbedSection:
    """The embedding server's cases in the supporting sample."""

    vectors: EmbedVectorsCase
    throughput: EmbedThroughputCase
    latency: EmbedLatencyCase


@dataclass(frozen=True, slots=True)
class RerankTripleCase:
    """A query and two passages for checking the reranker's score order."""

    id: str
    query: str
    passage: str
    distractor: str


@dataclass(frozen=True, slots=True)
class RerankLatencyCase:
    """One query and one generated document for a reranker latency reading."""

    id: str
    query: str
    paragraphs: int


@dataclass(frozen=True, slots=True)
class RerankThroughputCase:
    """One query and a batch of generated documents for a throughput reading."""

    id: str
    query: str
    paragraphs: int
    inputs: int


@dataclass(frozen=True, slots=True)
class RerankSection:
    """The reranker's instruction and cases in the supporting sample."""

    instruction: str
    filler: str
    triple: RerankTripleCase
    latency: RerankLatencyCase
    throughput: RerankThroughputCase


@dataclass(frozen=True, slots=True)
class SupportingSection:
    """Supporting model cases keyed by their model role."""

    embed: EmbedSection
    rerank_2: RerankSection


@dataclass(frozen=True, slots=True)
class Sample:
    """The validated engine-verification sample and its source fingerprint."""

    smoke: SmokeCase
    needle: NeedleCase
    structured: StructuredCase
    plan: PlanCase
    frontend: FrontendSection
    research: tuple[ResearchCase, ...]
    supporting: SupportingSection
    sha256: str


@dataclass(frozen=True, slots=True)
class SampleError:
    """A structured refusal from sample loading or validation."""

    path: str | None
    problem: str
    fix: str


@dataclass(frozen=True, slots=True)
class SampleLoadResult:
    """The validated sample, or every refusal found while loading it."""

    sample: Sample | None = None
    errors: tuple[SampleError, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors and self.sample is not None


class _DuplicateKeyError(yaml.YAMLError):
    """Raised when a YAML mapping repeats a key."""


class SampleLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys."""


SampleLoader.yaml_implicit_resolvers = {
    initial: list(resolvers)
    for initial, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _construct_mapping_without_duplicates(
    loader: SampleLoader, node: Any, deep: bool = False
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            line = key_node.start_mark.line + 1
            raise _DuplicateKeyError(f"duplicate mapping key {key!r} at line {line}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


SampleLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_without_duplicates,
)


# The number of Research cases: a product decision, not a starting value.
RESEARCH_CASE_COUNT: Final[int] = 8

_ROOT_KEYS: Final = ("version", "needle", "structured", "plan", "smoke", "frontend", "research", "supporting")
_SMOKE_KEYS: Final = ("id", "prompt", "max_tokens")
_NEEDLE_KEYS: Final = ("id", "filler", "planted", "question", "expected", "depth")
_STRUCTURED_KEYS: Final = ("id", "prompt", "schema_name", "schema")
_PLAN_KEYS: Final = ("id", "message", "sub_queries")
_FRONTEND_KEYS: Final = ("positives", "trip")
_FRONTEND_CASE_KEYS: Final = ("id", "prompt")
_RESEARCH_CASE_KEYS: Final = ("id", "question", "passages", "citations")
# JSON shapes read by the frozen-evidence route across the host import boundary.
_PASSAGE_FIELDS: Final[dict[str, tuple[type, ...]]] = {
    "chunk_id": (str,),
    "doc_id": (str,),
    "section_id": (str,),
    "section_type": (str,),
    "footnote_label": (str, type(None)),
    "text": (str,),
    "char_start": (int,),
    "tokens": (int,),
    "case_name": (str, type(None)),
    "court_id": (str,),
    "year": (int, type(None)),
    "decided_date": (str, type(None)),
    "docket": (str, type(None)),
    "precedential": (str,),
    "reporter_cites": (list,),
    "pages": (dict,),
}
_PAGE_FIELDS: Final[dict[str, tuple[type, ...]]] = {
    "rows": (list,),
    "scheme_count": (int,),
    "lowest_numeric_label": (int, type(None)),
}
_PAGE_ROW_FIELDS: Final[dict[str, tuple[type, ...]]] = {
    "label": (str,),
    "char_start": (int,),
    "char_end": (int,),
}
_SUPPORTING_KEYS: Final = ("embed", RERANK.role)
_EMBED_KEYS: Final = ("vectors", "throughput", "latency")
_EMBED_VECTORS_KEYS: Final = ("id", "texts")
_EMBED_THROUGHPUT_KEYS: Final = ("id", "filler", "paragraphs", "inputs")
_EMBED_LATENCY_KEYS: Final = ("id", "instruction", "query")
_RERANK_KEYS: Final = ("instruction", "filler", "triple", "latency", "throughput")
_RERANK_TRIPLE_KEYS: Final = ("id", "query", "passage", "distractor")
_RERANK_LATENCY_KEYS: Final = ("id", "query", "paragraphs")
_RERANK_THROUGHPUT_KEYS: Final = (*_RERANK_LATENCY_KEYS, "inputs")
_CASE_ID: Final[re.Pattern[str]] = re.compile(r"[a-z0-9-]+")
_SCHEMA_KEYS: Final = (
    "type",
    "properties",
    "required",
    "additionalProperties",
    "enum",
    "items",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
)
_SCHEMA_TYPES: Final = ("object", "array", "string", "integer", "number", "boolean")


def _fix() -> str:
    verify = report.command("engine verify")
    return f"Edit eval/engine-verify/sample.yaml, then re-run {verify}."


def _path(prefix: str, key: object) -> str:
    rendered = str(key)
    return f"{prefix}.{rendered}" if prefix else rendered


def _nearest(path: str, valid: Sequence[str]) -> str:
    return difflib.get_close_matches(path, list(valid), n=1, cutoff=0.0)[0]


def _unknown(path: str, valid: Sequence[str]) -> SampleError:
    return SampleError(
        path=path,
        problem=(
            f"Unknown key '{path}'; nearest valid key is '{_nearest(path, valid)}'."
        ),
        fix=_fix(),
    )


def _walk_unknown(
    value: object,
    keys: Sequence[str],
    prefix: str,
    errors: list[SampleError],
) -> None:
    """Append unknown-key errors for one fixed mapping level."""

    if not isinstance(value, Mapping):
        return
    for key in value:
        if not isinstance(key, str) or key not in keys:
            errors.append(_unknown(_path(prefix, key), keys))


def _error(path: str, detail: str) -> SampleError:
    return SampleError(
        path=path,
        problem=f"Invalid value for '{path}': {detail}.",
        fix=_fix(),
    )


def _kind(value: object) -> str:
    return type(value).__name__


def _required_string(
    document: Mapping[object, object],
    prefix: str,
    key: str,
    errors: list[SampleError],
) -> str | None:
    path = _path(prefix, key)
    if key not in document:
        errors.append(_error(path, "missing required key"))
        return None
    value = document[key]
    if not isinstance(value, str) or not value:
        errors.append(_error(path, f"expected a non-empty string (got {_kind(value)})"))
        return None
    return value


def _required_positive_int(
    document: Mapping[object, object],
    prefix: str,
    key: str,
    errors: list[SampleError],
) -> int | None:
    path = _path(prefix, key)
    if key not in document:
        errors.append(_error(path, "missing required key"))
        return None
    value = document[key]
    if type(value) is not int or value <= 0:
        errors.append(_error(path, f"expected a positive integer (got {_kind(value)})"))
        return None
    return value


def _validate_smoke(
    value: object, errors: list[SampleError], prefix: str = "smoke"
) -> SmokeCase | None:
    """Validate the smoke case; later case validators belong beside this one."""

    path = prefix
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None

    _walk_unknown(value, _SMOKE_KEYS, path, errors)
    smoke = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(smoke, path, "id", errors)
    prompt = _required_string(smoke, path, "prompt", errors)
    max_tokens = _required_positive_int(smoke, path, "max_tokens", errors)
    if len(errors) != start or case_id is None or prompt is None or max_tokens is None:
        return None
    return SmokeCase(id=case_id, prompt=prompt, max_tokens=max_tokens)


def _validate_frontend_case(
    value: object, errors: list[SampleError], prefix: str
) -> FrontendCase | None:
    """Validate one managed frontend case."""

    path = prefix
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None

    _walk_unknown(value, _FRONTEND_CASE_KEYS, path, errors)
    case = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(case, path, "id", errors)
    prompt = _required_string(case, path, "prompt", errors)
    if case_id is not None and _CASE_ID.fullmatch(case_id) is None:
        errors.append(
            _error(path + ".id", "expected lowercase letters, digits, and hyphens")
        )
    if len(errors) != start or case_id is None or prompt is None:
        return None
    return FrontendCase(id=case_id, prompt=prompt)


def _validate_frontend(
    value: object, errors: list[SampleError], prefix: str = "frontend"
) -> FrontendSection | None:
    """Validate the positive and trip managed frontend cases."""

    path = prefix
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None

    _walk_unknown(value, _FRONTEND_KEYS, path, errors)
    frontend = cast(Mapping[object, object], value)
    start = len(errors)

    positive_cases: list[tuple[str, FrontendCase]] = []
    if "positives" not in frontend:
        errors.append(_error(_path(path, "positives"), "missing required key"))
    elif not isinstance(frontend["positives"], list):
        errors.append(
            _error(
                _path(path, "positives"),
                f"expected a non-empty list (got {_kind(frontend['positives'])})",
            )
        )
    elif not frontend["positives"]:
        errors.append(_error(_path(path, "positives"), "expected a non-empty list"))
    else:
        for index, value_case in enumerate(frontend["positives"]):
            case_path = f"{_path(path, 'positives')}[{index}]"
            case = _validate_frontend_case(value_case, errors, case_path)
            if case is not None:
                positive_cases.append((case_path, case))

    if "trip" not in frontend:
        errors.append(_error(_path(path, "trip"), "missing required key"))
        trip = None
    else:
        trip = _validate_frontend_case(frontend["trip"], errors, _path(path, "trip"))

    cases = [*positive_cases]
    if trip is not None:
        cases.append((_path(path, "trip"), trip))
    seen: dict[str, str] = {}
    for case_path, case in cases:
        if case.id in seen:
            errors.append(
                _error(
                    f"{case_path}.id",
                    f"must be unique within frontend (already used at {seen[case.id]})",
                )
            )
        else:
            seen[case.id] = f"{case_path}.id"

    if len(errors) != start or trip is None or not positive_cases:
        return None
    return FrontendSection(
        positives=tuple(case for _case_path, case in positive_cases),
        trip=trip,
    )


def _validate_frozen_fields(
    value: object, fields: Mapping[str, tuple[type, ...]], path: str, errors: list[SampleError],
) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, tuple(fields), path, errors)
    for key, types in fields.items():
        leaf = _path(path, key)
        if key not in value:
            errors.append(_error(leaf, "missing required key"))
        elif type(value[key]) not in types:
            expected = " or ".join("null" if kind is type(None) else kind.__name__ for kind in types)
            errors.append(_error(leaf, f"expected {expected} (got {_kind(value[key])})"))
    return value


def _validate_passage(
    value: object, path: str, errors: list[SampleError],
) -> Mapping[str, object] | None:
    passage = _validate_frozen_fields(value, _PASSAGE_FIELDS, path, errors)
    if passage is None:
        return None
    if isinstance(cites := passage.get("reporter_cites"), list):
        for index, cite in enumerate(cites):
            if not isinstance(cite, str):
                errors.append(_error(f"{path}.reporter_cites[{index}]", f"expected str (got {_kind(cite)})"))
    pages_path = _path(path, "pages")
    if isinstance(pages := passage.get("pages"), dict):
        _validate_frozen_fields(pages, _PAGE_FIELDS, pages_path, errors)
        if isinstance(rows := pages.get("rows"), list):
            for index, row in enumerate(rows):
                _validate_frozen_fields(row, _PAGE_ROW_FIELDS, f"{pages_path}.rows[{index}]", errors)
    return passage


def _required_research_list(
    case: Mapping[object, object], path: str, key: str, errors: list[SampleError],
) -> list[object]:
    leaf = _path(path, key)
    if key not in case:
        errors.append(_error(leaf, "missing required key"))
        return []
    value = case[key]
    if not isinstance(value, list) or not value:
        errors.append(_error(leaf, f"expected a non-empty list (got {_kind(value)})"))
        return []
    return value


def _validate_research_case(
    value: object, path: str, seen: dict[str, str], errors: list[SampleError],
) -> ResearchCase | None:
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None
    start = len(errors)
    _walk_unknown(value, _RESEARCH_CASE_KEYS, path, errors)
    case_id = _required_string(value, path, "id", errors)
    if case_id is not None:
        id_path = _path(path, "id")
        if _CASE_ID.fullmatch(case_id) is None:
            errors.append(_error(id_path, "expected lowercase letters, digits, and hyphens"))
        elif case_id in seen:
            errors.append(_error(id_path, f"must be unique within research (already used at {seen[case_id]})"))
        else:
            seen[case_id] = id_path
    question = _required_string(value, path, "question", errors)
    if question is not None and not question.strip():
        errors.append(_error(_path(path, "question"), "expected a non-empty question"))

    passages = []
    for index, item in enumerate(_required_research_list(value, path, "passages", errors)):
        passage = _validate_passage(item, f"{path}.passages[{index}]", errors)
        if passage is not None:
            passages.append(passage)
    citations: dict[str, None] = {}
    for index, cite in enumerate(_required_research_list(value, path, "citations", errors)):
        cite_path = f"{path}.citations[{index}]"
        if not isinstance(cite, str) or not cite.strip():
            errors.append(_error(cite_path, f"expected a non-empty string (got {_kind(cite)})"))
        elif cite in citations:
            errors.append(_error(cite_path, "must be distinct within the case"))
        else:
            citations[cite] = None

    if len(errors) != start or case_id is None or question is None:
        return None
    return ResearchCase(case_id, question, tuple(passages), tuple(citations))


def _validate_research(
    value: object, errors: list[SampleError],
) -> tuple[ResearchCase, ...] | None:
    if not isinstance(value, list):
        errors.append(_error("research", f"expected a list (got {_kind(value)})"))
        return None
    start = len(errors)
    if len(value) != RESEARCH_CASE_COUNT:
        errors.append(_error("research", f"expected exactly {RESEARCH_CASE_COUNT} cases (got {len(value)})"))
    cases = []
    seen: dict[str, str] = {}
    for index, item in enumerate(value):
        case = _validate_research_case(item, f"research[{index}]", seen, errors)
        if case is not None:
            cases.append(case)
    return tuple(cases) if len(errors) == start else None


def _validate_embed_vectors(
    value: object, errors: list[SampleError], prefix: str
) -> EmbedVectorsCase | None:
    """Validate one embedding request's identifier and input texts."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _EMBED_VECTORS_KEYS, prefix, errors)
    vectors = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(vectors, prefix, "id", errors)
    if case_id is not None and _CASE_ID.fullmatch(case_id) is None:
        errors.append(_error(_path(prefix, "id"), "expected lowercase letters, digits, and hyphens"))

    texts_path = _path(prefix, "texts")
    texts: list[str] = []
    if "texts" not in vectors:
        errors.append(_error(texts_path, "missing required key"))
    elif not isinstance(vectors["texts"], list) or not vectors["texts"]:
        errors.append(_error(texts_path, "expected a non-empty list"))
    else:
        for index, text in enumerate(vectors["texts"]):
            if not isinstance(text, str) or not text:
                errors.append(_error(f"{texts_path}[{index}]", f"expected a non-empty string (got {_kind(text)})"))
            else:
                texts.append(text)
    if len(errors) != start or case_id is None:
        return None
    return EmbedVectorsCase(case_id, tuple(texts))


def _validate_embed_throughput(
    value: object, errors: list[SampleError], prefix: str
) -> EmbedThroughputCase | None:
    """Validate one throughput case's filler and positive batch sizes."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _EMBED_THROUGHPUT_KEYS, prefix, errors)
    throughput = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(throughput, prefix, "id", errors)
    filler = _required_string(throughput, prefix, "filler", errors)
    paragraphs = _required_positive_int(throughput, prefix, "paragraphs", errors)
    inputs = _required_positive_int(throughput, prefix, "inputs", errors)
    if case_id is not None and _CASE_ID.fullmatch(case_id) is None:
        errors.append(_error(_path(prefix, "id"), "expected lowercase letters, digits, and hyphens"))
    if (
        len(errors) != start
        or case_id is None
        or filler is None
        or paragraphs is None
        or inputs is None
    ):
        return None
    return EmbedThroughputCase(case_id, filler, paragraphs, inputs)


def _required_case[Case](
    section: Mapping[object, object],
    prefix: str,
    key: str,
    errors: list[SampleError],
    validate_case: Callable[[object, list[SampleError], str], Case | None],
) -> Case | None:
    path = _path(prefix, key)
    if key not in section:
        errors.append(_error(path, "missing required key"))
        return None
    return validate_case(section[key], errors, path)


def _required_case_id(
    case: Mapping[object, object], prefix: str, errors: list[SampleError]
) -> str | None:
    case_id = _required_string(case, prefix, "id", errors)
    if case_id is not None and _CASE_ID.fullmatch(case_id) is None:
        errors.append(_error(_path(prefix, "id"), "expected lowercase letters, digits, and hyphens"))
        return None
    return case_id


def _validate_embed_latency(
    value: object, errors: list[SampleError], prefix: str
) -> EmbedLatencyCase | None:
    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _EMBED_LATENCY_KEYS, prefix, errors)
    case_id = _required_case_id(value, prefix, errors)
    instruction = _required_string(value, prefix, "instruction", errors)
    query = _required_string(value, prefix, "query", errors)
    if case_id is None or instruction is None or query is None:
        return None
    return EmbedLatencyCase(case_id, instruction, query)


def _validate_embed(
    value: object, errors: list[SampleError], prefix: str
) -> EmbedSection | None:
    """Validate the embedding server's cases."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _EMBED_KEYS, prefix, errors)
    vectors = _required_case(value, prefix, "vectors", errors, _validate_embed_vectors)
    throughput = _required_case(value, prefix, "throughput", errors, _validate_embed_throughput)
    latency = _required_case(value, prefix, "latency", errors, _validate_embed_latency)
    if vectors is None or throughput is None or latency is None:
        return None
    return EmbedSection(vectors, throughput, latency)


def _validate_rerank_triple(
    value: object, errors: list[SampleError], prefix: str
) -> RerankTripleCase | None:
    """Validate the case identifier, query, and two passages."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    start = len(errors)
    _walk_unknown(value, _RERANK_TRIPLE_KEYS, prefix, errors)
    case_id = _required_string(value, prefix, "id", errors)
    query = _required_string(value, prefix, "query", errors)
    passage = _required_string(value, prefix, "passage", errors)
    distractor = _required_string(value, prefix, "distractor", errors)
    if case_id is not None and _CASE_ID.fullmatch(case_id) is None:
        errors.append(_error(_path(prefix, "id"), "expected lowercase letters, digits, and hyphens"))
    if len(errors) != start or case_id is None or query is None or passage is None or distractor is None:
        return None
    return RerankTripleCase(case_id, query, passage, distractor)


def _validate_rerank_latency(
    value: object, errors: list[SampleError], prefix: str
) -> RerankLatencyCase | None:
    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _RERANK_LATENCY_KEYS, prefix, errors)
    case_id = _required_case_id(value, prefix, errors)
    query = _required_string(value, prefix, "query", errors)
    paragraphs = _required_positive_int(value, prefix, "paragraphs", errors)
    if case_id is None or query is None or paragraphs is None:
        return None
    return RerankLatencyCase(case_id, query, paragraphs)


def _validate_rerank_throughput(
    value: object, errors: list[SampleError], prefix: str
) -> RerankThroughputCase | None:
    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _RERANK_THROUGHPUT_KEYS, prefix, errors)
    case_id = _required_case_id(value, prefix, errors)
    query = _required_string(value, prefix, "query", errors)
    paragraphs = _required_positive_int(value, prefix, "paragraphs", errors)
    inputs = _required_positive_int(value, prefix, "inputs", errors)
    if case_id is None or query is None or paragraphs is None or inputs is None:
        return None
    return RerankThroughputCase(case_id, query, paragraphs, inputs)


def _validate_rerank(
    value: object, errors: list[SampleError], prefix: str
) -> RerankSection | None:
    """Validate the reranker's instruction and sample cases."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _RERANK_KEYS, prefix, errors)
    instruction = _required_string(value, prefix, "instruction", errors)
    filler = _required_string(value, prefix, "filler", errors)
    triple = _required_case(value, prefix, "triple", errors, _validate_rerank_triple)
    latency = _required_case(value, prefix, "latency", errors, _validate_rerank_latency)
    throughput = _required_case(value, prefix, "throughput", errors, _validate_rerank_throughput)
    if instruction is None or filler is None or triple is None or latency is None or throughput is None:
        return None
    return RerankSection(instruction, filler, triple, latency, throughput)


def _validate_supporting(
    value: object, errors: list[SampleError], prefix: str = "supporting"
) -> SupportingSection | None:
    """Validate the sample's cases by supporting model role."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _SUPPORTING_KEYS, prefix, errors)
    if "embed" not in value:
        errors.append(_error(_path(prefix, "embed"), "missing required key"))
        embed = None
    else:
        embed = _validate_embed(value["embed"], errors, _path(prefix, "embed"))
    rerank_path = _path(prefix, RERANK.role)
    if RERANK.role not in value:
        errors.append(_error(rerank_path, "missing required key"))
        return None
    rerank = _validate_rerank(value[RERANK.role], errors, rerank_path)
    if embed is None or rerank is None:
        return None
    return SupportingSection(embed, rerank)


def _validate_needle(
    value: object, errors: list[SampleError], prefix: str = "needle"
) -> NeedleCase | None:
    """Validate the needle case independently of the other case shapes."""

    path = prefix
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None

    _walk_unknown(value, _NEEDLE_KEYS, path, errors)
    needle = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(needle, path, "id", errors)
    filler = _required_string(needle, path, "filler", errors)
    planted = _required_string(needle, path, "planted", errors)
    question = _required_string(needle, path, "question", errors)
    expected = _required_string(needle, path, "expected", errors)
    depth_path = _path(path, "depth")
    if "depth" not in needle:
        errors.append(_error(depth_path, "missing required key"))
        depth = None
    else:
        value_depth = needle["depth"]
        if type(value_depth) is not float or not 0.0 < value_depth < 1.0:
            errors.append(
                _error(depth_path, f"expected a float strictly between 0 and 1 (got {_kind(value_depth)})")
            )
            depth = None
        else:
            depth = value_depth
    if (
        len(errors) != start
        or case_id is None
        or filler is None
        or planted is None
        or question is None
        or expected is None
        or depth is None
    ):
        return None
    if expected not in planted:
        errors.append(_error(_path(path, "expected"), "must be a substring of planted"))
        return None
    return NeedleCase(
        id=case_id,
        filler=filler,
        planted=planted,
        question=question,
        expected=expected,
        depth=depth,
    )


def _schema_error(path: str, detail: str, errors: list[SampleError]) -> None:
    errors.append(_error(path, detail))


def _check_schema_node(
    schema: object,
    path: str,
    errors: list[SampleError],
    *,
    top_level: bool,
) -> None:
    if not isinstance(schema, Mapping):
        _schema_error(path, "expected a mapping", errors)
        return

    for key in schema:
        if not isinstance(key, str) or key not in _SCHEMA_KEYS:
            _schema_error(_path(path, key), "unsupported schema keyword", errors)

    schema_type = schema.get("type")
    object_keywords = ("properties", "required", "additionalProperties")
    if top_level:
        if schema_type != "object":
            _schema_error(_path(path, "type"), "top-level schema type must be object", errors)
    elif "type" in schema and (
        not isinstance(schema_type, str) or schema_type not in _SCHEMA_TYPES
    ):
        _schema_error(_path(path, "type"), "unsupported schema type", errors)
    elif schema_type != "object" and any(key in schema for key in object_keywords):
        _schema_error(_path(path, "type"), "object keywords require type object", errors)

    properties = schema.get("properties")
    if "properties" in schema:
        if not isinstance(properties, Mapping):
            _schema_error(_path(path, "properties"), "expected a mapping", errors)
        else:
            for name, child in properties.items():
                if not isinstance(name, str):
                    _schema_error(_path(_path(path, "properties"), name), "property name must be a string", errors)
                _check_schema_node(
                    child,
                    _path(_path(path, "properties"), name),
                    errors,
                    top_level=False,
                )

    required = schema.get("required")
    if "required" in schema:
        if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
            _schema_error(_path(path, "required"), "expected a list of strings", errors)
        elif isinstance(properties, Mapping):
            for name in required:
                if name not in properties:
                    _schema_error(
                        _path(_path(path, "required"), name),
                        "required name is missing from properties",
                        errors,
                    )

    if "additionalProperties" in schema and schema["additionalProperties"] is not False:
        _schema_error(
            _path(path, "additionalProperties"),
            "additionalProperties must be false",
            errors,
        )

    if "items" in schema:
        items = schema["items"]
        if not isinstance(items, Mapping):
            _schema_error(_path(path, "items"), "expected a mapping", errors)
        else:
            _check_schema_node(items, _path(path, "items"), errors, top_level=False)

    if "enum" in schema and not isinstance(schema["enum"], list):
        _schema_error(_path(path, "enum"), "expected a list", errors)

    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            _schema_error(_path(path, key), "expected a non-negative integer", errors)
    for key in ("minimum", "maximum"):
        if key in schema and (
            isinstance(schema[key], bool) or not isinstance(schema[key], (int, float))
        ):
            _schema_error(_path(path, key), "expected a number", errors)


def check_schema(schema: object, path: str, errors: list[SampleError]) -> None:
    """Append refusals for keywords and shapes outside the supported schema subset."""

    _check_schema_node(schema, path, errors, top_level=True)


def _validate_structured(
    value: object, errors: list[SampleError], prefix: str = "structured"
) -> StructuredCase | None:
    """Validate the structured case and its exact JSON-schema subset."""

    path = prefix
    if not isinstance(value, Mapping):
        errors.append(_error(path, f"expected a mapping (got {_kind(value)})"))
        return None
    _walk_unknown(value, _STRUCTURED_KEYS, path, errors)
    structured = cast(Mapping[object, object], value)
    start = len(errors)
    case_id = _required_string(structured, path, "id", errors)
    prompt = _required_string(structured, path, "prompt", errors)
    schema_name = _required_string(structured, path, "schema_name", errors)
    if "schema" not in structured:
        errors.append(_error(_path(path, "schema"), "missing required key"))
        schema = None
    elif not isinstance(structured["schema"], Mapping):
        errors.append(_error(_path(path, "schema"), "expected a mapping"))
        schema = None
    else:
        schema = cast(Mapping[str, object], structured["schema"])
        check_schema(schema, _path(path, "schema"), errors)
    if len(errors) != start or case_id is None or prompt is None or schema_name is None or schema is None:
        return None
    return StructuredCase(case_id, prompt, schema_name, schema)


def _validate_plan(
    value: object, errors: list[SampleError], prefix: str = "plan"
) -> PlanCase | None:
    """Validate the query-plan case and its expected counts by profile."""

    if not isinstance(value, Mapping):
        errors.append(_error(prefix, f"expected a mapping (got {_kind(value)})"))
        return None

    start = len(errors)
    _walk_unknown(value, _PLAN_KEYS, prefix, errors)
    case_id = _required_case_id(value, prefix, errors)
    message = _required_string(value, prefix, "message", errors)
    if message is not None and not message.strip():
        errors.append(_error(_path(prefix, "message"), "expected a non-empty string"))

    counts_path = _path(prefix, "sub_queries")
    sub_queries: dict[str, int] = {}
    if "sub_queries" not in value:
        errors.append(_error(counts_path, "missing required key"))
    elif not isinstance(counts := value["sub_queries"], Mapping) or not counts:
        errors.append(_error(counts_path, "expected a non-empty mapping"))
    else:
        for profile, count in counts.items():
            if not isinstance(profile, str) or not profile.strip():
                errors.append(_error(counts_path, "expected non-empty string profile names"))
            elif type(count) is not int or not PLAN_MIN_SUB_QUERIES <= count <= PLAN_MAX_SUB_QUERIES:
                got = count if type(count) is int else _kind(count)
                errors.append(_error(
                    _path(counts_path, profile),
                    f"expected an integer from {PLAN_MIN_SUB_QUERIES} to {PLAN_MAX_SUB_QUERIES} (got {got})",
                ))
            else:
                sub_queries[profile] = count

    if len(errors) != start or case_id is None or message is None:
        return None
    return PlanCase(case_id, message, sub_queries)


ADDITIONAL_PROPERTY: Final = "<additional-property>"


def _pointer(path: str, key: object) -> str:
    rendered = str(key).replace("~", "~0").replace("/", "~1")
    return f"{path}/{rendered}"


def _is_number(value: object) -> TypeGuard[int | float]:
    """A JSON number: an int or float that is not a bool."""

    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _enum_contains(value: object, choices: list[object]) -> bool:
    """Whether *value* equals a choice: the same type, or both JSON numbers."""

    for choice in choices:
        if type(value) is type(choice) and value == choice:
            return True
        if _is_number(value) and _is_number(choice) and value == choice:
            return True
    return False


def validate(instance: object, schema: Mapping[str, object]) -> tuple[str, ...]:
    """Return JSON-pointer-like paths for every violation of *schema*.

    Every segment is a schema-known name, an array index, or the
    ``ADDITIONAL_PROPERTY`` marker, so no path carries the instance's text.
    """

    violations: list[str] = []

    def visit(value: object, node: Mapping[str, object], path: str) -> None:
        schema_type = node.get("type")
        matches = (
            schema_type is None
            or (schema_type == "object" and isinstance(value, Mapping))
            or (schema_type == "array" and isinstance(value, list))
            or (schema_type == "string" and isinstance(value, str))
            or (schema_type == "integer" and type(value) is int)
            or (schema_type == "number" and _is_number(value))
            or (schema_type == "boolean" and isinstance(value, bool))
        )
        if not matches:
            violations.append(path)
            return

        choices = node.get("enum")
        if isinstance(choices, list) and not _enum_contains(value, choices):
            violations.append(path)

        if isinstance(value, Mapping):
            properties = node.get("properties")
            if not isinstance(properties, Mapping):
                properties = {}
            required = node.get("required")
            if isinstance(required, list):
                for name in required:
                    if isinstance(name, str) and name not in value:
                        violations.append(_pointer(path, name))
            for name, child in properties.items():
                if isinstance(name, str) and name in value and isinstance(child, Mapping):
                    visit(value[name], child, _pointer(path, name))
            if node.get("additionalProperties") is False:
                # An unknown key is text the model chose: the path names its
                # presence, never the key itself.
                for name in value:
                    if name not in properties:
                        violations.append(_pointer(path, ADDITIONAL_PROPERTY))

        if isinstance(value, list):
            minimum = node.get("minItems")
            maximum = node.get("maxItems")
            if isinstance(minimum, int) and len(value) < minimum:
                violations.append(path)
            if isinstance(maximum, int) and len(value) > maximum:
                violations.append(path)
            items = node.get("items")
            if isinstance(items, Mapping):
                for index, item in enumerate(value):
                    visit(item, items, _pointer(path, index))

        if isinstance(value, str):
            minimum = node.get("minLength")
            maximum = node.get("maxLength")
            if isinstance(minimum, int) and len(value) < minimum:
                violations.append(path)
            if isinstance(maximum, int) and len(value) > maximum:
                violations.append(path)

        if _is_number(value):
            minimum = node.get("minimum")
            maximum = node.get("maximum")
            if isinstance(minimum, (int, float)) and value < minimum:
                violations.append(path)
            if isinstance(maximum, (int, float)) and value > maximum:
                violations.append(path)

    visit(instance, schema, "")
    return tuple(violations)


def _validate_document(
    document: object,
) -> tuple[
    NeedleCase | None,
    StructuredCase | None,
    PlanCase | None,
    SmokeCase | None,
    FrontendSection | None,
    tuple[ResearchCase, ...] | None,
    SupportingSection | None,
    tuple[SampleError, ...],
]:
    if not isinstance(document, Mapping):
        return None, None, None, None, None, None, None, (
            _error("document", f"expected a mapping (got {_kind(document)})"),
        )

    errors: list[SampleError] = []
    _walk_unknown(document, _ROOT_KEYS, "", errors)
    root = cast(Mapping[object, object], document)

    if "version" not in root:
        errors.append(_error("version", "missing required key"))
    elif type(root["version"]) is not int or root["version"] != 1:
        errors.append(_error("version", f"expected integer 1 (got {_kind(root['version'])})"))

    if "needle" not in root:
        errors.append(_error("needle", "missing required key"))
        needle = None
    else:
        needle = _validate_needle(root["needle"], errors, "needle")

    if "structured" not in root:
        errors.append(_error("structured", "missing required key"))
        structured = None
    else:
        structured = _validate_structured(root["structured"], errors, "structured")

    if "plan" not in root:
        errors.append(_error("plan", "missing required key"))
        plan = None
    else:
        plan = _validate_plan(root["plan"], errors, "plan")

    if "smoke" not in root:
        errors.append(_error("smoke", "missing required key"))
        smoke = None
    else:
        smoke = _validate_smoke(root["smoke"], errors, "smoke")

    if "frontend" not in root:
        errors.append(_error("frontend", "missing required key"))
        frontend = None
    else:
        frontend = _validate_frontend(root["frontend"], errors, "frontend")

    if "research" not in root:
        errors.append(_error("research", "missing required key"))
        research = None
    else:
        research = _validate_research(root["research"], errors)

    if "supporting" not in root:
        errors.append(_error("supporting", "missing required key"))
        supporting = None
    else:
        supporting = _validate_supporting(root["supporting"], errors)

    if (
        errors
        or needle is None
        or structured is None
        or plan is None
        or smoke is None
        or frontend is None
        or research is None
        or supporting is None
    ):
        return None, None, None, None, None, None, None, tuple(errors)
    return needle, structured, plan, smoke, frontend, research, supporting, ()


def render_errors(errors: Sequence[SampleError]) -> str:
    """Render one refusal per line, with each corrective action last."""

    return "\n".join(
        f"{' '.join(error.problem.splitlines())} Fix: {error.fix}" for error in errors
    )


def load_sample(path: PathLike, *, host: Host) -> SampleLoadResult:
    """Read and validate an engine-verification sample through *host*."""

    try:
        text = host.read_text(path)
    except FileNotFoundError:
        return SampleLoadResult(
            errors=(SampleError(None, f"sample file is missing: {path}", _fix()),)
        )
    except UnicodeDecodeError:
        return SampleLoadResult(
            errors=(SampleError(None, f"sample file is not valid UTF-8: {path}", _fix()),)
        )
    except OSError as exc:
        return SampleLoadResult(
            errors=(SampleError(None, f"sample file is unreadable: {path} ({exc})", _fix()),)
        )

    try:
        document = yaml.load(text, Loader=SampleLoader)
    except _DuplicateKeyError as exc:
        return SampleLoadResult(errors=(SampleError(None, f"sample has a {exc}", _fix()),))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = getattr(mark, "line", None)
        location = f" at line {line + 1}" if isinstance(line, int) else ""
        return SampleLoadResult(
            errors=(
                SampleError(
                    None,
                    f"sample has a YAML parse error{location}: {exc}",
                    _fix(),
                ),
            )
        )

    needle, structured, plan, smoke, frontend, research, supporting, errors = _validate_document(document)
    if errors:
        return SampleLoadResult(errors=errors)
    assert (
        needle is not None
        and structured is not None
        and plan is not None
        and smoke is not None
        and frontend is not None
        and research is not None
        and supporting is not None
    )
    return SampleLoadResult(
        sample=Sample(
            smoke=smoke,
            needle=needle,
            structured=structured,
            plan=plan,
            frontend=frontend,
            research=research,
            supporting=supporting,
            sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
    )


def blocks_for(target_tokens: int, per_block_tokens: int, overhead_tokens: int) -> int:
    """Return the smallest positive block count for a token target estimate."""

    if per_block_tokens <= 0:
        raise ValueError("per_block_tokens must be positive")
    return max(1, math.ceil((target_tokens - overhead_tokens) / per_block_tokens))


def build_needle_prompt(case: NeedleCase, blocks: int) -> list[dict[str, str]]:
    """Build a numbered, depth-planted chat prompt for *case*."""

    block_count = max(1, blocks)
    paragraphs = [
        f"Paragraph {number}. {case.filler}" for number in range(1, block_count + 1)
    ]
    planted_after = max(1, min(block_count, round(case.depth * block_count)))
    paragraphs.insert(planted_after, case.planted)
    paragraphs.append(case.question)
    return [{"role": "user", "content": "\n".join(paragraphs)}]


def build_evidence(case: ResearchCase, lockfile_label: str) -> dict[str, object]:
    """Build the frozen evidence object for this case and corpus label."""

    return {"lockfiles": [lockfile_label], "passages": [dict(passage) for passage in case.passages]}


def build_throughput_texts(case: EmbedThroughputCase) -> tuple[str, ...]:
    """Build distinct texts with paragraph numbers running across the batch."""

    return _numbered_texts(case.filler, case.paragraphs, case.inputs)


def build_embed_query(instruction: str, query: str, run_token: str) -> str:
    """Build an instructed embedding query with the run token at its head."""

    return f"Instruct: {instruction}\nQuery: {run_token} {query}"


def build_rerank_query(query: str, run_token: str) -> str:
    """Prefix a timed reranker query with its run token."""

    return f"{run_token} {query}"


def build_rerank_documents(filler: str, paragraphs: int, inputs: int) -> tuple[str, ...]:
    """Build distinct documents with paragraph numbers running across the batch."""

    return _numbered_texts(filler, paragraphs, inputs)


def _numbered_texts(filler: str, paragraphs: int, inputs: int) -> tuple[str, ...]:
    return tuple(
        "\n".join(
            f"Paragraph {number}. {filler}"
            for number in range(index * paragraphs + 1, (index + 1) * paragraphs + 1)
        )
        for index in range(inputs)
    )
