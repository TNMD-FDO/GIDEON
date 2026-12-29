"""Restore and verify a backup in an isolated Compose project."""

import base64
import binascii
import hashlib
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol
from zoneinfo import ZoneInfo

import gideon
from gideon.host import (
    apply,
    audit,
    backup,
    backuplock,
    backuproots,
    backupset,
    cas,
    courts,
    derivedstores,
    drillturn,
    nogpu,
    owui,
    pgbackrest,
    protectedcopy,
    report,
    secrets,
    site,
    sshtarget,
    stack,
    stores,
    turndoor,
    unitstate,
)
from gideon.host.images import load_image_lock
from gideon.host.index import bindingcheck, level, matterslayout, reserve
from gideon.host.lock import load_host_lock
from gideon.host.models import load_models_lock, select_profile
from gideon.host.render import RenderInputs
from gideon.host.render import command as render_command
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.drill import (
    DRILL_OPENSEARCH_DATA_ROOT,
    DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
    DRILL_PORT,
    DRILL_PROTECTED_ROOT,
    DRILL_QDRANT_DATA_ROOT,
    DRILL_QDRANT_SNAPSHOTS_ROOT,
    DRILL_ROOT,
    drill_compose_document,
    drill_relays,
)
from gideon.host.render.facts import HostFacts
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_ROOT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_SNAPSHOTS_ROOT,
)
from gideon.host.render.owui import OWUI_DATA_DIR
from gideon.host.render.qdrant import (
    QDRANT_DATA_ROOT,
    QDRANT_SERVICE_NAME,
    QDRANT_SNAPSHOTS_ROOT,
)
from gideon.host.render.systemd import (
    DRILL_ENGINE_WAIT_SECONDS,
    DRILL_RETRY_TIME,
    NIGHTLY_SERVICE_UNIT,
)
from gideon.host.render.worker import GENERATION_PATTERN
from gideon.host.render.yamlout import dump
from gideon.host.report import (
    Problem,
    StageResult,
    command_detail,
    print_stage,
    refusal,
)
from gideon.host.site import SiteConfig
from gideon.host.stages import IDENTIFIER, aware_now, psql_argv, run_stage, table_parts
from gideon.host.steps.disk import data_directory_permissions
from gideon.host.sysio import (
    Host,
    LchownHost,
    LockingHost,
    PathLike,
    ReadBytesHost,
    RealHost,
)

STAGES: Final = (
    "teardown-before", "prepare", "tarball", "verify", "postgres", "counts", "frontend",
    "cas-walk", "retrieval-read", "put-back", "served-turn", "teardown", "protected", "audit",
)

_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_PREPARE_FIX: Final = "Repair the drill directory and render inputs, then retry."
_TARBALL_FIX: Final = "Repair the backup set's secrets tarball, then retry."
_VERIFY_FIX: Final = "Repair the pgBackRest repository, then retry."
_COUNTS_FIX: Final = "Repair the restored database, then retry."
_DRILL_TIMEOUT: Final = 18000.0
# exempt: poll the engine lock twice a minute while the running evaluation finishes.
_ENGINE_POLL_SECONDS: Final = 30
_AGE_MAGIC: Final = b"age-encryption.org/v1"
_CLEANUP_NAMES: Final = (
    "postgres", "openwebui", "compose.yaml", "walk", os.path.basename(DRILL_PROTECTED_ROOT),
    os.path.basename(DRILL_QDRANT_DATA_ROOT),
    os.path.basename(DRILL_QDRANT_SNAPSHOTS_ROOT),
    os.path.basename(DRILL_OPENSEARCH_DATA_ROOT),
    os.path.basename(DRILL_OPENSEARCH_SNAPSHOTS_ROOT),
)
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
AUDIT_KIND: Final = "backup_drill"
REFUSED_LOCK_KEY: Final = "refused_lock"
ENGINE_LOCK_CODE: Final = "engine"


class DrillHost(ReadBytesHost, LockingHost, LchownHost, Protocol):
    """The drill's host with byte reads and the shared advisory lock pair."""


def _root_fix() -> str:
    return report.root_fix("backup drill")


def _apply_fix() -> str:
    return report.apply_fix()


def _tools_fix() -> str:
    return f"Run {report.command('host provision --only host-tools')}, then retry."


def _set_fix() -> str:
    return f"Run {report.command('backup run')}, then retry."


def _age_fix() -> str:
    return f"Run {report.command('backup run')}, then retry."


def _walk_fix() -> str:
    return (
        "Remove the named object's path from the set's copy; where the live store's read refuses it, "
        "move that path aside and write its bytes again from their source "
        "(docs/runbooks/backup-restore.md §4); then run "
        f"{report.command('backup run')}, then retry."
    )


def _read_fix() -> str:
    return f"Run {report.command('backup run')}, then retry."


def _service_user_fix() -> str:
    return f"Run {report.command('host provision --only service-user')}, then retry."


def _full_backup_fix() -> str:
    return f"Run {report.command('backup run --full')}, then retry."


def _turn_fix() -> str:
    return f"Run {report.command('engine verify')}, then run {report.command('backup drill')} again."


@dataclass(frozen=True, slots=True)
class _DrillContext:
    config: SiteConfig
    checkout: str
    drilled_set: backupset.SetRef
    inputs: RenderInputs
    no_gpu: bool


type _ProtectedState = Literal["unset", "unreadable", "no-copy", "stale", "failed", "ok", "not-run"]
_PROTECTED_PASS_STATES: Final = frozenset({"unset", "ok"})


@dataclass(frozen=True, slots=True)
class DrillOutcome:
    """The local drill including its audit write, and the protected pass's state."""

    local_ok: bool
    protected_state: _ProtectedState

    @property
    def ok(self) -> bool:
        return self.local_ok and self.protected_state in _PROTECTED_PASS_STATES


def _refuse(problem: str, fix: str) -> DrillOutcome:
    print(refusal("backup drill", problem, fix), file=sys.stderr)
    return DrillOutcome(False, "not-run")


def _load_error_rows(errors: Sequence[object]) -> None:
    for error in errors:
        problem = getattr(error, "problem", "render input is invalid")
        fix = getattr(error, "fix", _PREPARE_FIX)
        _refuse(str(problem), str(fix))


def _context(
    io: Host,
    *,
    rendered_dir: PathLike,
    site_path: PathLike,
    checkout: Path,
) -> _DrillContext | None:
    loaded_site = site.load_site(Path(site_path), host=io)
    if loaded_site.errors or loaded_site.config is None:
        _load_error_rows(loaded_site.errors)
        return None

    try:
        has_bash = io.exists("/usr/bin/bash")
        no_gpu = nogpu.is_no_gpu_host(io)
    except OSError as exc:
        _refuse(f"cannot inspect drill prerequisites: {exc}.", _tools_fix())
        return None
    if not has_bash:
        _refuse("backup drill tool is missing: /usr/bin/bash.", _tools_fix())
        return None

    compose_path = Path(rendered_dir) / "compose.yaml"
    try:
        has_compose = io.exists(compose_path)
    except OSError as exc:
        _refuse(f"cannot inspect rendered Compose state: {exc}.", _apply_fix())
        return None
    if not has_compose:
        _refuse(f"rendered Compose file is missing: {compose_path}.", _apply_fix())
        return None

    try:
        sets = backupset.list_sets(io)
    except OSError as exc:
        _refuse(f"cannot list local backup sets: {exc}.", _set_fix())
        return None
    local_set = next(
        (ref for ref in sets if ref.complete and ref.manifest is not None), None
    )
    if local_set is None:
        _refuse("no complete local backup set is available.", _set_fix())
        return None
    assert local_set.manifest is not None
    if backupset.predates_cipher(local_set.manifest):
        _refuse(
            backupset.predates_cipher_detail(local_set.manifest),
            backupset.predates_cipher_fix(new_set=True),
        )
        return None

    lock_result = load_host_lock(checkout / "host.lock", host=io)
    image_result = load_image_lock(checkout / "images.lock", host=io)
    models_result = load_models_lock(checkout / "models.lock", host=io)
    if lock_result.errors:
        _load_error_rows(lock_result.errors)
    if image_result.errors:
        _load_error_rows(image_result.errors)
    if models_result.errors:
        _load_error_rows(models_result.errors)
    if (
        lock_result.lock is None
        or image_result.lock is None
        or models_result.lock is None
    ):
        return None

    profile = select_profile(models_result.lock, loaded_site.config.hardware_profile)
    if isinstance(profile, Problem):
        _refuse(profile.problem, profile.fix)
        return None

    try:
        templates = render_command.load_templates(io, checkout)
    except (OSError, UnicodeError, ValueError) as exc:
        _refuse(f"drill render template loading failed: {exc}.", _PREPARE_FIX)
        return None

    court_map = None
    source_digests: dict[str, str] = {}
    service_gid = 0
    if not no_gpu:
        loaded_courts = courts.load_court_map(checkout / "courts.yaml", host=io)
        if loaded_courts.errors or loaded_courts.court_map is None:
            _load_error_rows(loaded_courts.errors)
            return None
        court_map = loaded_courts.court_map
        try:
            source_digests = render_command.gather_source_digests(io, checkout)
        except ValueError as exc:
            _refuse(str(exc), "Restore the named path from the release checkout, then retry.")
            return None
        try:
            gid = secrets.service_group_gid(io)
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse(f"cannot read the service group: {exc}.", _service_user_fix())
            return None
        if gid is None:
            _refuse(secrets.SERVICE_GROUP_PROBLEM, _service_user_fix())
            return None
        service_gid = gid

    inputs = RenderInputs(
        site=loaded_site.config,
        lock=lock_result.lock,
        images=image_result.lock,
        facts=HostFacts((), service_gid=service_gid),
        profile=profile,
        templates=templates,
        release=gideon.__version__,
        secrets={},
        checkout=os.fspath(checkout),
        source_digests=source_digests,
        courts=court_map,
        no_gpu=no_gpu,
    )
    audit_problem = audit.probe(io, rendered_dir)
    if audit_problem is not None:
        _refuse(
            f"audit writer is unavailable: {audit_problem}",
            stack.logs_fix(rendered_dir, "postgres"),
        )
        return None
    return _DrillContext(
        loaded_site.config,
        os.fspath(checkout),
        local_set,
        inputs,
        no_gpu,
    )


