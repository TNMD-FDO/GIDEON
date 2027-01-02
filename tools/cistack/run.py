"""Run stages against the CI sibling whose containers mount the last converged checkout."""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
import time
from argparse import Namespace
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Final, Protocol, cast
from uuid import uuid4

import yaml  # type: ignore[import-untyped]

from gideon.evaluation import command as evaluation_command
from gideon.evaluation import datafile
from gideon.host import (
    apply,
    backuplock,
    cas,
    derivedstores,
    nogpu,
    owui,
    render,
    report,
    secrets,
    servedpins,
    siblingtree,
    site,
    stack,
    stages,
    stores,
)
from gideon.host.images import load_image_lock
from gideon.host.index import matters, record
from gideon.host.index.lexical import live_index_job
from gideon.host.index.record import read_generations, read_manifest_rows
from gideon.host.index.sample import SAMPLE_SUFFIX
from gideon.host.lock import load_host_lock
from gideon.host.models import load_models_lock
from gideon.host.render import ARTIFACTS
from gideon.host.render.api import (
    API_COURTS_PATH,
    API_HEALTH_PATH,
    API_INSTRUCTION_PATH,
    API_MOUNT_TARGET,
    API_SERVICE_NAME,
)
from gideon.host.render.ci import (
    CI_CAS_ROOT,
    CI_CASELAW_CAS_ROOT,
    CI_OPENSEARCH_DATA_ROOT,
    CI_OPENSEARCH_RENDERED_DIR,
    CI_PROJECT,
    CI_QDRANT_DATA_ROOT,
    CI_ROOT,
    CI_SECRET_NAMES,
    CI_SKIPPED_SECRETS,
    CI_SPOOL_ROOT,
    CI_STACK,
    CI_WIPE_PATHS,
    CI_WORK_ROOT,
    EMBED_RELAY_SERVICE_NAME,
    RECORD_RELAY_SERVICE_NAME,
    RELAY_SERVICE_NAME,
    RERANK_RELAY_SERVICE_NAME,
    SIBLING_READER_ROLE,
    SIBLING_READER_SECRET_NAME,
    ci_compose_document,
    ci_env_file,
    ci_instruction,
    ci_manifest,
    ci_production_secret_files,
    ci_relays,
)
from gideon.host.render.command import (
    RENDERED_DIRECTORY_MODE,
    load_render_inputs,
    make_directories,
)
from gideon.host.render.compose import STORE_SERVICES, container_name, network_name
from gideon.host.render.courts import ApiCourtsArtifact
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.engine import ENGINE_PORT, INTEGRATION_NETWORK_NAME
from gideon.host.render.opensearch import (
    OPENSEARCH_GID,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_UID,
)
from gideon.host.render.parse import (
    PARSE_CLIENT_DIRECTORY,
    PARSE_GID,
    PARSE_PRIVATE_DIR_MODE,
    PARSE_SPOOL_ROOT_MODE,
    PARSE_UID,
    parse_service_names,
    parse_spool_paths,
)
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.worker import DIR_MODE, WORKER_SERVICE_NAME
from gideon.host.render.yamlout import dump
from gideon.host.report import (
    Problem,
    StageResult,
    command,
    command_detail,
    print_stage,
)
from gideon.host.siblingtree import PUSH_TREE_NAME, TREES_HOME
from gideon.host.steps.command import INSTALL_HOME
from gideon.host.sysio import (
    BoundedOutputHost,
    Host,
    LockingHost,
    LstatHost,
    PathLike,
    ReadBytesHost,
)
from tools.cistack.program import (
    PROGRAM_FIX,
    SERVICES,
    TIMEOUT_SECONDS,
    UP_FIX,
    run_program,
)

CI_SERVICES: Final[tuple[str, ...]] = (
    "postgres",
    "open-webui",
    QDRANT_SERVICE_NAME,
    OPENSEARCH_SERVICE_NAME,
    API_SERVICE_NAME,
    WORKER_SERVICE_NAME,
    *parse_service_names(),
)
_ROOT_FIX: Final = "Run sudo python3 -m tools.cistack <up|smoke|down|status>, then retry."
_UP_COMMAND: Final = "sudo python3 -m tools.cistack up"
_UP_FIX: Final = f"Run {_UP_COMMAND}, then retry."
# gideon.worker.corpuscheck's exit codes, restated since the host imports no
# worker module; a test holds the two equal.
_CORPUS_SIGN_IN_REFUSED: Final = 2
_CORPUS_HOST_UNREACHABLE: Final = 3
_CORPUS_TABLE_REFUSED: Final = 4
_DOWN_ROOT_FIX: Final = "Run sudo python3 -m tools.cistack down, then retry."
_SMOKE_ROOT_FIX: Final = "Run sudo python3 -B -m tools.cistack smoke, then retry."
_SMOKE_FAILED_FIX: Final = "Read the eval run rows above, the gate's first, then retry."
_NETWORK_ABSENT_MARK: Final = "network {} not found"
_BACKUP_LOCK_READ_FIX: Final = "Repair access to the backup lock and the kernel lock table, then retry."
_SIBLING_DOCUMENT_FIX: Final = "Restore read access to the sibling's rendered compose.yaml, then retry."
# Production's render, read for its model pins alone; the sibling's relays
# forward to the model servers it declares.
_PRODUCTION_RENDERED_DIR: Final = Path("/etc/gideon/rendered")
# A source mount from a wrapper's tree copy, the slug its first group.
_TREE_MOUNT: Final = re.compile(
    rf"{re.escape(str(TREES_HOME))}/([A-Za-z0-9._-]+)/[0-9a-f]{{64}}/gideon:{re.escape(API_MOUNT_TARGET)}(?![\w/.-])"
)
_NOGPU_FIX: Final = (
    f"Remove {nogpu.NO_GPU_PATH} on a GPU host, then retry."
)
_RENDER_FIX: Final = "Correct the CI render inputs, then retry."
_FOREIGN_FIX: Final = "Remove or move the foreign file(s), then retry."
_SECRET_FIX: Final = "Correct the CI secrets directory, then retry."
_WIPE_FIX: Final = f"Correct ownership and mode under {CI_ROOT}, then retry."
# Production's `compose down` leaves both shared networks in use by the relays.
_RELAY_REMINDER: Final = (
    "; the relays keep the integration and internal networks in use, so run sudo python3 -m tools.cistack down before a restore or upgrade --rollback"
)
_HEALTH_SCRIPT: Final = (
    "import urllib.request; "
    f"raise SystemExit(urllib.request.urlopen('http://127.0.0.1:{ENGINE_PORT}{API_HEALTH_PATH}', "
    "timeout=4).status != 200)"
)
_OPENSEARCH_ARTIFACTS: Final = tuple(
    artifact for artifact in ARTIFACTS if OPENSEARCH_SERVICE_NAME in artifact.owners
)
_OPENSEARCH_PATHS: Final = tuple(
    PurePosixPath(artifact.relative_path) for artifact in _OPENSEARCH_ARTIFACTS
)
_OPENSEARCH_DIRECTORIES: Final = tuple(
    sorted({path.parent for path in _OPENSEARCH_PATHS}, key=str)
)
_RENDERED_NAMES: Final[frozenset[str]] = frozenset(
    {
        "compose.yaml",
        "open-webui",
        API_SERVICE_NAME,
        PurePosixPath(CI_OPENSEARCH_RENDERED_DIR).name,
    }
)
_DATA_ROOT_NAMES: Final = tuple(
    PurePosixPath(root).name
    for root in (CI_QDRANT_DATA_ROOT, CI_OPENSEARCH_DATA_ROOT, CI_WORK_ROOT, CI_CAS_ROOT, CI_CASELAW_CAS_ROOT)
)
_MAKING_SUFFIX: Final = ".making"
_PERSISTENT_DIRECTORY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "postgres",
        "openwebui",
        "secrets",
        PurePosixPath(CI_SPOOL_ROOT).name,
        *_DATA_ROOT_NAMES,
    }
)
# Each rendered directory and the names the render stage writes inside it.
_RENDERED_DIRECTORY_NAMES: Final[Mapping[str, frozenset[str]]] = {
    "open-webui": frozenset({"env", "manifest.yaml"}),
    API_SERVICE_NAME: frozenset(PurePosixPath(path).name for path in (API_INSTRUCTION_PATH, API_COURTS_PATH)),
    **{
        str(directory): frozenset(
            path.relative_to(directory).parts[0]
            for path in _OPENSEARCH_PATHS
            if path.is_relative_to(directory)
        )
        for directory in _OPENSEARCH_DIRECTORIES
    },
}
_LOCK_ACCESS_FIX: Final = "Repair access to the engine lock, then retry."
_MOUNT_FIX: Final = (
    "Confirm no other session is using the sibling, converge it from this checkout, then retry."
)


