"""Release layout, deterministic identity, and convergence of the matters generation."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Literal

from gideon.host import derivedstores, models, report
from gideon.host.corpus.snapshots import retry_fix
from gideon.host.index import aliases, build, record
from gideon.host.index.generations import valid_generation_name
from gideon.host.render import worker
from gideon.host.render.opensearch import OPENSEARCH_PASSWORD_SECRET_NAME
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

# exempt: the layout number is an identity, moved with the store bodies.
LAYOUT_NUMBER: Final = 1


def generation_name(space_id: str) -> str:
    """Name the release's matters generation in the profile's embedding space."""

    name = f"{worker.UPLOAD_COLLECTION_NAMES[0]}__m{LAYOUT_NUMBER}__{space_id}"
    if not valid_generation_name(name):
        raise ValueError(
            "Invalid matters generation name. Fix: use a lowercase embedding space id "
            "within the index name byte limit."
        )
    return name


def inputs_hash(space_id: str) -> str:
    """Hash the collection, layout number, and embedding space in canonical lines."""

    text = "\n".join((worker.UPLOAD_COLLECTION_NAMES[0], str(LAYOUT_NUMBER), space_id, ""))
    return hashlib.sha256(text.encode()).hexdigest()


# The worker's citation analyzer is shared by contract with the host layout.
_CITATION_FORMS: Final = (
    ("§§", "sections"), ("§", "section"),
    ("U.S.C.", "usc"), ("C.F.R.", "cfr"), ("U.S.S.G.", "ussg"),
    ("Fed. R. Crim. P.", "fedrcrimp"), ("Fed. R. Civ. P.", "fedrcivp"),
    ("Fed. R. App. P.", "fedrappp"), ("Fed. R. Evid.", "fedrevid"),
)
INDEX_BODY: Final[dict[str, Any]] = {
    "settings": {
        "number_of_shards": 1,
        "refresh_interval": "1s",
        "translog.durability": "request",
        "analysis": {
            "char_filter": {"citation_forms": {
                "type": "mapping",
                "mappings": [rf"{form} => \u0020{token}\u0020" for form, token in _CITATION_FORMS],
            }},
            "analyzer": {"citation": {
                "type": "custom", "char_filter": ["citation_forms"],
                "tokenizer": "standard", "filter": ["lowercase"],
            }},
        },
    },
    "mappings": {
        "dynamic": "strict", "_meta": {"layout_number": LAYOUT_NUMBER},
        "properties": {
            "text": {"type": "text", "analyzer": "citation"},
            **{key: {"type": "keyword"} for key in (
                "kb_id", "chunk_id", "doc_id", "content_hash",
                "doc_type", "profile", "section_type", "dupe_cluster",
            )},
            **{key: {"type": "integer"} for key in ("ordinal", "char_start", "char_end", "token_count")},
            "boilerplate": {"type": "boolean"},
        },
    },
}


def collection_body(dimensions: int) -> dict[str, Any]:
    """Create the vector configuration with the profile's vector width."""

    # E78 starting value: per-tenant graphs and an int8 copy in memory.
    return {
        "vectors": {"size": dimensions, "distance": "Cosine", "datatype": "float16", "on_disk": True},
        "hnsw_config": {"m": 0, "payload_m": 16, "ef_construct": 100},
        "quantization_config": {"scalar": {"type": "int8", "always_ram": True}},
    }


PAYLOAD_INDEXES: Final[dict[str, str | dict[str, str | bool]]] = {
    "kb_id": {"type": "keyword", "is_tenant": True},
    **dict.fromkeys(("doc_id", "doc_type", "profile", "section_type", "dupe_cluster"), "keyword"),
}


@dataclass(frozen=True, slots=True)
class EnsureResult:
    """The generation's convergence outcome and any refusal."""

    name: str | None
    outcome: Literal["created", "live", "building", "refused"]
    problem: Problem | None = None

    @property
    def clause(self) -> str:
        """The stores stage's description of the outcome."""

        subject = f"matters {self.name}" if self.name is not None else "matters"
        detail = {
            "created": "created and live",
            "live": "live, aliases converged",
            "building": "building, another generation is live",
            "refused": "refused",
        }[self.outcome]
        return f"{subject}: {detail}"