def _drill_path(name: str) -> str:
    path = os.path.join(DRILL_ROOT, name)
    if not path.startswith(DRILL_ROOT + os.sep):
        raise ValueError(f"unsafe drill path: {path}")
    return path


def _cleanup(
    io: Host,
    *,
    stage: str,
    fix: str,
) -> StageResult | None:
    first_failure: StageResult | None = None
    for name in _CLEANUP_NAMES:
        path = _drill_path(name)
        if path == DRILL_PROTECTED_ROOT:
            problem = _remove_protected(io)
            if problem is not None and first_failure is None:
                first_failure = StageResult(stage, False, problem.problem, problem.fix)
            continue
        result = run_stage(
            io,
            stage,
            ["rm", "-rf", path],
            f"removed {path}",
            fix,
        )
        if not result.ok and first_failure is None:
            first_failure = result
    return first_failure


def _teardown_existing(io: Host, stage: str) -> StageResult:
    compose_path = _drill_path("compose.yaml")
    try:
        has_compose = io.exists(compose_path)
    except OSError as exc:
        return StageResult(
            stage,
            False,
            f"cannot inspect the previous drill: {exc}",
            _PREPARE_FIX,
        )

    first_failure: StageResult | None = None
    if has_compose:
        down = run_stage(
            io,
            stage,
            stack.compose_argv(DRILL_ROOT, "down", "-v", "--remove-orphans"),
            "tore down the previous drill project",
            _PREPARE_FIX,
        )
        if not down.ok:
            first_failure = down
    cleanup_failure = _cleanup(
        io,
        stage=stage,
        fix=_PREPARE_FIX,
    )
    if first_failure is not None:
        return first_failure
    if cleanup_failure is not None:
        return cleanup_failure
    detail = "removed the previous drill project" if has_compose else "no previous drill project"
    return StageResult(stage, True, detail, "")


def _prepare_postgres(
    io: Host, context: _DrillContext, *, rendered_dir: PathLike, repository_source: str | None = None,
) -> StageResult | None:
    compose_path = _drill_path("compose.yaml")
    postgres_path = _drill_path("postgres")
    try:
        compose = (
            drill_compose_document(context.inputs) if repository_source is None
            else drill_compose_document(context.inputs, repository_source=repository_source)
        )
        document = dump(compose)
        io.write_text(compose_path, document, mode=0o644)
    except (OSError, TypeError, ValueError) as exc:
        return StageResult(
            "prepare",
            False,
            f"drill Compose document could not be written: {exc}",
            _PREPARE_FIX,
        )

    # The drill runs the same image as production, so the running production
    # service answers for the ids before the drill project exists.
    identity, failure = pgbackrest.container_identity(io, rendered_dir)
    if failure is not None or identity is None:
        return StageResult(
            "prepare",
            False,
            (
                failure.problem
                if failure is not None and failure.problem is not None
                else "Postgres identity lookup failed"
            ),
            (failure.fix if failure is not None and failure.fix else _PREPARE_FIX),
        )
    uid, gid = identity
    try:
        io.mkdir(postgres_path, mode=0o750, parents=True, exist_ok=True)
        io.chown(postgres_path, uid, gid)
    except OSError as exc:
        return StageResult(
            "prepare", False, f"drill data directories could not be prepared: {exc}", _PREPARE_FIX,
        )
    return None


def _prepare_stage(io: Host, context: _DrillContext, *, rendered_dir: PathLike) -> StageResult:
    failure = _prepare_postgres(io, context, rendered_dir=rendered_dir)
    if failure is not None:
        return failure
    openwebui_path = _drill_path("openwebui")
    frontend_uid, frontend_gid, frontend_mode = data_directory_permissions(OWUI_DATA_DIR)
    try:
        io.mkdir(openwebui_path, mode=frontend_mode, parents=True, exist_ok=True)
    except OSError as exc:
        return StageResult(
            "prepare",
            False,
            f"drill data directories could not be prepared: {exc}",
            _PREPARE_FIX,
        )

    assert context.drilled_set.manifest is not None
    source = backuproots.carrying(
        backuproots.held(
            io,
            backupset.inventory_roots(context.drilled_set.manifest.checkout),
            context.drilled_set,
        ),
        backupset.FRONTEND_UPLOADS,
    ).copy
    copy = run_stage(
        io,
        "prepare",
        ["rsync", "-a", source.rstrip("/") + "/", openwebui_path.rstrip("/") + "/"],
        "prepared the drill data directories and uploads",
        _PREPARE_FIX,
    )
    if not copy.ok:
        return copy
    # Archive mode also restores the source directory's permissions and owner.
    try:
        io.chmod(openwebui_path, frontend_mode)
        io.chown(openwebui_path, frontend_uid, frontend_gid)
    except OSError as exc:
        return StageResult(
            "prepare", False, f"could not secure the drill frontend directory: {exc}", _PREPARE_FIX,
        )
    return copy


def parse_age_header(data: bytes, recipients: int) -> Problem | None:
    """Validate the structural age header without inspecting its ciphertext."""

    if not isinstance(data, bytes):
        return Problem("Age ciphertext is not bytes.", _age_fix())
    lines = data.splitlines()
    if not lines or lines[0] != _AGE_MAGIC:
        return Problem("Age ciphertext has the wrong header.", _age_fix())
    mac = next(
        (index for index, line in enumerate(lines[1:], start=1) if line.startswith(b"---")),
        None,
    )
    if mac is None:
        return Problem("Age ciphertext has no header MAC line.", _age_fix())
    stanza_count = sum(line.startswith(b"-> X25519 ") for line in lines[1:mac])
    if stanza_count == 0:
        return Problem("Age ciphertext has no X25519 recipient stanza.", _age_fix())
    if stanza_count != recipients:
        return Problem(
            f"Age ciphertext has {stanza_count} X25519 recipient stanza(s); "
            f"the manifest names {recipients}.",
            _age_fix(),
        )
    return None