class SiblingHost(LockingHost, LstatHost, Protocol):
    """Host operations for locked convergence and inspection of unfinished roots."""


@dataclass(frozen=True, slots=True)
class CiStack:
    """The fixed CI project paths and the checkout that supplies its image code."""

    project_dir: Path
    secrets_dir: Path
    base_url: str
    checkout: Path


@dataclass(frozen=True, slots=True)
class _NetworkReading:
    """The production network refusal and any network Docker reports absent."""

    refusal: StageResult | None
    absent: str | None


def _data_fix() -> str:
    return f"Run {report.command('host provision')}, then retry."


def _network_fix() -> str:
    return report.apply_fix()


def _error_row(name: str, errors: Sequence[object], fallback: str) -> StageResult:
    error = errors[0] if errors else None
    problem = getattr(error, "problem", None) or fallback
    fix = getattr(error, "fix", None) or _RENDER_FIX
    return StageResult(name, False, str(problem), str(fix))


def _root_row(io: Host, command: str) -> StageResult | None:
    if io.geteuid() == 0:
        return None
    fix = {"up": _UP_FIX, "smoke": _SMOKE_ROOT_FIX, "down": _DOWN_ROOT_FIX}.get(
        command, f"Run sudo python3 -m tools.cistack {command}, then retry."
    )
    return StageResult("preconditions", False, "root is required", fix)


def _inspect_networks(io: Host) -> _NetworkReading:
    """Inspect production's networks, distinguishing absence from other failures."""

    for key in (INTEGRATION_NETWORK_NAME, INTERNAL_NETWORK_NAME):
        try:
            network = io.run(["docker", "network", "inspect", network_name(key)])
        except (OSError, subprocess.SubprocessError) as exc:
            return _NetworkReading(
                StageResult(
                    "preconditions", False,
                    f"{key} Docker network could not be inspected: {exc}", _network_fix(),
                ),
                None,
            )
        if network.returncode != 0:
            detail = command_detail(network)
            return _NetworkReading(
                StageResult(
                    "preconditions", False,
                    f"{key} Docker network is unavailable: {detail}", _network_fix(),
                ),
                key if _NETWORK_ABSENT_MARK.format(network_name(key)) in detail else None,
            )
    return _NetworkReading(None, None)


def _preconditions(
    ci_stack: CiStack,
    io: Host,
    *,
    site_path: PathLike,
    lock_detail: str = "",
    inspect_networks: bool = True,
) -> StageResult:
    root = _root_row(io, "up")
    if root is not None:
        return root
    try:
        if nogpu.is_no_gpu_host(io):
            return StageResult(
                "preconditions",
                False,
                "the CI stack needs the production engine on a GPU host",
                _NOGPU_FIX,
            )
        if not io.exists(ci_stack.project_dir):
            return StageResult(
                "preconditions",
                False,
                f"CI data root is missing: {ci_stack.project_dir}",
                _data_fix(),
            )
    except OSError as exc:
        return StageResult(
            "preconditions",
            False,
            f"CI host state could not be inspected: {exc}",
            _data_fix(),
        )

    loaded_site = site.load_site(Path(site_path), host=io)
    if loaded_site.errors or loaded_site.config is None:
        return _error_row(
            "preconditions",
            loaded_site.errors,
            f"site file is unavailable: {site_path}",
        )
    lock_result = load_host_lock(ci_stack.checkout / "host.lock", host=io)
    if lock_result.errors or lock_result.lock is None:
        return _error_row("preconditions", lock_result.errors, "host.lock is unavailable")
    image_result = load_image_lock(ci_stack.checkout / "images.lock", host=io)
    if image_result.errors or image_result.lock is None:
        return _error_row("preconditions", image_result.errors, "images.lock is unavailable")
    models_result = load_models_lock(ci_stack.checkout / "models.lock", host=io)
    if models_result.errors or models_result.lock is None:
        return _error_row("preconditions", models_result.errors, "models.lock is unavailable")

    if inspect_networks:
        reading = _inspect_networks(io)
        if reading.refusal is not None:
            return reading.refusal
    return StageResult(
        "preconditions",
        True,
        "root, render inputs, CI data root, integration network, and internal network are available"
        + (f"; {lock_detail}" if lock_detail else ""),
        "",
    )


def _lock_sleep(seconds: float) -> None:
    """Sleep between engine lock attempts; tests replace this seam."""

    time.sleep(seconds)


def _engine_lock(
    io: LockingHost, command: str
) -> tuple[backuplock.Outcome | None, StageResult]:
    try:
        # A held lock is polled for the bounded wait, then refused as before.
        outcome = backuplock.take_with_wait(
            io,
            command=command,
            now=datetime.now(UTC),
            lock=backuplock.ENGINE_LOCK,
            wait_seconds=backuplock.ENGINE_WAIT_SECONDS,
            poll_seconds=backuplock.ENGINE_POLL_SECONDS,
            sleep=_lock_sleep,
        )
    except OSError as exc:
        return None, StageResult(
            "preconditions", False, f"engine lock could not be taken: {exc}", _LOCK_ACCESS_FIX
        )
    if outcome.state is backuplock.State.REFUSED:
        problem = outcome.problem
        return outcome, StageResult(
            "preconditions",
            False,
            problem.problem if problem is not None else "engine lock is held",
            problem.fix if problem is not None else _LOCK_ACCESS_FIX,
        )
    detail = (
        "engine lock taken"
        if outcome.state is backuplock.State.HELD
        else "engine lock held by this process"
    )
    return outcome, StageResult("preconditions", True, detail, "")


def _release_engine_lock(io: LockingHost, outcome: backuplock.Outcome | None) -> None:
    if outcome is not None and outcome.state is backuplock.State.HELD:
        backuplock.release(io, lock=backuplock.ENGINE_LOCK)


def _backup_lock_row(io: Host, *, skip: bool) -> StageResult | None:
    """Describe a backup hold or a failure to read the holder."""

    try:
        holding = backuplock.held_by(io, lock=backuplock.BACKUP_LOCK)
    except UnicodeError:
        return StageResult(
            "preconditions", False, "the backup lock could not be read", _BACKUP_LOCK_READ_FIX,
        )
    except OSError as exc:
        return StageResult(
            "preconditions", False,
            f"the backup lock could not be read: {exc}", _BACKUP_LOCK_READ_FIX,
        )
    if not holding.held:
        return None
    record = holding.record
    detail = (
        "the backup lock is held by another gideon command, its record unreadable"
        if record is None
        else f"the backup lock is held by {record.command} since {record.started.isoformat()} "
        f"(pid {record.pid})"
    )
    if not skip:
        return StageResult("preconditions", False, detail, backuplock.BACKUP_LOCK.wait_fix)
    return StageResult(
        "skipped", True,
        f"{detail}; the box is held, the sibling untouched, nothing evaluated, nothing recorded",
        "",
    )


def _is_push_copy(ci_stack: CiStack) -> bool:
    return ci_stack.checkout.is_relative_to(TREES_HOME / PUSH_TREE_NAME)


def _worktree_mount_skip(ci_stack: CiStack, io: Host) -> StageResult | None:
    """Describe a push smoke's skip while the sibling mounts a worktree's tree copy.

    A cycle's sibling proof runs in locked stages with the engine lock free
    between them, and a push's smoke cannot read the cycle's plan, so the
    mount stands for the hold. Only the push's own copy skips this way; a
    worktree's or a tag's smoke is its session's, under the lister's reads.
    """

    if not _is_push_copy(ci_stack):
        return None
    document = ci_stack.project_dir / "compose.yaml"
    try:
        if not io.exists(document):
            return None
        text = io.read_text(document)
    except (OSError, UnicodeError) as exc:
        return StageResult(
            "preconditions", False,
            f"the sibling's rendered document could not be read: {exc}", _SIBLING_DOCUMENT_FIX,
        )
    slugs = sorted({slug for slug in _TREE_MOUNT.findall(text) if slug != PUSH_TREE_NAME})
    if not slugs:
        return None
    return StageResult(
        "skipped", True,
        f"the sibling mounts the tree copy of {', '.join(slugs)}, a cycle's sibling proof; "
        "the sibling untouched, nothing evaluated, nothing recorded",
        "",
    )