def _contains(actual: object, expected: Mapping[str, object]) -> bool:
    """Match the release's keys while allowing store defaults."""

    if not isinstance(actual, Mapping):
        return False
    for key, value in expected.items():
        if key not in actual:
            return False
        if isinstance(value, Mapping):
            if not _contains(actual[key], value):
                return False
        elif type(actual[key]) is not type(value) or actual[key] != value:
            return False
    return True


def _configuration_matches(info: derivedstores.QdrantCollection, body: Mapping[str, object]) -> bool:
    return _contains(info.config, {
        "params": {"vectors": body["vectors"]},
        **{key: value for key, value in body.items() if key != "vectors"},
    })


def _payload_matches(actual: object, expected: str | Mapping[str, object]) -> bool:
    if isinstance(expected, str):
        return _contains(actual, {"data_type": expected})
    return _contains(actual, {
        "data_type": expected["type"],
        "params": {key: value for key, value in expected.items() if key != "type"},
    })


def _absent_fix(retry: str) -> str:
    # A restore rewinds the record as well, so the operator chooses its set.
    return (
        "Follow docs/runbooks/backup-restore.md §4 to put the stores back from a set you choose; "
        f"its level step demotes a generation a store lacks. Then run {retry} again."
    )


def _live_presence(host: Host, rendered_dir: PathLike, name: str, fix: str) -> Problem | None:
    """Refuse a live generation either store lacks, whatever its layout."""

    password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
    if isinstance(password, Problem):
        return password
    key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
    if isinstance(key, Problem):
        return key
    lexical = derivedstores.opensearch_layout_number(host, rendered_dir, password, name)
    if isinstance(lexical, Problem):
        return lexical
    dense = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
    if isinstance(dense, Problem):
        return dense
    absent = ", ".join(store for store, value in (("opensearch", lexical), ("qdrant", dense)) if value is None)
    return Problem(f"{name}: live generation absent in {absent}", fix) if absent else None


def _ensure_stores(
    host: Host, rendered_dir: PathLike, name: str, state: str, dimensions: int, command_path: str,
    *, repair_fix: str | None = None,
) -> Problem | None:
    password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
    if isinstance(password, Problem):
        return password
    key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
    if isinstance(key, Problem):
        return key
    layout = derivedstores.opensearch_layout_number(host, rendered_dir, password, name)
    if isinstance(layout, Problem):
        return layout
    info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
    if isinstance(info, Problem):
        return info

    retry = report.command(command_path)
    layout_fix = repair_fix or (
        f"Run {report.command(f'index report {name}')} and restore the recorded store layout, "
        f"then run {retry} again."
    )
    body = collection_body(dimensions)
    if state == "live" and (layout is None or info is None):
        absent = ", ".join(store for store, value in (("opensearch", layout), ("qdrant", info)) if value is None)
        return Problem(
            f"{name}: live generation absent in {absent}",
            repair_fix or _absent_fix(retry),
        )
    if layout is not None and layout != LAYOUT_NUMBER:
        return Problem(f"{name}: opensearch layout number differs", layout_fix)
    if info is not None and not _configuration_matches(info, body):
        return Problem(f"{name}: qdrant configuration differs", layout_fix)

    if layout is None:
        problem = derivedstores.create_opensearch_index(host, rendered_dir, password, name, INDEX_BODY)
        if problem is not None:
            return problem
    if info is None:
        problem = derivedstores.create_qdrant_collection(host, rendered_dir, key, name, body)
        if problem is not None:
            return problem
        info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
        if isinstance(info, Problem):
            return info
        if info is None or not _configuration_matches(info, body):
            return Problem(f"{name}: qdrant configuration could not be confirmed", layout_fix)

    missing = []
    for field, expected in PAYLOAD_INDEXES.items():
        if field not in info.payload_schema:
            missing.append(field)
        elif not _payload_matches(info.payload_schema[field], expected):
            return Problem(f"{name}: qdrant payload index {field} differs", layout_fix)
    if state == "live" and missing:
        return Problem(f"{name}: qdrant payload indexes absent: {', '.join(missing)}", layout_fix)
    for field in missing:
        problem = derivedstores.create_qdrant_payload_index(
            host, rendered_dir, key, name, field, PAYLOAD_INDEXES[field],
        )
        if problem is not None:
            return problem
    if state == "building":
        info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
        if isinstance(info, Problem):
            return info
        if info is None or not _configuration_matches(info, body):
            return Problem(f"{name}: qdrant configuration could not be confirmed", layout_fix)
        for field, expected in PAYLOAD_INDEXES.items():
            if not _payload_matches(info.payload_schema.get(field), expected):
                return Problem(f"{name}: qdrant payload index {field} could not be confirmed", layout_fix)
    return None