def _tarball_stage(
    io: Host,
    context: _DrillContext,
) -> StageResult:
    assert context.drilled_set.manifest is not None
    tarball = os.path.join(context.drilled_set.path, backupset.TARBALL_NAME)
    try:
        hashed = io.run(["sha256sum", tarball])
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("tarball", False, f"tarball hash failed: {exc}", _TARBALL_FIX)
    if hashed.returncode != 0:
        return StageResult(
            "tarball",
            False,
            f"tarball hash failed: {command_detail(hashed)}",
            _TARBALL_FIX,
        )
    try:
        hashes = backupset.parse_sha256sum(hashed.stdout)
    except ValueError as exc:
        return StageResult("tarball", False, f"tarball hash was malformed: {exc}", _TARBALL_FIX)
    if hashes.get(tarball, "").casefold() != context.drilled_set.manifest.tarball_sha256.casefold():
        return StageResult("tarball", False, "tarball hash does not match the manifest", _TARBALL_FIX)

    script = (
        "set -o pipefail; head -c 4096 -- "
        + shlex.quote(tarball)
        + " | base64 -w0"
    )
    try:
        inspected = io.run(["bash", "-c", script])
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("tarball", False, f"age header probe failed: {exc}", _TARBALL_FIX)
    if inspected.returncode != 0:
        return StageResult(
            "tarball",
            False,
            f"age header probe failed: {command_detail(inspected)}",
            _TARBALL_FIX,
        )
    try:
        decoded = base64.b64decode(inspected.stdout, validate=True)
    except (ValueError, binascii.Error) as exc:
        return StageResult("tarball", False, f"age header was not base64: {exc}", _TARBALL_FIX)
    recipient_count = len(context.drilled_set.manifest.recipients)
    problem = parse_age_header(decoded, recipient_count)
    if problem is not None:
        return StageResult("tarball", False, problem.problem, problem.fix)
    return StageResult(
        "tarball",
        True,
        f"the secrets tarball hash and age header passed for {recipient_count} recipient stanza(s)",
        "",
    )


def _verify_stage(io: Host) -> StageResult:
    problem = pgbackrest.verify(io, pgbackrest.verify_argv(DRILL_ROOT))
    if problem is not None:
        return StageResult("verify", False, problem, _VERIFY_FIX)
    found = pgbackrest.info(io, DRILL_ROOT, running=False)
    cipher_problem = pgbackrest.require_cipher(found)
    if cipher_problem is not None:
        return StageResult("verify", False, cipher_problem.problem, cipher_problem.fix)
    return StageResult("verify", True, f"pgBackRest repository verification reported status: ok; repository cipher {found.cipher}", "")


def _postgres_stage(
    io: Host,
    *,
    sleep: Callable[[float], None],
    manifest: backupset.Manifest,
    no_gpu: bool,
) -> StageResult:
    postgres_fix = stack.logs_fix(DRILL_ROOT, "postgres")
    restore_options = ["--type=immediate", "--archive-mode=off"]
    if not no_gpu:
        restore_options.append("--target-action=promote")
    restored = run_stage(
        io,
        "postgres",
        pgbackrest.run_argv(
            DRILL_ROOT,
            "restore",
            "--delta",
            f"--set={manifest.pgbackrest_label}",
            *restore_options,
        ),
        "restored the drill Postgres database",
        postgres_fix,
        timeout=_DRILL_TIMEOUT,
    )
    if not restored.ok:
        return restored
    started = run_stage(
        io,
        "postgres",
        stack.compose_argv(DRILL_ROOT, "up", "-d", "postgres"),
        "started drill Postgres",
        postgres_fix,
    )
    if not started.ok:
        return started
    ready, detail, _ = apply.wait_for_services(
        io,
        DRILL_ROOT,
        ("postgres",),
        sleep,
        exact=False,
        require_healthy=True,
    )
    if not ready:
        return StageResult(
            "postgres",
            False,
            detail,
            stack.logs_fix(DRILL_ROOT, "postgres"),
        )
    return StageResult("postgres", True, "drill Postgres is healthy", "")