def _served_candidate_skip(ci_stack: CiStack, io: Host) -> StageResult | None:
    """Describe a push smoke's skip while the box serves a model pin its installed release does not carry.

    The sibling's relays forward to production's model servers, so a push's
    smoke then would judge a candidate under test against the release's
    reference. An unreadable pin record cannot show the served model is the
    release's, so it refuses with the reader's fix. Only the push's own copy
    skips this way: a release's smoke of a model upgrade runs while the box
    serves the proposed pin and the installed release still carries the
    outgoing one, and a session's smoke is under the lister's reads.
    """

    if not _is_push_copy(ci_stack):
        return None
    pins = servedpins.differing_pins(io, _PRODUCTION_RENDERED_DIR)
    if isinstance(pins, Problem):
        return StageResult("preconditions", False, pins.problem, pins.fix)
    if not pins:
        return None
    return StageResult(
        "skipped", True,
        f"the box serves a candidate model, {', '.join(pin.service_name for pin in pins)} "
        "pinned apart from the installed release; "
        "the sibling untouched, nothing evaluated, nothing recorded",
        "",
    )


def _live_index_job(ci_stack: CiStack, io: Host, verb: str) -> int | None | StageResult:
    """Read the sibling's index queue; a read failure is the refusing row."""

    job = live_index_job(io, ci_stack.project_dir, f"sudo python3 -m tools.cistack {verb}")
    if isinstance(job, Problem):
        return StageResult("preconditions", False, job.problem, job.fix)
    return job


def _live_job_refusal(job: int | None | StageResult) -> StageResult | None:
    if isinstance(job, StageResult):
        return job
    if job is None:
        return None
    return StageResult(
        "preconditions", False,
        f"a sample build is running on the sibling (job {job})",
        "Wait for the build's job or rejoin it with "
        f"{command('index build caselaw --sample')}, then retry.",
    )


