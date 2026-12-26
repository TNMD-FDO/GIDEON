"""Deterministic identity and convergence of the matters generation."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from gideon.host import derivedstores, models, report
from gideon.host.corpus.snapshots import retry_fix
from gideon.host.index import aliases, bindingcheck, build, record
from gideon.host.index.generations import valid_generation_name
from gideon.host.index.matterslayout import (
    COLLECTION_NAME,
    INDEX_BODY,
    LAYOUT_NUMBER,
    PAYLOAD_INDEXES,
    collection_body,
)
from gideon.host.render.opensearch import OPENSEARCH_PASSWORD_SECRET_NAME
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

_REPAIR_PATH = "index level --repair"


def generation_name(space_id: str) -> str:
    """Name the release's matters generation in the profile's embedding space."""

    name = f"{COLLECTION_NAME}__m{LAYOUT_NUMBER}__{space_id}"
    if not valid_generation_name(name):
        raise ValueError(
            "Invalid matters generation name. Fix: use a lowercase embedding space id "
            "within the index name byte limit."
        )
    return name


def inputs_hash(space_id: str) -> str:
    """Hash the collection, layout number, and embedding space in canonical lines."""

    text = "\n".join((COLLECTION_NAME, str(LAYOUT_NUMBER), space_id, ""))
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class EnsureResult:
    """The generation's convergence outcome and any refusal."""

    name: str | None
    outcome: Literal["created", "made-live", "live", "building", "held", "refused"]
    problem: Problem | None = None
    points: bindingcheck.BindingReport | None = None
    held_problem: Problem | None = None

    @property
    def clause(self) -> str:
        """The stores stage's description of the outcome."""

        subject = f"matters {self.name}" if self.name is not None else "matters"
        detail = {
            "created": "created and live",
            "made-live": "made live",
            "live": "live, aliases converged",
            "building": "building, another generation is live",
            "held": "held, points unchecked",
            "refused": "refused",
        }[self.outcome]
        if self.points is not None:
            detail += f"; {bindingcheck.binding_clause(self.points)}"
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
    carry_check: bool = False,
    unchecked_marker: Path | None = None,
) -> EnsureResult:
    """Check the release's building generation before it can serve, then converge its aliases."""

    name: str | None = None
    points: bindingcheck.BindingReport | None = None
    retry = report.command(command_path)

    def refuse(problem: Problem) -> EnsureResult:
        if retry not in problem.fix and (retry_command is None or retry_command not in problem.fix):
            problem = replace(problem, fix=retry_fix(problem.fix, command_path=command_path))
        if retry_command is not None:
            problem = replace(problem, fix=problem.fix.replace(retry, retry_command))
        return EnsureResult(name, "refused", problem, points=points)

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

    collection = COLLECTION_NAME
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
    if unchecked_marker is not None and live and host.exists(unchecked_marker):
        # A restore that stopped before its level step left a row live, of
        # this layout or another, and no check has read it since.
        holding = record.hold_matters(host, rendered_dir, live[0].gen_id, command_path=command_path)
        if isinstance(holding, Problem):
            return refuse(holding)
        matters_rows = [holding if row.gen_id == holding.gen_id else row for row in matters_rows]
        live = []
    state_fix = repair_fix or f"Run {report.command(f'index report {name}')} to read its identity and state."
    matching = [row for row in matters_rows if row.gen_id == name or row.inputs_hash == digest]
    state = "building"
    created = False
    if matching:
        row = matching[0]
        if len(matching) != 1 or (row.gen_id, row.inputs_hash, row.embedding_space) != (name, digest, space.id):
            return refuse(Problem(f"{name}: generation identity differs", state_fix))
        state = row.state
    if state == "building" and not live:
        # A held layout may still own all the points. There is no cross-layout fill.
        for other in matters_rows:
            if other.state == "building" and other.gen_id != name:
                return refuse(Problem(
                    f"{name}: another matters generation is building ({other.gen_id}) and none is live",
                    f"Run {report.command('index report')} and restore the release matching the held generation.",
                ))
    if not matching:
        written = record.write_matters_building(
            host, rendered_dir, name, digest, space.id, command_path=command_path,
        )
        if isinstance(written, Problem):
            return refuse(written)
        state = written.state
        created = written.outcome == "created"
    if state not in ("building", "live"):
        return refuse(Problem(f"{name}: generation is {state}", state_fix))

    problem = _ensure_stores(host, rendered_dir, name, state, space.dimensions, command_path, repair_fix=repair_fix)
    if problem is not None:
        return refuse(problem)
    outcome: Literal["created", "made-live", "live", "building"] = "live"
    serving = name
    if state == "building" and live:
        # The new layout waits for its fill; the recorded live generation keeps serving.
        serving, outcome = live[0].gen_id, "building"
        problem = _live_presence(host, rendered_dir, serving, repair_fix or _absent_fix(retry))
        if problem is not None:
            return refuse(problem)
    elif state == "building":
        checked = bindingcheck.repair(host, rendered_dir, name, command_path=command_path)
        if isinstance(checked, Problem):
            if carry_check:
                return EnsureResult(name, "held", held_problem=checked)
            return refuse(checked)
        points = checked
        promoted = record.make_matters_live(host, rendered_dir, name, command_path=command_path)
        if isinstance(promoted, Problem):
            return refuse(promoted)
        if promoted.state == "building":
            return EnsureResult(name, "building", points=points)
        if promoted.state != "live":
            return refuse(Problem(f"{name}: generation is {promoted.state}", state_fix))
        outcome = "created" if created else "made-live"

    def unfinished(problem: Problem) -> EnsureResult:
        # Once this run has made the generation live, a plain apply would skip
        # the check and the ask, so only the repair finishes what is owed.
        if points is None:
            return refuse(problem)
        if repair_fix is not None:
            return refuse(replace(problem, fix=repair_fix))
        repair = report.command(_REPAIR_PATH)
        fix = problem.fix.replace(f"{retry} again", repair).replace(retry, repair)
        if repair not in fix:
            fix = f"{fix.rstrip('.')}, then run {repair}."
        if retry != repair:
            fix += f" Then run {retry} again."
        return EnsureResult(name, "refused", replace(problem, fix=fix), points=points)

    targets = aliases.read_aliases(host, rendered_dir, collection, command_path=command_path)
    if isinstance(targets, Problem):
        return unfinished(replace(targets, problem=f"{name}: could not read store aliases"))
    lexical = aliases.point_alias(
        host, rendered_dir, "lexical", collection, serving, targets.lexical, command_path=command_path,
    )
    if isinstance(lexical, Problem):
        return unfinished(replace(lexical, problem=f"{name}: could not point the lexical alias"))
    dense = aliases.point_alias(
        host, rendered_dir, "dense", collection, serving, targets.dense, command_path=command_path,
    )
    if isinstance(dense, Problem):
        return unfinished(replace(dense, problem=f"{name}: could not point the dense alias"))
    if points is not None:
        asked = bindingcheck.ask(host, rendered_dir, points, command_path=_REPAIR_PATH)
        if isinstance(asked, Problem):
            return unfinished(asked)
        points = asked
        if unchecked_marker is not None:
            try:
                host.unlink(unchecked_marker, missing_ok=True)
            except OSError as exc:
                return refuse(Problem(
                    f"{name}: could not clear the unchecked mark ({type(exc).__name__})",
                    "Check that /etc/gideon is writable.",
                ))
    return EnsureResult(name, outcome, points=points)