def _counts_stage(
    io: Host,
    *,
    manifest: backupset.Manifest,
) -> StageResult:
    drifted: list[tuple[str, int]] = []
    missing: list[str] = []
    emptied: list[str] = []
    tables = 0
    listing_sql = (
        "SELECT schemaname||'.'||relname FROM pg_stat_user_tables "
        "ORDER BY schemaname, relname;\n"
    )
    for database, expected_mapping in manifest.row_counts.items():
        if IDENTIFIER.fullmatch(database) is None:
            return StageResult("counts", False, f"invalid database name {database}", _COUNTS_FIX)
        expected = dict(expected_mapping)
        tables += len(expected)
        if any(table_parts(table) is None for table in expected):
            return StageResult("counts", False, f"invalid table name for {database}", _COUNTS_FIX)
        argv = psql_argv(DRILL_ROOT, database, on_error_stop=True)
        try:
            listing = io.run(argv, input=listing_sql)
        except (OSError, subprocess.SubprocessError) as exc:
            return StageResult("counts", False, f"table listing failed for {database}: {exc}", _COUNTS_FIX)
        if listing.returncode != 0:
            return StageResult(
                "counts", False, f"table listing failed for {database}: {command_detail(listing)}", _COUNTS_FIX
            )
        # backup run lists the same way and counts only these names, so the manifest holds no other.
        inventory = {line.strip() for line in listing.stdout.splitlines() if table_parts(line.strip()) is not None}
        missing.extend(set(expected) - inventory)
        present = set(expected) & inventory
        if not present:
            continue
        statements: list[str] = []
        for table in sorted(present):
            parts = table_parts(table)
            assert parts is not None
            schema, relation = parts
            statements.append(f"SELECT '{table}', count(*) FROM {schema}.{relation};")
        try:
            result = io.run(
                argv,
                input="\n".join(statements) + "\n",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return StageResult("counts", False, f"row count query failed for {database}: {exc}", _COUNTS_FIX)
        if result.returncode != 0:
            return StageResult(
                "counts",
                False,
                f"row count query failed for {database}: {command_detail(result)}",
                _COUNTS_FIX,
            )
        actual: dict[str, int] = {}
        for line in result.stdout.splitlines():
            name, separator, count_text = line.partition("|")
            if (
                not separator or not count_text.isascii() or not count_text.isdecimal()
                or name not in present or name in actual
            ):
                return StageResult("counts", False, f"invalid row count output for {database}", _COUNTS_FIX)
            actual[name] = int(count_text)
        if set(actual) != present:
            return StageResult(
                "counts", False, f"row counts were missing for {database}: {', '.join(sorted(present - set(actual)))}", _COUNTS_FIX
            )
        for name, count in actual.items():
            if expected[name] > 0 and count == 0:
                emptied.append(name)
            elif count != expected[name]:
                drifted.append((name, count - expected[name]))
    clauses: list[str] = []
    if drifted:
        differences = ", ".join(f"{name} {difference:+d}" for name, difference in sorted(drifted))
        clauses.append(f"{len(drifted)} table(s) drift from the manifest: {differences} (the writer's rows since the boundary)")
    if missing:
        clauses.append("absent from the restored database: " + ", ".join(sorted(missing)))
    if emptied:
        clauses.append("restored empty: " + ", ".join(sorted(emptied)))
    detail = "; ".join(clauses) if clauses else f"restored row counts match the manifest ({tables} tables)"
    return StageResult("counts", True, detail, "")


def _frontend_stage(
    io: Host,
    *,
    sleep: Callable[[float], None],
    client_factory: Callable[[], owui.Client] | None,
) -> StageResult:
    started = run_stage(
        io,
        "frontend",
        stack.compose_argv(DRILL_ROOT, "up", "-d", "open-webui"),
        "started the drill frontend",
        stack.logs_fix(DRILL_ROOT, "open-webui"),
    )
    if not started.ok:
        return started
    try:
        client = (
            client_factory()
            if client_factory is not None
            else owui.Client(f"http://127.0.0.1:{DRILL_PORT}")
        )
        ready = owui.wait_ready(client, attempts=60, sleep=sleep)
    except (owui.OwuiError, OSError, subprocess.SubprocessError) as exc:
        return StageResult(
            "frontend",
            False,
            f"drill frontend readiness failed: {exc}",
            stack.logs_fix(DRILL_ROOT, "open-webui"),
        )
    if not ready.ok:
        return StageResult(
            "frontend",
            False,
            ready.problem or "drill frontend is not ready",
            stack.logs_fix(DRILL_ROOT, "open-webui"),
        )
    return StageResult("frontend", True, "drill frontend is healthy after migrations", "")


def _store_root(io: Host, context: _DrillContext) -> backuproots.HeldRoot:
    """Bind the set's copy of the content-addressed store."""

    assert context.drilled_set.manifest is not None
    return backuproots.carrying(
        backuproots.held(
            io, backupset.inventory_roots(context.drilled_set.manifest.checkout), context.drilled_set
        ),
        os.fspath(cas.ROOT),
    )


def _cas_walk_stage(
    io: Host,
    context: _DrillContext,
    measured: bool,
    clock: Callable[[], float],
    *,
    verified_store: backuproots.HeldRoot | None = None,
) -> tuple[StageResult, int | None, float]:
    """Hash the set's store copy and check the restored documents' object references."""

    started = clock() if measured else 0.0
    objects: int | None = None

    def result(ok: bool, detail: str, fix: str = "") -> tuple[StageResult, int | None, float]:
        seconds = max(0.0, clock() - started) if measured else 0.0
        if ok:
            detail += f"; {seconds:.1f} s"
        return StageResult("cas-walk", ok, detail, "" if ok else fix or _walk_fix()), objects, seconds

    root = verified_store
    if root is None:
        root = _store_root(io, context)
        problem = root.verify()
        if problem is not None:
            return result(False, problem.problem)
    scratch_dir = _drill_path("walk")
    try:
        io.mkdir(scratch_dir, mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        return result(False, f"store walk directory could not be prepared: {exc}")
    walk = root.walk(scratch_dir)
    if isinstance(walk, Problem):
        return result(False, walk.problem, walk.fix)
    objects = walk.objects
    if walk.failed:
        return result(
            False,
            f"{len(walk.failed)} object(s) do not hash to their names: {', '.join(walk.failed[:10])}",
        )
    names = frozenset(walk.names)
    statement = (
        "SELECT doc_id, coalesce(sha256, ''), coalesce(canonical_text_sha256, '') "
        "FROM documents WHERE sha256 IS NOT NULL OR canonical_text_sha256 IS NOT NULL;\n"
    )
    try:
        queried = io.run(psql_argv(DRILL_ROOT, "gideon", on_error_stop=True), input=statement)
    except (OSError, subprocess.SubprocessError) as exc:
        return result(False, f"document object query failed: {exc}")
    if queried.returncode != 0:
        return result(False, f"document object query failed: {command_detail(queried)}")
    documents = 0
    missing = 0
    missing_ids: list[str] = []
    for line in queried.stdout.splitlines():
        fields = line.split("|")
        if (
            len(fields) != 3
            or _SHA256.fullmatch(fields[0]) is None
            or any(name and _SHA256.fullmatch(name) is None for name in fields[1:])
        ):
            return result(False, "document object query returned a malformed line")
        documents += 1
        if any(name and name not in names for name in fields[1:]):
            missing += 1
            if len(missing_ids) < 10:
                missing_ids.append(fields[0])
    if missing:
        return result(False, f"{missing} document row(s) name objects the set lacks: {', '.join(missing_ids)}")
    return result(
        True,
        f"walked {walk.objects} object(s) ({walk.bytes} bytes), every object hashes to its name; "
        f"{documents} document row(s) name objects the set holds",
    )


@dataclass(frozen=True, slots=True)
class _ChunkRow:
    """One restored chunk's identifiers, object, code-point offsets, hash, and tokens."""

    chunk_id: str
    doc_id: str
    object_name: str
    char_start: int
    char_end: int
    content_hash: str
    token_count: int


def _retrieval_read_stage(
    io: ReadBytesHost,
    context: _DrillContext,
    measured: bool,
    clock: Callable[[], float],
) -> tuple[StageResult, float]:
    """Read one restored chunk from its verified object without exposing its text."""

    started = clock() if measured else 0.0

    def result(ok: bool, detail: str, *, show_seconds: bool = True) -> tuple[StageResult, float]:
        seconds = max(0.0, clock() - started) if measured else 0.0
        if ok and show_seconds:
            detail += f"; {seconds:.1f} s"
        return StageResult("retrieval-read", ok, detail, "" if ok else _read_fix()), seconds

    statement = (
        "SELECT c.chunk_id, c.doc_id, d.canonical_text_sha256, c.char_start, c.char_end, "
        "c.content_hash, c.token_count FROM chunks c JOIN documents d ON d.doc_id = c.doc_id "
        "ORDER BY c.chunk_id LIMIT 1;\n"
    )
    try:
        queried = io.run(psql_argv(DRILL_ROOT, "gideon", on_error_stop=True), input=statement)
    except (OSError, subprocess.SubprocessError) as exc:
        return result(False, f"chunk query failed: {exc}")
    if queried.returncode != 0:
        return result(False, f"chunk query failed: {command_detail(queried)}")
    if not queried.stdout:
        return result(True, "the restored record holds no chunk; nothing to read", show_seconds=False)
    lines = queried.stdout.splitlines()
    fields = lines[0].split("|")
    if (
        len(lines) != 1 or len(fields) != 7
        or any(_SHA256.fullmatch(fields[index]) is None for index in (0, 1, 2, 5))
        or any(not fields[index].isascii() or not fields[index].isdecimal() for index in (3, 4, 6))
    ):
        return result(False, "chunk query returned a malformed row")
    chunk = _ChunkRow(fields[0], fields[1], fields[2], int(fields[3]), int(fields[4]), fields[5], int(fields[6]))
    if chunk.char_start >= chunk.char_end or chunk.token_count <= 0:
        return result(False, "chunk query returned a malformed row")
    data = cas.get(io, chunk.object_name, root=_store_root(io, context).copy)
    if isinstance(data, Problem):
        return result(False, data.problem)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return result(False, f"object {chunk.object_name} is not UTF-8")
    content = text[chunk.char_start:chunk.char_end]
    if not content or hashlib.sha256(content.encode("utf-8")).hexdigest() != chunk.content_hash:
        return result(False, f"chunk {chunk.chunk_id} text does not hash to its content hash")
    return result(
        True,
        f"read chunk {chunk.chunk_id} of document {chunk.doc_id}: {len(content)} character(s), "
        f"{chunk.token_count} token(s), from object {chunk.object_name}",
    )


def _live_generation(io: Host) -> str | None | Problem:
    statement = (
        "SELECT gen_id FROM public.index_generations "
        "WHERE collection = 'caselaw' AND state = 'live' ORDER BY gen_id;\n"
    )
    fix = stack.logs_fix(DRILL_ROOT, "postgres")
    try:
        queried = io.run(psql_argv(DRILL_ROOT, "gideon", on_error_stop=True), input=statement)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return Problem(f"live generation query failed: {type(exc).__name__}", fix)
    if queried.returncode != 0:
        return Problem(f"live generation query failed (exit {queried.returncode})", fix)
    names = queried.stdout.splitlines()
    if len(names) > 1:
        return Problem(
            "the restored record has multiple live caselaw generations",
            f"Run {report.command('index report')} and restore a single live caselaw generation, "
            f"then run {report.command('backup run --full')} and retry.",
        )
    if not names:
        return None
    if re.fullmatch(GENERATION_PATTERN, names[0]) is None:
        return Problem("live generation query returned an invalid generation name", fix)
    return names[0]


def _service_account(io: Host) -> backupset.AccountIds | Problem:
    try:
        account = backupset.gideon_account_ids(io)
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"cannot read the gideon service account: {exc}", _service_user_fix())
    if account is None:
        return Problem("the gideon service account is missing or invalid", _service_user_fix())
    return account


def _prepare_store_roots(io: Host, context: _DrillContext) -> set[str] | Problem:
    """Prepare the store mounts and return the drill paths of the copied snapshots."""

    assert context.drilled_set.manifest is not None
    held = backuproots.held(
        io, backupset.inventory_roots(context.drilled_set.manifest.checkout), context.drilled_set,
    )
    account = _service_account(io)
    if isinstance(account, Problem):
        return account

    copied: set[str] = set()
    for source, destination, snapshots in (
        (QDRANT_DATA_ROOT, DRILL_QDRANT_DATA_ROOT, False),
        (QDRANT_SNAPSHOTS_ROOT, DRILL_QDRANT_SNAPSHOTS_ROOT, True),
        (OPENSEARCH_DATA_ROOT, DRILL_OPENSEARCH_DATA_ROOT, False),
        (OPENSEARCH_SNAPSHOTS_ROOT, DRILL_OPENSEARCH_SNAPSHOTS_ROOT, True),
    ):
        uid, gid, mode = data_directory_permissions(source, gideon_ids=(account.uid, account.gid))
        try:
            io.mkdir(destination, mode=mode, parents=True, exist_ok=True)
            if snapshots:
                root = backuproots.carrying(held, source)
                if root.present:
                    try:
                        copy = io.run(["rsync", "-a", root.copy + "/", destination + "/"])
                    except FileNotFoundError:
                        return Problem("cannot run rsync to copy the drill snapshots", _tools_fix())
                    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                        return Problem(f"could not copy {source}: {type(exc).__name__}", _PREPARE_FIX)
                    if copy.returncode != 0:
                        return Problem(f"could not copy {source} (rsync exit {copy.returncode})", _PREPARE_FIX)
                    copied.add(destination)
            # An archive copy can carry the source directory's ownership and mode.
            io.chmod(destination, mode)
            io.chown(destination, uid, gid)
        except OSError as exc:
            return Problem(f"could not prepare {destination}: {exc}", _PREPARE_FIX)
    return copied


def _claim_engine(
    io: LockingHost, now: datetime, sleep: Callable[[float], None],
) -> backuplock.Claim:
    announced = False
    nightly_active = False

    def nightly_condition() -> backuplock.Condition:
        nonlocal nightly_active
        active = unitstate.is_active(io, NIGHTLY_SERVICE_UNIT)
        if isinstance(active, Problem):
            return backuplock.Condition(active)
        nightly_active = active
        if not active:
            return backuplock.Condition()
        return backuplock.Condition(
            Problem(
                f"the engine lock is kept for the nightly run ({NIGHTLY_SERVICE_UNIT}).",
                "Wait for the nightly run to finish, then retry.",
            ),
            held=True,
        )

    def poll(seconds: float) -> None:
        nonlocal announced
        if not announced:
            who = NIGHTLY_SERVICE_UNIT
            if not nightly_active:
                try:
                    holder = backuplock.held_by(io, lock=backuplock.ENGINE_LOCK).record
                except (OSError, UnicodeError):
                    holder = None
                who = "another GIDEON command"
                if holder is not None:
                    who = f"{report.one_line(holder.command)} (pid {holder.pid})"
            print(f"put-back: waiting for the engine lock held by {who}", flush=True)
            announced = True
        sleep(seconds)

    return backuplock.claim(
        io, command=report.command_name("backup drill"), now=now, lock=backuplock.ENGINE_LOCK,
        wait_seconds=DRILL_ENGINE_WAIT_SECONDS, poll_seconds=_ENGINE_POLL_SECONDS, sleep=poll,
        condition=nightly_condition,
    )


def _turn_reply_detail(reply: drillturn.TurnReply) -> str:
    fields: list[str] = [reply.kind]
    if reply.status is not None:
        fields.append(f"HTTP {reply.status}")
    if reply.code is not None:
        fields.append(f"code {reply.code}")
    if reply.end is not None:
        fields.append(f"end {reply.end}")
    return ", ".join(fields)


@dataclass(frozen=True, slots=True)
class _PutBackOutcome:
    stage: StageResult
    seconds: float
    recovered: tuple[derivedstores.StoreRecovery, ...] | None
    level_report: level.LevelReport | None
    live_generation: str | None
    started: float | None
    lost_index: drillturn.TurnReply | None
    engine_refused: bool


def _put_back_stage(
    io: LockingHost,
    context: _DrillContext,
    *,
    engine_lock: ExitStack,
    now: datetime,
    sleep: Callable[[float], None],
    clock: Callable[[], float] | None,
) -> _PutBackOutcome:
    """Put the derived stores back and level them against the restored record."""

    name = "put-back"
    started = None
    recovered: tuple[derivedstores.StoreRecovery, ...] | None = None
    level_report: level.LevelReport | None = None
    live_generation: str | None = None
    lost_index: drillturn.TurnReply | None = None

    def result(
        ok: bool, detail: str, fix: str = "", *, show_seconds: bool = False, engine_refused: bool = False,
    ) -> _PutBackOutcome:
        seconds = max(0.0, clock() - started) if clock is not None and started is not None else 0.0
        if show_seconds:
            detail += f"; {seconds:.1f} s"
        return _PutBackOutcome(
            StageResult(name, ok, detail, fix), seconds, recovered, level_report,
            live_generation, started, lost_index, engine_refused,
        )

    replayed = stores.replay_reach(io, DRILL_ROOT, sleep=sleep)
    if isinstance(replayed, Problem):
        return result(False, replayed.problem, replayed.fix)
    converged = stores.converge(io, DRILL_ROOT, context.checkout)
    if converged.problem is not None:
        return result(False, converged.problem, converged.fix)
    live = _live_generation(io)
    if isinstance(live, Problem):
        return result(False, live.problem, live.fix)
    live_generation = live

    present_sources = _prepare_store_roots(io, context)
    if isinstance(present_sources, Problem):
        return result(False, present_sources.problem, present_sources.fix)

    if live_generation is not None:
        claim = _claim_engine(io, now, sleep)
        if claim.refusal is not None:
            return result(False, claim.refusal.detail, claim.refusal.fix, engine_refused=claim.held)
        if claim.taken:
            engine_lock.callback(backuplock.release_claim, io, claim, lock=backuplock.ENGINE_LOCK)

        api_services = (*(row.service_name for row in drill_relays(context.inputs)), API_SERVICE_NAME)
        api_up = run_stage(
            io, name, stack.compose_argv(DRILL_ROOT, "up", "-d", *api_services),
            "start the drill API and relays", stack.logs_fix(DRILL_ROOT, *api_services),
        )
        if not api_up.ok:
            return result(False, api_up.detail, api_up.fix)
        ready, detail, service = apply.wait_for_services(
            io, DRILL_ROOT, api_services, sleep, exact=False, require_healthy=True,
            fail_on_command_error=True,
        )
        if not ready:
            return result(False, detail, stack.logs_fix(DRILL_ROOT, service))

    services = (QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME)
    started = clock() if clock is not None else None
    up = run_stage(
        io, name, stack.compose_argv(DRILL_ROOT, "up", "-d", *services),
        "start the drill's derived stores", stack.logs_fix(DRILL_ROOT, *services),
    )
    if not up.ok:
        return result(False, up.detail, up.fix)
    ready, detail, service = apply.wait_for_services(
        io, DRILL_ROOT, services, sleep, exact=False, require_healthy=True,
        wait_seconds=apply.STORE_TIER_WAIT_SECONDS, fail_on_command_error=True,
    )
    if not ready:
        return result(False, detail, stack.logs_fix(DRILL_ROOT, service))

    if live_generation is not None:
        _, lost_index = drillturn.send(io)
        if lost_index.kind != "unavailable":
            fix = _full_backup_fix() if lost_index.kind == "answered" else _turn_fix()
            return result(False, f"lost-index turn returned {_turn_reply_detail(lost_index)}", fix)

    recovery = derivedstores.recover_all(
        io, DRILL_ROOT, present_sources=present_sources,
        qdrant_root=DRILL_QDRANT_SNAPSHOTS_ROOT, opensearch_root=DRILL_OPENSEARCH_SNAPSHOTS_ROOT,
    )
    if isinstance(recovery, Problem):
        return result(False, recovery.problem, recovery.fix)
    recovered = recovery
    levelled = level.level_all(io, DRILL_ROOT, recovered=recovered, command_path="backup drill")
    if isinstance(levelled, Problem):
        return result(False, levelled.problem, levelled.fix)
    level_report = levelled
    clauses = [derivedstores.recovery_clause(store) for store in recovered]
    clauses.extend(level.level_clauses(levelled))
    matters = [row for row in levelled.outcomes if row.collection == matterslayout.COLLECTION_NAME]
    held = next((row for row in matters if row.outcome == "held"), None)
    if not matters:
        clauses.append("points not checked: no matters generation recorded")
    for row in matters:
        if row.outcome == "demoted":
            clauses.append(f"{row.name}: points not checked because the snapshot lacks a store object")
    if held is not None:
        tenant = bindingcheck.select_matter(io, DRILL_ROOT, command_path="backup drill")
        if isinstance(tenant, Problem):
            return result(False, tenant.problem, tenant.fix)
        if tenant is None:
            clauses.append(f"{held.name}: points not checked because the record holds no binding")
        else:
            points = bindingcheck.repair(io, DRILL_ROOT, held.name, command_path="backup drill", tenant=tenant)
            if isinstance(points, Problem):
                return result(False, points.problem, points.fix)
            clauses.append(bindingcheck.binding_clause(points))
            level_report = level.with_points(levelled, points)
    if lost_index is not None:
        clauses.insert(0, f"lost-index turn returned {_turn_reply_detail(lost_index)}")
    demoted = any(outcome.name == live_generation and outcome.outcome == "demoted" for outcome in levelled.outcomes)
    fix = _full_backup_fix() if demoted else ""
    return result(not demoted, "; ".join(clauses), fix, show_seconds=True)


@dataclass(frozen=True, slots=True)
class _ServedTurnOutcome:
    stage: StageResult
    seconds: float = 0.0
    reply: drillturn.TurnReply | None = None
    citation_count: int = 0


def _wait_for_turn_row(
    io: Host, message_id: str, sleep: Callable[[float], None],
) -> drillturn.TurnRow | None | Problem:
    slept = 0.0

    def counted_sleep(seconds: float) -> None:
        nonlocal slept
        sleep(seconds)
        slept += seconds

    return turndoor.poll(
        lambda remaining: drillturn.read_turn_row(io, message_id, timeout=remaining),
        counted_sleep, lambda: slept,
    )


def _served_turn_stage(
    io: Host,
    put_back: _PutBackOutcome,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float] | None,
) -> _ServedTurnOutcome:
    name = "served-turn"
    if put_back.live_generation is None:
        return _ServedTurnOutcome(StageResult(
            name, True, "the restored record holds no live generation and there is no turn to serve", "",
        ))

    message_id, reply = drillturn.send(io)
    seconds = max(0.0, clock() - put_back.started) if clock is not None and put_back.started is not None else 0.0

    def result(detail: str | Problem, citation_count: int = 0) -> _ServedTurnOutcome:
        stage = (
            StageResult(name, False, detail.problem, detail.fix) if isinstance(detail, Problem)
            else StageResult(name, True, detail, "")
        )
        return _ServedTurnOutcome(stage, seconds, reply, citation_count)

    if reply.kind != "answered":
        fix = _full_backup_fix() if reply.kind == "unavailable" else _turn_fix()
        return result(Problem(f"served turn returned {_turn_reply_detail(reply)}", fix))
    row = _wait_for_turn_row(io, message_id, sleep)
    if isinstance(row, Problem):
        return result(Problem(row.problem, _turn_fix()))
    if row is None:
        return result(Problem(f"no turn_log row arrived within {drillturn.ROW_WAIT_SECONDS} s", _turn_fix()))

    detail = (
        f"end {reply.end}, {row.citation_count} rendered citation(s), "
        f"{reply.passage_count} passage(s); {seconds:.1f} s"
    )
    if reply.end != drillturn.COMPLETE_END or row.citation_count == 0:
        return result(Problem(detail, _turn_fix()), row.citation_count)
    return result(detail, row.citation_count)