def _mount_source(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("missing bind source")
    source = Path(value)
    if (source.anchor != "/" or str(source) != value or ".." in source.parts
            or source.name != "gideon" or any(char in value for char in "\r\n\0")):
        raise ValueError("invalid bind source")
    return source


def _document_mounts(ci_stack: CiStack, io: Host) -> dict[str, Path] | None:
    """Read the source bind of every service in the rendered document."""

    try:
        text = io.read_text(ci_stack.project_dir / "compose.yaml")
    except FileNotFoundError:
        return None
    document = yaml.safe_load(text)
    if not isinstance(document, Mapping) or not isinstance(document.get("services"), Mapping):
        raise ValueError("invalid services map")
    sources = {}
    for name, service in document["services"].items():
        if not isinstance(name, str) or not isinstance(service, Mapping):
            raise ValueError("invalid service")
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            raise ValueError("invalid volumes list")
        for volume in volumes:
            if isinstance(volume, str):
                parts = volume.split(":")
                if len(parts) == 1:
                    if parts[0] == API_MOUNT_TARGET:
                        raise ValueError("missing bind source")
                    continue
                if len(parts) not in {2, 3}:
                    raise ValueError("invalid volume")
                if parts[1] != API_MOUNT_TARGET:
                    continue
                source = _mount_source(parts[0])
            elif isinstance(volume, Mapping):
                if not isinstance(volume.get("target"), str):
                    raise ValueError("invalid volume target")
                if volume.get("target") != API_MOUNT_TARGET:
                    continue
                if volume.get("type") != "bind":
                    raise ValueError("source mount is not a bind")
                source = _mount_source(volume.get("source"))
            else:
                raise ValueError("invalid volume")
            if name in sources:
                raise ValueError("duplicate source mount")
            sources[name] = source
    if not sources:
        raise ValueError("document has no source mounts")
    return sources


def _running_mounts(io: Host, document: Mapping[str, Path] | None) -> dict[str, set[Path]]:
    """Inspect every running sibling container, independently of the document."""

    listing = io.run(["docker", "ps", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={CI_PROJECT}"])
    if listing.returncode != 0:
        raise ValueError("cannot list sibling containers")
    ids = listing.stdout.split()
    if not ids:
        return {}
    if any(re.fullmatch(r"[0-9a-f]{64}", container) is None for container in ids):
        raise ValueError("invalid container listing")
    result = io.run([
        "docker", "container", "inspect", "--format",
        '{{json (index .Config.Labels "com.docker.compose.service")}}\t{{json .Mounts}}', *ids,
    ])
    rows = result.stdout.splitlines()
    if result.returncode != 0 or len(rows) != len(ids):
        raise ValueError("cannot inspect sibling containers")
    sources: dict[str, set[Path]] = {}
    for row in rows:
        service_json, separator, mounts_json = row.partition("\t")
        if not separator:
            raise ValueError("invalid container inspection")
        service, mounts = json.loads(service_json), json.loads(mounts_json)
        if not isinstance(service, str) or not isinstance(mounts, list):
            raise ValueError("invalid container inspection")
        mounted = set()
        for mount in mounts:
            if not isinstance(mount, Mapping) or not isinstance(mount.get("Destination"), str):
                raise ValueError("invalid container mount")
            if mount["Destination"] == API_MOUNT_TARGET:
                if mount.get("Type") != "bind":
                    raise ValueError("source mount is not a bind")
                mounted.add(_mount_source(mount.get("Source")))
        if document is not None and service in document and not mounted:
            raise ValueError("running service lacks its source mount")
        if mounted:
            sources.setdefault(service, set()).update(mounted)
    return sources


def _worktree_slug(checkout: Path) -> str | None:
    """Classify a standing checkout by its path, refusing unknown directories."""

    if checkout.is_relative_to(siblingtree.TREES_HOME):
        parts = checkout.relative_to(siblingtree.TREES_HOME).parts
        if len(parts) != 2 or re.fullmatch(r"[0-9a-f]{64}", parts[1]) is None:
            raise ValueError("invalid tree copy")
        slug = parts[0]
        if slug == siblingtree.PUSH_TREE_NAME:
            return None
    elif checkout.is_relative_to(siblingtree.TAGS_HOME):
        parts = checkout.relative_to(siblingtree.TAGS_HOME).parts
        if (len(parts) != 2 or siblingtree.TAG_RE.fullmatch(parts[0]) is None
                or siblingtree.COMMIT_RE.fullmatch(parts[1]) is None):
            raise ValueError("invalid tag copy")
        return None
    elif checkout == INSTALL_HOME:
        return None
    elif checkout.parent.parts[-2:] == siblingtree.WORKTREES.parts:
        slug = checkout.name
        if slug == siblingtree.PUSH_TREE_NAME:
            raise ValueError("reserved push slug")
    else:
        raise ValueError("unknown checkout")
    if siblingtree.SLUG_RE.fullmatch(slug) is None or slug in {".", ".."}:
        raise ValueError("invalid worktree slug")
    return slug


def _mount_stage(
    ci_stack: CiStack, io: Host, *, standing: bool = False, over: str | None = None,
) -> StageResult:
    """Read the standing, newly converged, or post-run source mounts."""

    name = "preconditions" if standing else "mount"
    expected = ci_stack.checkout / "gideon"
    label = "/".join(ci_stack.checkout.parts[-2:])
    try:
        document = _document_mounts(ci_stack, io)
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        return StageResult(name, False, "the sibling's rendered source mounts could not be read", _MOUNT_FIX)
    try:
        running = _running_mounts(io, document)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        return StageResult(
            name, False, "the sibling's running source mounts could not be read",
            "Check access to the sibling's Docker container and mount listing. " + _MOUNT_FIX,
        )
    sources = set(document.values()) if document is not None else set()
    sources.update(source for mounts in running.values() for source in mounts)
    if not standing:
        if sources != {expected}:
            return StageResult(name, False, f"the sibling mounts another tree; expected {label}", _MOUNT_FIX)
        if document is None or API_SERVICE_NAME not in document or API_SERVICE_NAME not in running:
            return StageResult(
                name, False, f"the sibling's document or running API source mount is absent; expected {label}", _MOUNT_FIX,
            )
        return StageResult(name, True, f"the sibling mounts {label}", "")
    if not sources:
        return StageResult(name, True, "the sibling has no source mount", "")
    if len(sources) != 1:
        return StageResult(name, False, "the sibling's source mounts disagree", _MOUNT_FIX)
    mounted = next(iter(sources)).parent
    try:
        slug = _worktree_slug(mounted)
    except ValueError:
        return StageResult(name, False, "the sibling mounts an unknown checkout", _MOUNT_FIX)
    try:
        own_slug = _worktree_slug(ci_stack.checkout)
    except ValueError:
        own_slug = None
    if (slug is None or mounted == ci_stack.checkout or over == slug
            or (mounted.is_relative_to(siblingtree.TREES_HOME) and slug == own_slug)):
        return StageResult(name, True, "the standing source mount is available", "")
    return StageResult(
        name, False, f"the sibling mounts worktree {slug}",
        f"Confirm no other session is using the sibling, then retry with --over {slug}.",
    )


def _secrets_stage(
    ci_stack: CiStack,
    io: Host,
    *,
    site_path: PathLike,
) -> tuple[StageResult, render.RenderInputs | None]:
    secrets.select_directory(ci_stack.secrets_dir)
    try:
        gid = secrets.service_group_gid(io)
        if gid is None:
            return (
                StageResult("secrets", False, secrets.SERVICE_GROUP_PROBLEM, _data_fix()),
                None,
            )
        io.mkdir(ci_stack.secrets_dir, mode=0o750, parents=True, exist_ok=True)
        io.chown(ci_stack.secrets_dir, 0, gid)
    except OSError as exc:
        return (
            StageResult(
                "secrets",
                False,
                f"CI secrets directory could not be prepared: {exc}",
                _SECRET_FIX,
            ),
            None,
        )
    try:
        ensured = secrets.ensure_generated(io, skip=CI_SKIPPED_SECRETS)
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            StageResult("secrets", False, f"generated secrets could not be ensured: {exc}", _SECRET_FIX),
            None,
        )
    if not ensured.ok:
        return (
            StageResult(
                "secrets",
                False,
                ensured.problem or "generated secrets could not be ensured",
                ensured.fix or _SECRET_FIX,
            ),
            None,
        )

    loaded = load_render_inputs(
        io,
        site_path=site_path,
        lock_path=ci_stack.checkout / "host.lock",
        images_path=ci_stack.checkout / "images.lock",
        models_path=ci_stack.checkout / "models.lock",
        root=ci_stack.checkout,
        command="tools.cistack up",
        secret_names=CI_SECRET_NAMES,
    )
    if loaded is None:
        return (
            StageResult("secrets", False, "render inputs could not be loaded", _RENDER_FIX),
            None,
        )
    inputs = loaded[0]
    for path in ci_production_secret_files(inputs):
        try:
            if stat.S_ISREG(io.stat(path).st_mode):
                continue
        except FileNotFoundError:
            problem = f"Production secret file is missing: {path}."
        except OSError as error:
            problem = f"Production secret file could not be inspected: {path} ({type(error).__name__})."
        else:
            problem = f"Production secret is not a regular file: {path}."
        if path.name == SIBLING_READER_SECRET_NAME:
            fix = (
                f"Run {command('upgrade <tag>')} on production to install the release carrying {SIBLING_READER_ROLE}, "
                f"or run {command('apply')} from {INSTALL_HOME} if that release is installed. "
                f"Then run {_UP_COMMAND} again."
            )
        else:
            fix = f"Run {command('apply')} from {INSTALL_HOME} on production, then run {_UP_COMMAND} again."
        return StageResult("secrets", False, problem, fix), None
    detail = (
        f"created generated secrets: {', '.join(ensured.created)}"
        if ensured.created
        else "generated secrets are current"
    )
    return StageResult("secrets", True, detail, ""), inputs


def _directory_files(io: Host, path: Path) -> tuple[str, ...]:
    if not io.exists(path):
        return ()
    return tuple(io.listdir(path))


def _foreign_files(io: Host, project_dir: Path) -> tuple[str, ...]:
    foreign: list[str] = []
    for name in io.listdir(project_dir):
        if name in _RENDERED_NAMES or name in _PERSISTENT_DIRECTORY_NAMES:
            continue
        root_name = name.removesuffix(_MAKING_SUFFIX)
        if name.endswith(_MAKING_SUFFIX) and root_name in _DATA_ROOT_NAMES and not io.exists(project_dir / root_name):
            continue
        foreign.append(str(project_dir / name))
    for directory, names in _RENDERED_DIRECTORY_NAMES.items():
        for name in _directory_files(io, project_dir / directory):
            if name not in names:
                foreign.append(str(project_dir / directory / name))
    return tuple(sorted(foreign))


def _make_data_root(io: Host, root: Path, mode: int, uid: int, gid: int) -> None:
    """Prepare the owner and mode before giving a new data root its final name."""

    temporary = root.with_name(root.name + _MAKING_SUFFIX)
    io.mkdir(temporary, mode=mode, exist_ok=True)
    io.chown(temporary, uid, gid)
    io.chmod(temporary, mode)
    result = io.run(["mv", "-T", str(temporary), str(root)])
    if result.returncode != 0:
        raise OSError(f"mv -T {temporary} {root} exited {result.returncode}: {result.stderr.strip()}")


def _render_stage(
    ci_stack: CiStack,
    io: SiblingHost,
    inputs: render.RenderInputs,
) -> StageResult:
    try:
        foreign = _foreign_files(io, ci_stack.project_dir)
    except OSError as exc:
        return StageResult("render", False, f"CI render directory is unreadable: {exc}", _RENDER_FIX)
    if foreign:
        return StageResult(
            "render",
            False,
            "foreign file(s) under CI data root: " + ", ".join(foreign),
            _FOREIGN_FIX,
        )
    try:
        for name in _DATA_ROOT_NAMES:
            data_root = ci_stack.project_dir / name
            if io.exists(data_root):
                continue
            temporary = data_root.with_name(data_root.name + _MAKING_SUFFIX)
            try:
                state = io.lstat(temporary)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(state.st_mode) and not io.listdir(temporary):
                continue
            return StageResult(
                "render", False, f"CI data root temporary is not an empty directory: {temporary}",
                f"Inspect and remove {temporary} as root, then run {_UP_COMMAND} again.",
            )
    except OSError as exc:
        return StageResult("render", False, f"CI render directory is unreadable: {exc}", _RENDER_FIX)
    try:
        compose_text = dump(ci_compose_document(inputs))
        env_text = ci_env_file(inputs)
        manifest_text = ci_manifest(inputs)
        instruction_text = ci_instruction(inputs)
        court_file = ApiCourtsArtifact()
        courts_text = court_file.emit(inputs)
        open_webui = ci_stack.project_dir / "open-webui"
        make_directories(
            io, ci_stack.project_dir, map(PurePosixPath, _RENDERED_DIRECTORY_NAMES),
            RENDERED_DIRECTORY_MODE, include_root=False,
        )
        io.write_text(ci_stack.project_dir / "compose.yaml", compose_text, mode=0o644)
        io.write_text(open_webui / "env", env_text, mode=0o600)
        io.write_text(open_webui / "manifest.yaml", manifest_text, mode=0o644)
        io.write_text(ci_stack.project_dir / API_INSTRUCTION_PATH, instruction_text, mode=0o644)
        io.write_text(ci_stack.project_dir / court_file.relative_path, courts_text, mode=court_file.mode)
        for artifact in _OPENSEARCH_ARTIFACTS:
            io.write_text(
                ci_stack.project_dir / artifact.relative_path,
                artifact.emit(inputs),
                mode=artifact.mode,
            )
        qdrant_root = ci_stack.project_dir / PurePosixPath(CI_QDRANT_DATA_ROOT).name
        if not io.exists(qdrant_root):
            gid = secrets.service_group_gid(io)
            if gid is None:
                return StageResult("render", False, secrets.SERVICE_GROUP_PROBLEM, _data_fix())
            _make_data_root(io, qdrant_root, 0o750, 0, gid)
        opensearch_root = ci_stack.project_dir / PurePosixPath(CI_OPENSEARCH_DATA_ROOT).name
        if not io.exists(opensearch_root):
            _make_data_root(io, opensearch_root, 0o700, OPENSEARCH_UID, OPENSEARCH_GID)
        for root, mode in (
            (CI_WORK_ROOT, DIR_MODE),
            (CI_CAS_ROOT, cas.DIRECTORY_MODE),
            (CI_CASELAW_CAS_ROOT, cas.DIRECTORY_MODE),
        ):
            data_root = ci_stack.project_dir / PurePosixPath(root).name
            if not io.exists(data_root):
                gid = secrets.service_group_gid(io)
                if gid is None:
                    return StageResult("render", False, secrets.SERVICE_GROUP_PROBLEM, _data_fix())
                _make_data_root(io, data_root, mode, 0, gid)
        spool_root = ci_stack.project_dir / PurePosixPath(CI_SPOOL_ROOT).name
        # Owner and mode are set on every converge, so one stopped between the
        # two is repaired by the next. Only root can replace an entry here.
        io.mkdir(spool_root, mode=PARSE_SPOOL_ROOT_MODE, exist_ok=True)
        io.chown(spool_root, 0, 0)
        io.chmod(spool_root, PARSE_SPOOL_ROOT_MODE)
        for spool_directory in (*parse_spool_paths(), PARSE_CLIENT_DIRECTORY):
            path = spool_root / spool_directory.name
            io.mkdir(path, mode=PARSE_PRIVATE_DIR_MODE, exist_ok=True)
            io.chown(path, PARSE_UID, PARSE_GID)
            io.chmod(path, PARSE_PRIVATE_DIR_MODE)
    except (OSError, TypeError, ValueError) as exc:
        return StageResult("render", False, f"CI render files could not be written: {exc}", _RENDER_FIX)
    return StageResult(
        "render",
        True,
        "wrote the CI Compose document, Open WebUI env file and manifest, API instruction and court file, "
        "and OpenSearch settings and security files; prepared Qdrant and OpenSearch data roots, "
        "worker work root, upload store, case-law store, and parse spool",
        "",
    )


def _wipe_repair_fix() -> str:
    """Name the sample's rebuild beside the wipe, which removes its record and stores.

    Runs 51840999365 to 51847005921 refused on the sample a wipe had removed.
    """

    return (
        f"Run sudo python3 -m tools.cistack down --wipe, then {_UP_COMMAND}. "
        f"Run {command('index build caselaw --sample')}, then "
        f"{command('index promote <generation>')} with the generation the build names."
    )


def _stores_stage(
    ci_stack: CiStack,
    io: Host,
    *,
    site_path: PathLike,
    sleep: Callable[[float], None],
) -> StageResult:
    started = stages.run_stage(
        io,
        "stores",
        stack.compose_argv(ci_stack.project_dir, "up", "-d", *STORE_SERVICES),
        "started the CI store tier",
        stack.logs_fix(ci_stack.project_dir, *STORE_SERVICES),
    )
    if not started.ok:
        return started
    ready, detail, service = apply.wait_for_store_tier(io, ci_stack.project_dir, sleep)
    if not ready:
        return StageResult("stores", False, detail, stack.logs_fix(ci_stack.project_dir, service))
    try:
        converged = stores.converge(io, ci_stack.project_dir, root=ci_stack.checkout)
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("stores", False, f"store convergence failed: {exc}", stack.logs_fix(ci_stack.project_dir, "postgres"))
    if not converged.ok:
        return StageResult(
            "stores",
            False,
            converged.problem or "store convergence failed",
            converged.fix or stack.logs_fix(ci_stack.project_dir, "postgres"),
        )
    generation = matters.ensure_generation(
        io, ci_stack.project_dir, ci_stack.checkout, site_path, command_path="apply",
        retry_command=_UP_COMMAND,
        repair_fix=_wipe_repair_fix(),
    )
    if generation.problem is not None:
        return StageResult("stores", False, generation.problem.problem, generation.problem.fix)
    return StageResult(
        "stores",
        True,
        f"CI roles, databases, and migrations are current; {generation.clause}",
        "",
    )


def _start_stage(ci_stack: CiStack, io: Host) -> StageResult:
    return stages.run_stage(
        io,
        "start",
        stack.compose_argv(ci_stack.project_dir, "up", "-d", "--remove-orphans"),
        "started the CI stack",
        stack.logs_fix(ci_stack.project_dir, RELAY_SERVICE_NAME),
    )


def _manifest_stage(
    ci_stack: CiStack,
    io: Host,
    *,
    client_factory: Callable[..., owui.Client],
    sleep: Callable[[float], None],
) -> StageResult:
    try:
        ready = owui.wait_ready(client_factory(), attempts=60, sleep=sleep)
    except (owui.OwuiError, OSError, subprocess.SubprocessError) as exc:
        return StageResult("apply-manifest", False, f"Open WebUI readiness failed: {exc}", stack.logs_fix(ci_stack.project_dir, "open-webui"))
    if not ready.ok:
        return StageResult(
            "apply-manifest",
            False,
            ready.problem or "Open WebUI is not ready",
            ready.fix or stack.logs_fix(ci_stack.project_dir, "open-webui"),
        )
    reader = stores.converge_owui_reader(io, ci_stack.project_dir)
    if isinstance(reader, report.Problem):
        return StageResult("apply-manifest", False, reader.problem, reader.fix.replace(command("apply"), _UP_COMMAND))
    try:
        manifest = owui.load_manifest(io, ci_stack.project_dir / "open-webui" / "manifest.yaml")
        result = owui.bootstrap(
            io,
            client_factory,
            manifest,
            rendered_dir=ci_stack.project_dir,
        )
    except (OSError, ValueError, owui.OwuiError) as exc:
        return StageResult("apply-manifest", False, f"Open WebUI bootstrap failed: {exc}", stack.logs_fix(ci_stack.project_dir, "open-webui"))
    if not result.ok:
        return StageResult(
            "apply-manifest",
            False,
            result.problem or "Open WebUI bootstrap failed",
            result.fix or stack.logs_fix(ci_stack.project_dir, "open-webui"),
        )
    changes = (*result.created_groups, *result.updated_groups, *result.minted)
    detail = "frontend state matches the CI manifest"
    if changes:
        detail = "frontend manifest changes: " + ", ".join(changes)
    return StageResult("apply-manifest", True, f"{detail}; {reader}", "")


def _verify_stage(
    ci_stack: CiStack,
    io: Host,
    inputs: render.RenderInputs,
    *,
    client_factory: Callable[..., owui.Client],
    sleep: Callable[[float], None],
    clock: Callable[[], float] = time.monotonic,
) -> StageResult:
    expected = (*CI_SERVICES, *(row.service_name for row in ci_relays(inputs)))
    ready, detail, service = apply.wait_for_services(
        io, ci_stack.project_dir, expected, sleep, exact=True, require_healthy=True,
    )
    if not ready:
        return StageResult("verify", False, detail, apply.service_fix(ci_stack.project_dir, service, expected))
    worker_fix = (
        f"Check the sibling worker's settings and checkout. Run {stack.logs_fix(ci_stack.project_dir, WORKER_SERVICE_NAME)}, "
        f"then run {_UP_COMMAND} again."
    )
    try:
        corpus = io.run(stack.exec_argv(
            ci_stack.project_dir, WORKER_SERVICE_NAME, "python", "-m", "gideon.worker.corpuscheck",
        ))
    except (OSError, subprocess.SubprocessError) as error:
        return StageResult("verify", False, f"worker corpus check could not run ({type(error).__name__})", worker_fix)
    if corpus.returncode == _CORPUS_SIGN_IN_REFUSED:
        return StageResult(
            "verify", False, "production corpus sign-in refused",
            f"If production's release predates {SIBLING_READER_ROLE}, run {command('upgrade <tag>')} on production "
            f"to install the release carrying the role. If that release is installed but the role is missing, "
            f"run {command('apply')} from {INSTALL_HOME}. If the role exists, bring its password "
            f"and file back together using the hand procedure printed by {command(f'secrets rotate {SIBLING_READER_SECRET_NAME}')} "
            f"from {INSTALL_HOME} on production. Then run sudo python3 -m tools.cistack down and {_UP_COMMAND}.",
        )
    if corpus.returncode == _CORPUS_HOST_UNREACHABLE:
        return StageResult(
            "verify", False, "production corpus host unreachable",
            f"Run {stack.logs_fix(ci_stack.project_dir, RECORD_RELAY_SERVICE_NAME)}, then run {_UP_COMMAND} again.",
        )
    if corpus.returncode == _CORPUS_TABLE_REFUSED:
        return StageResult(
            "verify", False, "production corpus table read refused",
            f"Run {command('upgrade <tag>')} on production to install the release carrying the sibling reader's grants, "
            f"or run {command('apply')} from {INSTALL_HOME} if that release is installed. Then run {_UP_COMMAND} again.",
        )
    if corpus.returncode != 0:
        return StageResult("verify", False, f"worker corpus check exited {corpus.returncode}", worker_fix)
    rows = record.read_generations(io, ci_stack.project_dir, command_path="apply")
    if isinstance(rows, Problem):
        return StageResult("verify", False, rows.problem, rows.fix.replace(command("apply"), _UP_COMMAND))
    readers = derivedstores.verify_turn_readers(
        io,
        ci_stack.project_dir,
        tuple(row.gen_id for row in rows if row.state == "live"),
        lexical_fix=_wipe_repair_fix(),
    )
    if isinstance(readers, Problem):
        return StageResult("verify", False, readers.problem, readers.fix.replace(command("apply"), _UP_COMMAND))
    frontend_logs = stack.logs_fix(ci_stack.project_dir, "open-webui")
    try:
        frontend_ready = client_factory().ready()
    except (owui.OwuiError, OSError, subprocess.SubprocessError) as exc:
        return StageResult("verify", False, f"Open WebUI readiness failed: {exc}", frontend_logs)
    if not frontend_ready:
        return StageResult("verify", False, "Open WebUI /ready did not report status true", frontend_logs)
    try:
        api_health = io.run(
            stack.exec_argv(
                ci_stack.project_dir,
                API_SERVICE_NAME,
                "python3",
                "-c",
                _HEALTH_SCRIPT,
            )
        )
    except OSError as exc:
        return StageResult("verify", False, f"gideon-api health probe failed: {exc}", stack.logs_fix(ci_stack.project_dir, API_SERVICE_NAME))
    if api_health.returncode != 0:
        return StageResult(
            "verify",
            False,
            f"gideon-api health probe failed: {command_detail(api_health)}",
            stack.logs_fix(ci_stack.project_dir, API_SERVICE_NAME),
        )
    manifest_path = ci_stack.project_dir / "open-webui" / "manifest.yaml"
    try:
        manifest = owui.load_manifest(io, manifest_path)
    except (ValueError, OSError):
        return StageResult("verify", False, f"CI Open WebUI manifest is unreadable: {manifest_path}.", _UP_FIX)
    try:
        listing = owui.verify_live_models(
            io,
            client_factory,
            manifest,
            sleep=sleep,
            clock=clock,
            missing_key_fix=_UP_FIX,
        )
    except (owui.OwuiError, OSError, subprocess.SubprocessError) as exc:
        return StageResult("verify", False, f"Open WebUI live model listing failed: {exc}", frontend_logs)
    if not listing.ok:
        # A failure that required nothing is the manifest's own, whose fix names production's file.
        fix = _UP_FIX if not listing.required else listing.fix or frontend_logs
        return StageResult(
            "verify",
            False,
            listing.problem or "Open WebUI live model listing could not be verified",
            fix,
        )
    detail = "CI services are running and healthy; frontend and gideon-api are ready" + listing.success_clause()
    detail += f"; production corpus reader verified; {readers.clause}"
    return StageResult("verify", True, detail, "")


def _sample_texts_stage(ci_stack: CiStack, io: Host, *, candidate: str | None = None) -> StageResult:
    """Check canonical texts of live samples and the optional built candidate in the sibling's store."""

    refill = "index build caselaw --sample"
    up_command = "sudo python3 -m tools.cistack up"
    # The record readers render a gideon retry. Keep their repair instructions
    # and name this tool's up command as the retry.
    generations = read_generations(io, ci_stack.project_dir, command_path=refill)
    if isinstance(generations, Problem):
        return StageResult("sample-texts", False, generations.problem,
                           generations.fix.replace(command(refill), up_command))
    if candidate is not None and not any(row.gen_id == candidate for row in generations):
        return StageResult("sample-texts", False, f"{candidate}: generation is missing",
                           f"Run {command(refill)}, then retry.")

    root = ci_stack.project_dir / PurePosixPath(CI_CASELAW_CAS_ROOT).name
    checked: list[str] = []
    for generation in generations:
        if generation.gen_id != candidate and (
            generation.state != "live" or not generation.gen_id.endswith(f"__{SAMPLE_SUFFIX}")
        ):
            continue
        manifest = read_manifest_rows(io, ci_stack.project_dir, generation.gen_id, refill)
        if isinstance(manifest, Problem):
            return StageResult("sample-texts", False, manifest.problem,
                               manifest.fix.replace(command(refill), up_command))
        texts = {digest for _, digest, _ in manifest}
        absent = 0
        for digest in sorted(texts):
            try:
                state = io.stat(cas.object_path(digest, root))
            except FileNotFoundError:
                absent += 1
            except OSError as error:
                return StageResult(
                    "sample-texts", False, f"{generation.gen_id}: case-law text stat failed ({type(error).__name__})",
                    f"Repair the sibling's case-law store. {_UP_FIX}",
                )
            else:
                if not stat.S_ISREG(state.st_mode):
                    absent += 1
        if absent:
            return StageResult(
                "sample-texts", False, f"{generation.gen_id}: {absent} of {len(texts)} texts absent",
                f"Run {command(f'{refill} --lockfile {generation.corpus_lockfile}')}, then run {up_command}.",
            )
        checked.append(f"{generation.gen_id}: {len(texts)} texts present")
    return StageResult("sample-texts", True, ", ".join(checked) or "no live sample", "")


def _up_stages(
    ci_stack: CiStack,
    io: SiblingHost,
    *,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    lock_detail: str = "",
    inspect_networks: bool = True,
    check_sample_texts: bool = True,
) -> int:
    """Run the CI stack's ordered convergence and verification stages."""

    preconditions = _preconditions(
        ci_stack, io, site_path=site_path, lock_detail=lock_detail,
        inspect_networks=inspect_networks,
    )
    print_stage(preconditions)
    if not preconditions.ok:
        return 1
    factory = client_factory or owui.loopback_client_factory(ci_stack.base_url)
    secret_result, inputs = _secrets_stage(ci_stack, io, site_path=site_path)
    print_stage(secret_result)
    if not secret_result.ok or inputs is None:
        return 1
    render_result = _render_stage(ci_stack, io, inputs)
    print_stage(render_result)
    if not render_result.ok:
        return 1
    stores_result = _stores_stage(ci_stack, io, site_path=site_path, sleep=sleep)
    print_stage(stores_result)
    if not stores_result.ok:
        return 1
    start_result = _start_stage(ci_stack, io)
    print_stage(start_result)
    if not start_result.ok:
        return 1
    manifest_result = _manifest_stage(
        ci_stack,
        io,
        client_factory=factory,
        sleep=sleep,
    )
    print_stage(manifest_result)
    if not manifest_result.ok:
        return 1
    verify_result = _verify_stage(
        ci_stack,
        io,
        inputs,
        client_factory=factory,
        sleep=sleep,
    )
    print_stage(verify_result)
    if not verify_result.ok:
        return 1
    if not check_sample_texts:
        return 0
    texts_result = _sample_texts_stage(ci_stack, io)
    print_stage(texts_result)
    return int(not texts_result.ok)


def up(
    ci_stack: CiStack,
    io: SiblingHost,
    *,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Converge the sibling under the engine lock.

    A convergence recreates the containers a sibling run is driving, so it
    refuses while another process holds the lock.
    """

    root = _root_row(io, "up")
    if root is not None:
        print_stage(root)
        return 1
    claim, lock_row = _engine_lock(io, "tools.cistack up")
    if not lock_row.ok:
        print_stage(lock_row)
        return 1
    try:
        refusal = _live_job_refusal(_live_index_job(ci_stack, io, "up"))
        if refusal is not None:
            print_stage(refusal)
            return 1
        return _up_stages(
            ci_stack,
            io,
            site_path=site_path,
            client_factory=client_factory,
            sleep=sleep,
            lock_detail=lock_row.detail,
        )
    finally:
        _release_engine_lock(io, claim)


def smoke(
    ci_stack: CiStack,
    io: SiblingHost,
    *,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    run_eval: Callable[..., int] | None = None,
) -> int:
    """Converge the sibling from the selected tree and run the push smoke on it.

    The engine lock is taken before anything of the sibling is touched and held
    until the run ends. Six conditions skip in order: the engine lock held,
    the backup lock held, a push's smoke while the sibling mounts a
    worktree's tree copy, a live sample job, the production stack down, and
    a push's smoke while the box serves a model pin its installed release
    does not carry.
    Each prints two ok rows and exits 0, the sibling untouched. The evaluation
    runs in-process under the same lock, which it passes as nested, and reads
    its cases, reference, and provenance from the selected checkout.
    """

    root = _root_row(io, "smoke")
    if root is not None:
        print_stage(root)
        return 1
    claim, lock_row = _engine_lock(io, "tools.cistack smoke")
    if not lock_row.ok:
        if claim is None:
            print_stage(lock_row)
            return 1
        print_stage(StageResult("preconditions", True, lock_row.detail, ""))
        print_stage(
            StageResult(
                "skipped",
                True,
                "engine busy; the sibling untouched, nothing evaluated, nothing recorded",
                "",
            )
        )
        return 0
    try:
        backup_skip = _backup_lock_row(io, skip=True)
        if backup_skip is not None and not backup_skip.ok:
            print_stage(backup_skip)
            return 1
        if backup_skip is not None:
            print_stage(StageResult("preconditions", True, lock_row.detail, ""))
            print_stage(backup_skip)
            return 0
        mount_skip = _worktree_mount_skip(ci_stack, io)
        if mount_skip is not None and not mount_skip.ok:
            print_stage(mount_skip)
            return 1
        if mount_skip is not None:
            print_stage(StageResult("preconditions", True, lock_row.detail, ""))
            print_stage(mount_skip)
            return 0
        job = _live_index_job(ci_stack, io, "smoke")
        if isinstance(job, StageResult):
            print_stage(job)
            return 1
        if job is not None:
            print_stage(StageResult("preconditions", True, lock_row.detail, ""))
            print_stage(StageResult(
                "skipped", True,
                f"a sample build is running on the sibling (job {job}); "
                "the sibling untouched, nothing evaluated, nothing recorded",
                "",
            ))
            return 0
        networks = _inspect_networks(io)
        if networks.absent is not None:
            print_stage(StageResult("preconditions", True, lock_row.detail, ""))
            print_stage(StageResult(
                "skipped", True,
                f"the production stack is down: the {networks.absent} Docker network is absent; "
                "the sibling untouched, nothing evaluated, nothing recorded",
                "",
            ))
            return 0
        if networks.refusal is not None:
            print_stage(networks.refusal)
            return 1
        candidate = _served_candidate_skip(ci_stack, io)
        if candidate is not None and not candidate.ok:
            print_stage(candidate)
            return 1
        if candidate is not None:
            print_stage(StageResult("preconditions", True, lock_row.detail, ""))
            print_stage(candidate)
            return 0
        result = _up_stages(
            ci_stack,
            io,
            site_path=site_path,
            client_factory=client_factory,
            sleep=sleep,
            lock_detail=lock_row.detail,
            inspect_networks=False,
        )
        if result != 0:
            return result
        from gideon.evaluation.treeconfig import SiblingReader

        # The served tree answers the expected hash: on a push the installed
        # release runs this over the pushed tree, so its own in-process reading
        # of a changed retrieval config differs from every turn's
        # (runs 51826118997 and 51826777376).
        evaluator = evaluation_command.run_eval if run_eval is None else run_eval
        code = evaluator(
            Namespace(
                slice="smoke",
                stack=CI_STACK,
                kind="smoke",
                set=None,
                ranked=None,
                decision=False,
                force=False,
            ),
            host=io,
            checkout_root=ci_stack.checkout,
            reader=SiblingReader(cast(BoundedOutputHost, io), ci_stack.project_dir),
        )
        print_stage(
            StageResult(
                "smoke",
                code == 0,
                f"eval run --slice smoke --stack ci --kind smoke exited {code}",
                "" if code == 0 else _SMOKE_FAILED_FIX,
            )
        )
        return code
    finally:
        _release_engine_lock(io, claim)


def _skew_row(checkout: Path, io: ReadBytesHost) -> StageResult | None:
    """Describe differing files of loaded product modules across the two trees."""

    harness = Path(__file__).resolve().parents[2]
    try:
        same_tree = checkout.resolve() == harness
    except (OSError, RuntimeError):
        same_tree = False
    if same_tree:
        return None
    paths = set()
    for module in tuple(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if not isinstance(filename, str):
            continue
        try:
            path = Path(filename).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_relative_to(harness / "gideon"):
            paths.add(path.relative_to(harness))
    differing = []
    for relative in sorted(paths):
        try:
            matches = io.read_bytes(harness / relative) == io.read_bytes(checkout / relative)
        except OSError:
            matches = False
        if not matches:
            differing.append(relative.as_posix())
    detail = f"{len(differing)} loaded gideon module files differ"
    if differing:
        detail += " — " + ", ".join(differing[:20])
        if len(differing) > 20:
            detail += f" ({len(differing) - 20} more)"
    return StageResult("skew", True, detail, "")


def _locked_run(
    ci_stack: CiStack,
    io: SiblingHost,
    verb: str,
    body: Callable[[list[str]], int],
    *,
    site_path: PathLike,
    over: str | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Hold the engine lock from the standing mount read through the last read.

    A body may append the names of its recorded runs or generations to the
    list supplied by the frame, so a failed last read identifies those writes.
    """

    root = _root_row(io, verb)
    if root is not None:
        print_stage(root)
        return 1
    claim, lock_row = _engine_lock(io, f"tools.cistack {verb}")
    if not lock_row.ok:
        print_stage(lock_row)
        return 1
    try:
        backup = _backup_lock_row(io, skip=False)
        if backup is not None:
            print_stage(backup)
            return 1
        networks = _inspect_networks(io)
        if networks.refusal is not None:
            print_stage(networks.refusal)
            return 1
        standing = _mount_stage(ci_stack, io, standing=True, over=over)
        if not standing.ok:
            print_stage(standing)
            return 1
        job = _live_index_job(ci_stack, io, verb)
        refusal = _live_job_refusal(job)
        rejoining = verb == "sample-build" and isinstance(job, int)
        if refusal is not None and not rejoining:
            print_stage(refusal)
            return 1
        if not rejoining:
            result = _up_stages(
                ci_stack, io, site_path=site_path, client_factory=client_factory, sleep=sleep,
                lock_detail=lock_row.detail, inspect_networks=False, check_sample_texts=verb != "sample-build",
            )
            if result != 0:
                return result
        first = _mount_stage(ci_stack, io)
        if rejoining:
            if not first.ok:
                assert refusal is not None
                first = StageResult(first.name, False, f"{first.detail}; {refusal.detail}", refusal.fix)
            else:
                print_stage(StageResult("preconditions", True, f"{lock_row.detail}; rejoining index job {job}", ""))
        print_stage(first)
        if not first.ok:
            return 1
        recorded: list[str] = []
        try:
            code = body(recorded)
        finally:
            # A body that raises still leaves the sibling read and its writes named.
            last = _mount_stage(ci_stack, io)
            if not last.ok and recorded:
                last = StageResult(last.name, False, f"{last.detail}; recorded {', '.join(recorded)}", last.fix)
            print_stage(last)
            skew = _skew_row(ci_stack.checkout, cast(ReadBytesHost, io))
            if skew is not None:
                print_stage(skew)
        return code if last.ok else 1
    finally:
        _release_engine_lock(io, claim)


def turns(
    ci_stack: CiStack,
    io: SiblingHost,
    words: Sequence[str],
    *,
    site_path: PathLike,
    over: str | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Converge the sibling and run the turn harness under one lock."""

    from tools.turns import cli

    arguments = words[:-1] if words and words[-1] == "-" else words
    argv = [*arguments, "--stack", CI_STACK, "-"]
    # A word the harness's parser refuses exits here, before the lock or the converge.
    cli._parser().parse_args(argv)

    def body(_recorded: list[str]) -> int:
        return cli.main(argv, host=io, checkout=ci_stack.checkout)

    return _locked_run(
        ci_stack, io, "turns", body, site_path=site_path, over=over, client_factory=client_factory, sleep=sleep,
    )


def eval_run(
    ci_stack: CiStack,
    io: SiblingHost,
    words: Sequence[str],
    *,
    site_path: PathLike,
    over: str | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    run_eval: Callable[..., int] | None = None,
) -> int:
    """Converge the sibling and run the eval harness under one lock."""

    from gideon.cli import build_parser
    from gideon.evaluation.treeconfig import SiblingReader

    # A word the product's parser refuses exits here, before the lock or the converge.
    parser = build_parser()
    options = parser.parse_args(["eval", "run", "--stack", CI_STACK, *words])
    if options.stack != CI_STACK:
        parser.error("eval-run requires the CI sibling")

    def body(recorded: list[str]) -> int:
        def new_run_id() -> str:
            run_id = str(uuid4())
            recorded.append(f"run {run_id}")
            return run_id

        evaluate = evaluation_command.run_eval if run_eval is None else run_eval
        return evaluate(
            options, host=io, checkout_root=ci_stack.checkout, run_id_factory=new_run_id,
            reader=SiblingReader(cast(BoundedOutputHost, io), ci_stack.project_dir),
        )

    return _locked_run(
        ci_stack, io, "eval-run", body, site_path=site_path, over=over, client_factory=client_factory, sleep=sleep,
    )


def sample_build(
    ci_stack: CiStack,
    io: SiblingHost,
    words: Sequence[str],
    *,
    site_path: PathLike,
    over: str | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    run_eval: Callable[..., int] | None = None,
) -> int:
    """Build and optionally promote a sample under the sibling's engine lock."""

    from gideon.cli import build_parser
    from gideon.evaluation.sample import run_sample_build
    from gideon.evaluation.treeconfig import SiblingReader
    from gideon.host.index.build import IndexHost
    from gideon.host.index.promote import run_index_promote

    # A word the product's parser refuses exits here, before the lock or the converge.
    parser = build_parser()
    build_words = [word for word in words if word != "--promote"]
    options = parser.parse_args(["index", "build", "caselaw", "--sample", *build_words])

    def body(recorded: list[str]) -> int:
        generation: str | None = None

        def report_generation(name: str) -> None:
            nonlocal generation
            generation = name
            recorded.append(f"generation {name}")

        code = run_sample_build(
            options, checkout=ci_stack.checkout, host=cast(IndexHost, io), site_path=site_path,
            report_generation=report_generation,
        )
        if code != 0:
            return code
        texts = _sample_texts_stage(ci_stack, io, candidate=generation)
        print_stage(texts)
        if not texts.ok or "--promote" not in words:
            return int(not texts.ok)
        if generation is None:
            print_stage(StageResult(
                "promote", False, "the build reported no computed generation; nothing was promoted",
                "Read the build rows, then retry the sample build.",
            ))
            return 1

        def run_gates(
            options: Namespace, *, host: LockingHost, checkout_root: PathLike | None,
            run_id_factory: Callable[[], str],
        ) -> int:
            def mint() -> str:
                run_id = run_id_factory()
                recorded.append(f"run {run_id}")
                return run_id

            evaluate = evaluation_command.run_eval if run_eval is None else run_eval
            return evaluate(
                options, host=host, checkout_root=checkout_root, run_id_factory=mint,
                reader=SiblingReader(cast(BoundedOutputHost, host), ci_stack.project_dir),
            )

        return run_index_promote(
            parser.parse_args(["index", "promote", generation]), host=io, checkout=ci_stack.checkout,
            site_path=site_path, run_gates=run_gates,
        )

    return _locked_run(
        ci_stack, io, "sample-build", body, site_path=site_path, over=over, client_factory=client_factory, sleep=sleep,
    )


def program(
    ci_stack: CiStack, io: BoundedOutputHost, service: str, *, stdin: BinaryIO | None = None,
) -> int:
    """Run a program in the sibling over the exact selected checkout."""

    root = _root_row(io, "program")
    if root is not None:
        print_stage(root)
        return 1
    if service not in SERVICES:
        print_stage(StageResult("program", False, "unknown program service", f"Choose one of {', '.join(SERVICES)}."))
        return 2
    source = datafile.read("-", stdin=stdin)
    if isinstance(source, str) or not source:
        detail = source if isinstance(source, str) else "the program is empty"
        print_stage(StageResult(
            "program", False, f"{service}: {detail}", f"Supply a nonempty program of at most {datafile.MAX_BYTES} bytes.",
        ))
        return 2
    first = _mount_stage(ci_stack, io)
    if not first.ok:
        print_stage(StageResult(first.name, False, first.detail, f"{first.fix} {UP_FIX}"))
        return 1
    print_stage(first)
    try:
        result, closing = run_program(io, ci_stack.checkout, service, source)
        if isinstance(result, Problem):
            print_stage(StageResult("program", False, f"{service}: {result.problem}; 0 bytes printed", result.fix))
            code = 1
        else:
            if result.output:
                sys.stdout.flush()
                if hasattr(sys.stdout, "buffer"):
                    sys.stdout.buffer.write(result.output)
                    sys.stdout.buffer.flush()
                else:
                    sys.stdout.write(result.output.decode("utf-8", errors="replace"))
                if not result.output.endswith(b"\n"):
                    print()
            code = result.status
            fix = "" if code == 0 else PROGRAM_FIX
            if code == 124:
                fix = f"Finish the program within the {TIMEOUT_SECONDS}-second bound, then retry."
            print_stage(StageResult("program", code == 0, f"{service}: status {code}; {len(result.output)} bytes", fix))
        if closing is not None:
            print_stage(closing)
            # A session left running is a failed call even when the program succeeded.
            if not closing.ok and code == 0:
                code = 1
    finally:
        last = _mount_stage(ci_stack, io)
        if not last.ok:
            last = StageResult(
                last.name, False, f"the sibling was converged during the program; {last.detail}", f"{last.fix} {UP_FIX}",
            )
        print_stage(last)
    return code if last.ok else 1


def _wipe(ci_stack: CiStack, io: Host) -> StageResult:
    results = [
        stages.run_stage(
            io,
            "wipe",
            ["rm", "-rf", path],
            f"removed {path}",
            _WIPE_FIX,
        )
        for path in CI_WIPE_PATHS
    ]
    failure = next((result for result in results if not result.ok), None)
    if failure is not None:
        return failure
    return StageResult("wipe", True, "removed: " + ", ".join(CI_WIPE_PATHS), "")


def down(ci_stack: CiStack, io: LockingHost, *, wipe: bool = False) -> int:
    """Stop the CI project and optionally remove only its named wipe paths.

    A teardown stops the containers a sibling run is driving, so it runs under
    the engine lock, held through the wipe, and refuses while another process
    holds it.
    """

    root = _root_row(io, "down")
    if root is not None:
        print_stage(root)
        return 1
    claim, lock_row = _engine_lock(io, "tools.cistack down")
    if not lock_row.ok:
        print_stage(lock_row)
        return 1
    try:
        return _down_stages(ci_stack, io, wipe=wipe, lock_detail=lock_row.detail)
    finally:
        _release_engine_lock(io, claim)


def _down_stages(ci_stack: CiStack, io: Host, *, wipe: bool, lock_detail: str) -> int:
    try:
        present = io.exists(ci_stack.project_dir / "compose.yaml")
    except OSError as exc:
        result = StageResult("preconditions", False, f"CI project could not be inspected: {exc}", _DOWN_ROOT_FIX)
        print_stage(result)
        return 1
    preconditions = StageResult(
        "preconditions",
        True,
        ("CI project is present" if present else "CI project is already absent")
        + f"; {lock_detail}",
        "",
    )
    print_stage(preconditions)
    if present:
        stopped = stages.run_stage(
            io,
            "down",
            stack.compose_argv(ci_stack.project_dir, "down", "--remove-orphans"),
            "stopped the CI stack",
            stack.logs_fix(ci_stack.project_dir, RELAY_SERVICE_NAME),
        )
    else:
        stopped = StageResult("down", True, "CI stack is already down", "")
    print_stage(stopped)
    if not stopped.ok:
        return 1
    if not wipe:
        return 0
    wiped = _wipe(ci_stack, io)
    print_stage(wiped)
    return int(not wiped.ok)


def _relay_attached(io: Host, service: str, network: str) -> tuple[bool, str] | str:
    try:
        result = io.run(["docker", "network", "inspect", network_name(network)])
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{network} network inspection failed: {exc}"
    if result.returncode != 0:
        return f"{network} network inspection failed: {command_detail(result)}"
    try:
        documents = json.loads(result.stdout)
    except json.JSONDecodeError:
        return f"{network} network inspection returned invalid JSON"
    if not isinstance(documents, list) or not documents or not isinstance(documents[0], Mapping):
        return f"{network} network inspection returned no network"
    containers = documents[0].get("Containers", {})
    if not isinstance(containers, Mapping):
        return False, f"{service} is absent from the {network} network"
    for value in containers.values():
        if not isinstance(value, Mapping):
            continue
        name = value.get("Name")
        labels = value.get("Labels")
        if name == container_name(service, project=CI_PROJECT) or (
            isinstance(labels, Mapping)
            and labels.get("com.docker.compose.project") == CI_PROJECT
            and labels.get("com.docker.compose.service") == service
        ):
            return True, f"{service} is attached to the {network} network"
    return False, f"{service} is absent from the {network} network"


def status(ci_stack: CiStack, io: Host) -> int:
    """Report running CI services and their relays on production's networks."""

    root = _root_row(io, "status")
    if root is not None:
        root = StageResult("preconditions", False, root.detail, _ROOT_FIX)
        print_stage(root)
        return 1
    try:
        present = io.exists(ci_stack.project_dir / "compose.yaml")
    except OSError as exc:
        result = StageResult("preconditions", False, f"CI project could not be inspected: {exc}", _ROOT_FIX)
        print_stage(result)
        return 1
    preconditions = StageResult("preconditions", True, "CI project is available" if present else "CI project is absent", "")
    print_stage(preconditions)
    # The document is read before Compose is asked, since Compose cannot read
    # an invalid one either and its logs fix would name the same file.
    declared = stack.declared_services(io, ci_stack.project_dir) if present else ()
    if isinstance(declared, Problem):
        print_stage(StageResult("services", False, declared.problem, _UP_FIX))
        return 1
    if not present:
        services_result = StageResult("services", True, "CI stack is down", "")
    else:
        running = stack.running_services(io, ci_stack.project_dir)
        if running is None:
            services_result = StageResult(
                "services",
                False,
                "CI service state could not be read",
                stack.logs_fix(ci_stack.project_dir, RELAY_SERVICE_NAME),
            )
        else:
            services_result = StageResult(
                "services",
                True,
                "running services: " + (", ".join(running) if running else "none"),
                "",
            )
    print_stage(services_result)
    if not services_result.ok:
        return 1
    details: list[str] = []
    any_attached = False
    for service, network in (
        (RELAY_SERVICE_NAME, INTEGRATION_NETWORK_NAME),
        (RECORD_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME),
        (EMBED_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME),
        (RERANK_RELAY_SERVICE_NAME, INTERNAL_NETWORK_NAME),
    ):
        if service not in declared:
            continue
        attached = _relay_attached(io, service, network)
        if isinstance(attached, str):
            print_stage(StageResult("relay", False, attached, _network_fix()))
            return 1
        any_attached = any_attached or attached[0]
        details.append(attached[1])
    relay_result = StageResult(
        "relay",
        True,
        ("; ".join(details) or "no relay is declared") + (_RELAY_REMINDER if any_attached else ""),
        "",
    )
    print_stage(relay_result)
    return int(not relay_result.ok)