def ensure_generation(
    host: Host, rendered_dir: PathLike, checkout: Path, site_path: PathLike, *, command_path: str = "apply",
    profile: models.HardwareProfile | None = None,
    retry_command: str | None = None,
    repair_fix: str | None = None,
) -> EnsureResult:
    """Converge the release's empty generation and its live aliases."""

    name: str | None = None
    retry = report.command(command_path)

    def refuse(problem: Problem) -> EnsureResult:
        if retry not in problem.fix and (retry_command is None or retry_command not in problem.fix):
            problem = replace(problem, fix=retry_fix(problem.fix, command_path=command_path))
        if retry_command is not None:
            problem = replace(problem, fix=problem.fix.replace(retry, retry_command))
        return EnsureResult(name, "refused", problem)

    selected = profile if profile is not None else build.selected_profile(host, checkout, site_path, command_path)
    if isinstance(selected, Problem):
        return refuse(selected)
    space = selected.embedding_space
    if space is None:
        return refuse(Problem("the selected profile has no embedding space", "Restore the embedding space in models.lock."))
    try:
        name = generation_name(space.id)
    except ValueError:
        return refuse(Problem("invalid matters generation name", "Restore a valid embedding space id in models.lock."))

    collection = worker.UPLOAD_COLLECTION_NAMES[0]
    digest = inputs_hash(space.id)
    rows = record.read_generations(host, rendered_dir, command_path=command_path)
    if isinstance(rows, Problem):
        return refuse(rows)
    matters_rows = [row for row in rows if row.collection == collection]
    live = [row for row in matters_rows if row.state == "live"]
    if len(live) > 1:
        return refuse(Problem(
            f"collection {collection} has multiple live generations",
            repair_fix or f"Run {report.command('index report')} and restore a single live generation for {collection}.",
        ))
    state_fix = repair_fix or f"Run {report.command(f'index report {name}')} to read its identity and state."
    matching = [row for row in matters_rows if row.gen_id == name or row.inputs_hash == digest]
    if matching:
        row = matching[0]
        if len(matching) != 1 or (row.gen_id, row.inputs_hash, row.embedding_space) != (name, digest, space.id):
            return refuse(Problem(f"{name}: generation identity differs", state_fix))
        state = row.state
    else:
        written = record.write_matters_building(
            host, rendered_dir, name, digest, space.id, command_path=command_path,
        )
        if isinstance(written, Problem):
            return refuse(written)
        state = written.state
    if state not in ("building", "live"):
        return refuse(Problem(f"{name}: generation is {state}", state_fix))

    problem = _ensure_stores(host, rendered_dir, name, state, space.dimensions, command_path, repair_fix=repair_fix)
    if problem is not None:
        return refuse(problem)
    outcome: Literal["created", "live", "building"] = "live"
    serving = name
    if state == "building" and live:
        # The new layout waits for its fill; the recorded live generation keeps serving.
        serving, outcome = live[0].gen_id, "building"
        problem = _live_presence(host, rendered_dir, serving, repair_fix or _absent_fix(retry))
        if problem is not None:
            return refuse(problem)
    elif state == "building":
        promoted = record.make_matters_live(host, rendered_dir, name, command_path=command_path)
        if isinstance(promoted, Problem):
            return refuse(promoted)
        if promoted.state == "building":
            return EnsureResult(name, "building")
        if promoted.state != "live":
            return refuse(Problem(f"{name}: generation is {promoted.state}", state_fix))
        outcome = "created"

    targets = aliases.read_aliases(host, rendered_dir, collection, command_path=command_path)
    if isinstance(targets, Problem):
        return refuse(replace(targets, problem=f"{name}: could not read store aliases"))
    lexical = aliases.point_alias(
        host, rendered_dir, "lexical", collection, serving, targets.lexical, command_path=command_path,
    )
    if isinstance(lexical, Problem):
        return refuse(replace(lexical, problem=f"{name}: could not point the lexical alias"))
    dense = aliases.point_alias(
        host, rendered_dir, "dense", collection, serving, targets.dense, command_path=command_path,
    )
    if isinstance(dense, Problem):
        return refuse(replace(dense, problem=f"{name}: could not point the dense alias"))
    return EnsureResult(name, outcome)