def next_drill_retry(finished: datetime, zone: ZoneInfo) -> datetime:
    """Return the first scheduled retry strictly after an aware finish time."""

    if finished.tzinfo is None or finished.utcoffset() is None:
        raise ValueError("drill finish time must be timezone-aware")
    finished_utc = finished.astimezone(UTC)
    day = finished_utc.astimezone(zone).date()
    while True:
        local = datetime.combine(day, DRILL_RETRY_TIME)
        for fold in (0, 1):
            instant = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            candidate = instant.astimezone(zone)
            # The round trip filters out local times skipped by a clock change.
            if instant > finished_utc and candidate.replace(tzinfo=None) == local:
                return candidate
        day += timedelta(days=1)


def _unmeasured_clock() -> float:
    return 0.0


@dataclass(frozen=True, slots=True)
class _ProtectedPass:
    """The drill's protected checks and measurements, safe for the audit row."""

    state: _ProtectedState
    snapshot_label: str | None = None
    snapshot_age_hours: float | None = None
    set_label: str | None = None
    checks: Mapping[str, str] = field(default_factory=dict)
    seconds: float | None = None
    fetch_seconds: float | None = None
    fetched_bytes: int | None = None

    @property
    def passed(self) -> bool:
        return self.state in _PROTECTED_PASS_STATES

    def audit_detail(self) -> dict[str, object]:
        return {
            "state": self.state,
            "snapshot_label": self.snapshot_label,
            "snapshot_age_hours": self.snapshot_age_hours,
            "set_label": self.set_label,
            "checks": dict(self.checks),
            "seconds": {"fetch": self.fetch_seconds, "total": self.seconds},
            "fetched_bytes": self.fetched_bytes,
        }


def _protected_pass_fix() -> str:
    return (
        f"Run {report.command('backup push')}, wait for the target's next protected copy, "
        f"then run {report.command('backup drill')} (docs/runbooks/backup-restore.md §3)."
    )


def _protected_rsync(io: Host, source: str, *, dry_run: bool) -> backup.PushStats | Problem:
    """Keep the target's address and both child streams out of the stage row."""

    options = ("--dry-run",) if dry_run else ("--delete", "--checksum")
    argv = [
        "rsync", "-aH", *options, "--stats", f"--timeout={protectedcopy.REMOTE_TIMEOUT_SECONDS}",
        "-e", sshtarget.rsync_ssh_option(),
        source, f"{DRILL_PROTECTED_ROOT}/",
    ]
    try:
        result = io.run(argv)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return Problem(f"rsync could not run ({type(exc).__name__})", _tools_fix())
    if result.returncode != 0:
        return Problem(f"rsync exited with status {result.returncode}", _protected_pass_fix())
    stats = backup.parse_rsync_stats(result.stdout)
    if stats is None:
        return Problem("rsync did not report total and transferred bytes", _protected_pass_fix())
    return stats


def _protected_space(io: Host, source: str) -> Problem | None:
    stats = _protected_rsync(io, source, dry_run=True)
    if isinstance(stats, Problem):
        return stats
    reading = reserve.read_free_bytes(io, path=DRILL_ROOT)
    if isinstance(reading, Problem):
        return reading
    _, free = reading
    # exempt: a starting value, corrected by a refusal on a night the volume had room in fact.
    required = 2 * stats.total_bytes
    if free < required:
        return Problem(
            f"{free} bytes free, {required} bytes required",
            f"Free space on the drill volume, then run {report.command('backup drill')} again.",
        )
    return None


def _remove_protected(io: Host) -> Problem | None:
    try:
        result = io.run(["rm", "-rf", DRILL_PROTECTED_ROOT])
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"protected cleanup could not run ({type(exc).__name__})", _PREPARE_FIX)
    if result.returncode != 0:
        return Problem(f"protected cleanup exited with status {result.returncode}", _PREPARE_FIX)
    return None


def _protected_set(
    io: Host, snapshot_label: str,
) -> tuple[backupset.SetRef, tuple[backupset.SetRef, ...]] | Problem:
    """Bind the newest complete set to both labels in the fetched push record."""

    side = DRILL_PROTECTED_ROOT
    try:
        push = backupset.parse_push_record(io.read_text(os.path.join(side, backupset.PUSH_RECORD_NAME)))
        if isinstance(push, Problem):
            return Problem("invalid push record", _protected_pass_fix())
        if push.label != snapshot_label:
            return Problem(f"push snapshot {push.label} differs from {snapshot_label}", _protected_pass_fix())
        sets = backupset.list_sets(io, staging=side)
    except (OSError, UnicodeError):
        return Problem("cannot read the push record or fetched sets", _protected_pass_fix())

    chosen = next((ref for ref in sets if ref.complete and ref.manifest is not None), None)
    if chosen is None:
        return Problem("no complete fetched set", _protected_pass_fix())
    if backupset.validate_label(chosen.label) is not None or backupset.validate_label(push.newest_set) is not None:
        return Problem("invalid fetched set label", _protected_pass_fix())
    if push.newest_set != chosen.label:
        return Problem(f"push set {push.newest_set} differs from {chosen.label}", _protected_pass_fix())
    assert chosen.manifest is not None
    if chosen.manifest.label != chosen.label:
        return Problem(f"manifest set {chosen.manifest.label} differs from {chosen.label}", _protected_pass_fix())
    return chosen, sets


def _protected_settle(
    io: DrillHost, context: _DrillContext, sets: Sequence[backupset.SetRef], rendered_dir: PathLike,
) -> Problem | None:
    manifest = context.drilled_set.manifest
    assert manifest is not None
    account = _service_account(io)
    if isinstance(account, Problem):
        return account
    settled = backuproots.settle(
        io, backupset.inventory_roots(manifest.checkout), DRILL_PROTECTED_ROOT, sets, account, rendered_dir,
    )
    if isinstance(settled, Problem):
        # A re-own problem can quote a fetched path, under the uploads root a user's file name.
        return Problem(
            "the fetched tree could not be re-owned to its manifest",
            _protected_pass_fix(),
        )
    return None


def _protected_restore_checks(
    io: DrillHost,
    context: _DrillContext,
    checks: dict[str, str],
    rendered_dir: PathLike,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> Problem | None:
    """Verify the fetched set and restore only its database for counts and the store walk."""

    def check(stage: StageResult, *, failure_detail: str | None = None) -> Problem | None:
        checks[stage.name.replace("-", "_")] = "pass" if stage.ok else "failed"
        if stage.ok:
            return None
        return Problem(failure_detail or stage.detail, _protected_pass_fix())

    problem = check(_tarball_stage(io, context))
    if problem is not None:
        return problem

    manifest = context.drilled_set.manifest
    assert manifest is not None
    roots = backuproots.held(io, backupset.inventory_roots(manifest.checkout), context.drilled_set)
    for root in roots:
        if root.present and root.verify() is not None:
            checks["manifest"] = "failed"
            return Problem(f"{root.name} does not match the manifest", _protected_pass_fix())
    checks["manifest"] = "pass"

    preparation = _prepare_postgres(
        io, context, rendered_dir=rendered_dir, repository_source=backuproots.repository_copy(roots),
    )
    if preparation is not None:
        checks["verify"] = "failed"
        return Problem(preparation.detail, preparation.fix)
    problem = check(_verify_stage(io))
    if problem is not None:
        return problem
    problem = check(_postgres_stage(io, sleep=sleep, manifest=manifest, no_gpu=context.no_gpu))
    if problem is not None:
        return problem
    problem = check(_counts_stage(io, manifest=manifest))
    if problem is not None:
        return problem
    walk, _, _ = _cas_walk_stage(
        io, context, measured=True, clock=clock, verified_store=backuproots.carrying(roots, os.fspath(cas.ROOT)),
    )
    return check(walk, failure_detail="the fetched store copy does not match its listing or the restored documents")


def _protected_fetch_checks(
    io: DrillHost,
    context: _DrillContext,
    record: _ProtectedPass,
    checks: dict[str, str],
    source: str,
    rendered_dir: PathLike,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[_ProtectedPass, Problem | None]:
    """Fetch and bind the protected set before checking its contents."""

    checks["fetch"] = "failed"
    problem = _remove_protected(io)
    if problem is not None:
        return record, problem
    started = clock()
    stats = _protected_rsync(io, source, dry_run=False)
    record = replace(record, fetch_seconds=max(0.0, clock() - started))
    if isinstance(stats, Problem):
        return record, stats
    checks["fetch"] = "pass"
    record = replace(record, fetched_bytes=stats.transferred_bytes)

    checks["set"] = "failed"
    assert record.snapshot_label is not None
    selection = _protected_set(io, record.snapshot_label)
    if isinstance(selection, Problem):
        return record, selection
    chosen, sets = selection
    record = replace(record, set_label=chosen.label)
    assert chosen.manifest is not None
    if backupset.predates_cipher(chosen.manifest):
        return record, Problem(backupset.predates_cipher_detail(chosen.manifest), _protected_pass_fix())
    checks["set"] = "pass"

    fetched = replace(context, drilled_set=chosen)
    problem = _protected_settle(io, fetched, sets, rendered_dir)
    checks["settle"] = "failed" if problem else "pass"
    if problem is None:
        problem = _protected_restore_checks(io, fetched, checks, rendered_dir, clock, sleep)
    return record, problem


def _protected_stage(
    io: DrillHost,
    context: _DrillContext,
    *,
    rendered_dir: PathLike,
    now: datetime,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[StageResult, _ProtectedPass]:
    """Select and check the protected snapshot after the local teardown."""

    if context.config.backup.target.protected_path is None:
        return StageResult("protected", True, protectedcopy.protected_unset_sentence(), ""), _ProtectedPass("unset")

    started = clock()
    snapshot = protectedcopy.read_protected_snapshot(io, context.config, now=now)
    checks = {"select": "pass" if snapshot.state == "found" else "failed"}
    record = _ProtectedPass(
        "failed" if snapshot.state == "found" else snapshot.state,
        snapshot_label=snapshot.newest_label,
        snapshot_age_hours=snapshot.newest_age_hours,
    )
    problem: Problem | None = None
    if snapshot.state == "found":
        assert snapshot.newest_label is not None
        source = protectedcopy.protected_fetch_source(context.config, snapshot)
        problem = _protected_space(io, source)
        checks["space"] = "failed" if problem else "pass"
        if problem is None:
            try:
                record, problem = _protected_fetch_checks(
                    io, context, record, checks, source, rendered_dir, clock, sleep,
                )
            finally:
                cleanup = _teardown_existing(io, "teardown")
                checks["teardown"] = "pass" if cleanup.ok else "failed"
                if problem is None and not cleanup.ok:
                    problem = Problem(cleanup.detail, cleanup.fix)
            if problem is None:
                record = replace(record, state="ok")

    seconds = max(0.0, clock() - started)
    record = replace(record, checks=checks, seconds=seconds)
    parts = [record.state, *(f"{name} {word}" for name, word in checks.items())]
    if snapshot.copies is not None:
        parts.append(f"protected copies: {snapshot.copies}")
    if record.snapshot_label is not None:
        parts.append(f"snapshot {record.snapshot_label}")
    if record.snapshot_age_hours is not None:
        parts.append(f"{record.snapshot_age_hours:.1f} h old")
    if record.set_label is not None:
        parts.append(f"set {record.set_label}")
    if record.fetched_bytes is not None:
        parts.append(f"{record.fetched_bytes} bytes fetched")
    if record.fetch_seconds is not None:
        parts.append(f"fetch {record.fetch_seconds:.1f} s")
    parts.append(f"{seconds:.1f} s")
    if problem is not None:
        parts.append(problem.problem)
        fix = problem.fix
    elif snapshot.state != "found":
        fix = protectedcopy.protected_fix("backup drill")
    else:
        fix = ""
    return StageResult("protected", record.passed, ", ".join(parts), fix), record


def _audit_stage(
    io: Host,
    rendered_dir: PathLike,
    *,
    context: _DrillContext,
    started: datetime,
    finished: datetime,
    checks: Mapping[str, str],
    objects: int | None,
    seconds: Mapping[str, float],
    result: str,
    teardown_ok: bool,
    protected: _ProtectedPass,
    put_back: _PutBackOutcome | None,
    served_turn: _ServedTurnOutcome | None,
) -> StageResult:
    assert context.drilled_set.manifest is not None
    detail: dict[str, object] = {
        "set_label": context.drilled_set.label,
        "pgbackrest_label": context.drilled_set.manifest.pgbackrest_label,
        "duration_s": max(0.0, (finished - started).total_seconds()),
        "checks": dict(checks),
        "seconds": dict(seconds),
        "result": result,
        "protected": protected.audit_detail(),
    }
    summary = f"backup drill {result}"
    if teardown_ok and put_back is not None and put_back.engine_refused:
        retry = next_drill_retry(finished, ZoneInfo(context.config.office.timezone))
        detail[REFUSED_LOCK_KEY] = ENGINE_LOCK_CODE
        detail["retry_at"] = retry.isoformat()
        summary = f"backup drill refused on the engine lock and runs again at {retry:%Y-%m-%d %H:%M %Z}"
    if objects is not None:
        detail["objects"] = objects
    if put_back is not None:
        if put_back.recovered is not None:
            detail["indexes"] = derivedstores.recovery_audit(put_back.recovered)
        if put_back.level_report is not None:
            detail["level"] = level.level_audit(put_back.level_report)
        if put_back.lost_index is not None:
            lost = put_back.lost_index
            reply = served_turn.reply if served_turn is not None else None
            detail["turn"] = {
                "lost_index": lost.code if lost.code is not None else lost.kind,
                "end": reply.end if reply is not None else None,
                "citation_count": served_turn.citation_count if served_turn is not None else 0,
                "passage_count": reply.passage_count if reply is not None else 0,
            }
    row = audit.AuditRow(
        str(uuid.uuid4()),
        AUDIT_KIND,
        None,
        None,
        None,
        (),
        detail,
    )
    problem = audit.write_rows(io, rendered_dir, (row,))
    if problem is not None:
        return StageResult(
            "audit",
            False,
            f"backup drill audit write failed: {problem}",
            stack.logs_fix(rendered_dir, "postgres"),
        )
    return StageResult("audit", True, summary, "")


def run_backup_drill(
    args: object,
    *,
    host: DrillHost | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    root: PathLike | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_factory: Callable[[], owui.Client] | None = None,
) -> int:
    """Restore, verify the record and stores, and tear down the drill."""

    outcome = run_backup_drill_outcome(
        args, host=host, rendered_dir=rendered_dir, site_path=site_path, root=root,
        now=now, sleep=sleep, clock=clock, client_factory=client_factory,
    )
    return int(not outcome.ok)


def run_backup_drill_outcome(
    args: object,
    *,
    host: DrillHost | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    root: PathLike | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_factory: Callable[[], owui.Client] | None = None,
) -> DrillOutcome:
    """Run the drill and return the local and protected readings separately."""

    del args
    io = host or RealHost()
    if io.geteuid() != 0:
        return _refuse("root is required.", _root_fix())
    effective_now = aware_now(now)
    if effective_now is None:
        return _refuse(
            "backup drill's clock value must be timezone-aware.",
            "Use an aware UTC time, then retry.",
        )
    claim = backuplock.claim(
        io, command=report.command_name("backup drill"), now=effective_now, lock=backuplock.DRILL_LOCK,
    )
    if claim.refusal is not None:
        return _refuse(claim.refusal.detail, claim.refusal.fix)
    try:
        checkout = Path(__file__).parents[2] if root is None else Path(root)
        return _run_drill(
            io, rendered_dir=rendered_dir, site_path=site_path, checkout=checkout, started=effective_now,
            measured=now is None, sleep=sleep, clock=clock, client_factory=client_factory,
        )
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.DRILL_LOCK)


def _run_drill(
    io: DrillHost,
    *,
    rendered_dir: PathLike,
    site_path: PathLike,
    checkout: Path,
    started: datetime,
    measured: bool,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    client_factory: Callable[[], owui.Client] | None,
) -> DrillOutcome:
    context = _context(
        io,
        rendered_dir=rendered_dir,
        site_path=site_path,
        checkout=checkout,
    )
    if context is None:
        return DrillOutcome(False, "not-run")

    report.start_stage("teardown-before")
    before = _teardown_existing(io, "teardown-before")
    print_stage(before)

    assert context.drilled_set.manifest is not None
    checks: dict[str, str] = {
        "tarball": "skipped",
        "verify": "skipped",
        "postgres": "skipped",
        "counts": "skipped",
        "frontend": "skipped",
        "cas_walk": "skipped",
        "retrieval_read": "skipped",
        "put_back": "skipped",
        "served_turn": "skipped",
    }
    failed = not before.ok
    seconds = {"cas_walk": 0.0, "retrieval_read": 0.0, "put_back": 0.0, "served_turn": 0.0}
    objects: int | None = None
    put_back: _PutBackOutcome | None = None
    served_turn: _ServedTurnOutcome | None = None
    teardown: StageResult | None = None
    try:
        if not failed:
            report.start_stage("prepare")
            prepare = _prepare_stage(io, context, rendered_dir=rendered_dir)
            print_stage(prepare)
            failed = not prepare.ok

        if not failed:
            report.start_stage("tarball")
            tarball = _tarball_stage(io, context)
            checks["tarball"] = "pass" if tarball.ok else "failed"
            print_stage(tarball)
            failed = not tarball.ok

        if not failed:
            report.start_stage("verify")
            verify = _verify_stage(io)
            checks["verify"] = "pass" if verify.ok else "failed"
            print_stage(verify)
            failed = not verify.ok

        if not failed:
            report.start_stage("postgres")
            postgres = _postgres_stage(
                io,
                sleep=sleep,
                manifest=context.drilled_set.manifest,
                no_gpu=context.no_gpu,
            )
            checks["postgres"] = "pass" if postgres.ok else "failed"
            print_stage(postgres)
            failed = not postgres.ok

        if not failed:
            report.start_stage("counts")
            counts = _counts_stage(io, manifest=context.drilled_set.manifest)
            checks["counts"] = "pass" if counts.ok else "failed"
            print_stage(counts)
            failed = not counts.ok

        if not failed:
            report.start_stage("frontend")
            frontend = _frontend_stage(
                io,
                sleep=sleep,
                client_factory=client_factory,
            )
            checks["frontend"] = "pass" if frontend.ok else "failed"
            print_stage(frontend)
            failed = not frontend.ok

        if not failed:
            report.start_stage("cas-walk")
            walk, objects, seconds["cas_walk"] = _cas_walk_stage(io, context, measured, clock)
            checks["cas_walk"] = "pass" if walk.ok else "failed"
            print_stage(walk)
            failed = not walk.ok

        if not failed:
            report.start_stage("retrieval-read")
            read, seconds["retrieval_read"] = _retrieval_read_stage(io, context, measured, clock)
            checks["retrieval_read"] = "pass" if read.ok else "failed"
            print_stage(read)
            failed = not read.ok

        if not failed:
            report.start_stage("put-back")
            if context.no_gpu:
                print_stage(StageResult(
                    "put-back", True,
                    "skipped: a no-GPU host renders no gideon-api, so the put-back and served turn do not run",
                    "",
                ))
            else:
                stage_clock = clock if measured else None
                with ExitStack() as engine_lock:
                    put_back = _put_back_stage(
                        io, context, engine_lock=engine_lock, now=started,
                        sleep=sleep, clock=stage_clock,
                    )
                    if put_back.engine_refused:
                        checks["put_back"] = "refused"
                    else:
                        checks["put_back"] = "pass" if put_back.stage.ok else "failed"
                    seconds["put_back"] = put_back.seconds
                    print_stage(put_back.stage)
                    failed = not put_back.stage.ok

                    if not failed:
                        report.start_stage("served-turn")
                        served_turn = _served_turn_stage(io, put_back, sleep=sleep, clock=stage_clock)
                        checks["served_turn"] = "pass" if served_turn.stage.ok else "failed"
                        seconds["served_turn"] = served_turn.seconds
                        print_stage(served_turn.stage)
                        failed = not served_turn.stage.ok
    finally:
        if before.ok:
            report.start_stage("teardown")
            teardown = _teardown_after(io)
            print_stage(teardown)

    finished = datetime.now(UTC) if measured else started
    teardown_ok = teardown is not None and teardown.ok
    result = "pass" if not failed and teardown_ok else "failed"
    if before.ok and teardown_ok:
        report.start_stage("protected")
        stage, protected = _protected_stage(
            io, context, rendered_dir=rendered_dir, now=finished,
            clock=clock if measured else _unmeasured_clock, sleep=sleep,
        )
        print_stage(stage)
    else:
        protected = _ProtectedPass("not-run")

    report.start_stage("audit")
    audit_result = _audit_stage(
        io,
        rendered_dir,
        context=context,
        started=started,
        finished=finished,
        protected=protected,
        checks=checks,
        objects=objects,
        seconds=seconds,
        result=result,
        teardown_ok=teardown_ok,
        put_back=put_back,
        served_turn=served_turn,
    )
    print_stage(audit_result)
    return DrillOutcome(result == "pass" and audit_result.ok, protected.state)


def _teardown_after(io: Host) -> StageResult:
    down = run_stage(
        io,
        "teardown",
        stack.compose_argv(DRILL_ROOT, "down", "-v", "--remove-orphans"),
        "tore down the drill project",
        _PREPARE_FIX,
    )
    cleanup_failure = _cleanup(io, stage="teardown", fix=_PREPARE_FIX)
    if not down.ok:
        return down
    if cleanup_failure is not None:
        return cleanup_failure
    return StageResult("teardown", True, "removed the drill project", "")
