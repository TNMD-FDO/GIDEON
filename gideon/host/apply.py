"""Render, pull, start, verify, and prune the host's Compose project."""

import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from gideon.host import (
    announcesync,
    backuplock,
    backupset,
    cotenants,
    derivedstores,
    egress,
    grafana,
    imagestore,
    logs,
    models,
    owui,
    pgbackrest,
    report,
    secrets,
    stack,
    stores,
    tls,
    weights,
)
from gideon.host.corpus import coverage
from gideon.host.egress import EgressAllowlist
from gideon.host.images import (
    RegistryTarget,
    manifest_inspect_argv,
    parse_registry,
    proxy_environment,
)
from gideon.host.index import matters, record
from gideon.host.render import RenderedSet, RenderInputs
from gideon.host.render.command import (
    AppliedManifest,
    RecreateJudgment,
    compose_digests,
    manifest_document,
    read_applied_manifest,
    recreate_judgment,
    render_to_disk,
)
from gideon.host.render.compose import (
    PROJECT_NAME,
    STORE_SERVICES,
    TURN_PATH_SERVICES,
    network_members,
    network_name,
    service_images,
    service_names,
)
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.owui import BREAK_GLASS
from gideon.host.render.services import slow_start_services
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.report import (
    StageResult,
    command_detail,
    print_stage,
    refusal,
    start_stage,
)
from gideon.host.site import SiteConfig
from gideon.host.sysio import Host, LockingHost, PathLike, ReadBytesHost, RealHost

# The rows a whole apply prints, in order; `clear` follows a raised announcement alone.
STAGES: Final = (
    "preconditions", "secrets", "render", "announce", "network", "registry", "pull", "models",
    "recreate", "stores", "start", "apply-manifest", "verify", "timers", "record", "prune",
)

_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_PULL_FIX: Final = (
    "Check the registry and the images.lock digests "
    "(docker compose -f /etc/gideon/rendered/compose.yaml pull), then re-run apply."
)
RENDER_FIX: Final = "Correct the render inputs, then re-run apply."
_MANIFEST_FIX: Final = (
    "Correct /etc/gideon/rendered/open-webui/manifest.yaml, then re-run apply."
)
_PS_FORMAT: Final = "json"
# Exempt operational constants: Compose may need time to start every service.
_VERIFY_ATTEMPTS: Final = 30
_VERIFY_SLEEP_SECONDS: Final = 2.0
_READY_ATTEMPTS: Final = 60
# exempt: a bound, not a threshold; the proof's seconds correct it.
STORE_TIER_WAIT_SECONDS: Final = 300
# exempt: operational starting value. A stalled daemon cannot hold the engine
# lock before the announce row; its expiry reads every turn-path service as down.
ANNOUNCE_PS_TIMEOUT_SECONDS: Final = 30.0


def _root_fix() -> str:
    return report.root_fix("apply")


def _docker_fix() -> str:
    return f"Run {report.command('host provision --only docker-engine')}, then re-run apply."


def _registry_fix() -> str:
    return f"Run {report.command('registry mirror')} on the box, then re-run apply."


@dataclass(slots=True)
class _ApplyContext:
    rendered: RenderedSet
    inputs: RenderInputs
    target: RegistryTarget
    references: tuple[str, ...]
    judgment: RecreateJudgment
    applied: AppliedManifest | None
    repository_empty: bool = False
    held_problem: report.Problem | None = None


class ApplyHost(LockingHost, ReadBytesHost, Protocol):
    """Host operations for apply's locks and corpus artifacts."""


def preconditions(io: Host) -> StageResult:
    try:
        result = io.run(["docker", "compose", "version"])
    except OSError as exc:
        return StageResult(
            "preconditions",
            False,
            f"Docker Compose is unavailable: {exc}",
            _docker_fix(),
        )
    if result.returncode == 127:
        return StageResult(
            "preconditions", False, "Docker Compose is unavailable", _docker_fix()
        )
    if result.returncode != 0:
        return StageResult(
            "preconditions",
            False,
            f"Docker Compose version check failed: {command_detail(result)}",
            _docker_fix(),
        )
    return StageResult("preconditions", True, "Docker Compose is available", "")


def _secrets_stage(io: Host) -> tuple[StageResult, secrets.EnsureResult | None]:
    try:
        result = secrets.ensure_generated(io)
    except OSError as exc:
        return (
            StageResult(
                "secrets",
                False,
                f"generated secrets could not be ensured: {exc}",
                "Correct ownership and mode for /etc/gideon/secrets, then re-run apply.",
            ),
            None,
        )
    if not result.ok:
        return (
            StageResult(
                "secrets",
                False,
                result.problem or "generated secrets could not be ensured",
                result.fix,
            ),
            result,
        )
    detail = (
        f"created generated secrets: {', '.join(result.created)}"
        if result.created
        else "no generated secret was missing"
    )
    return StageResult("secrets", True, detail, ""), result


# The sign-in name each printed-once password belongs to; the registry carries
# the consumer text, the render modules the usernames.
_PRINTED_LOGINS: Final[Mapping[str, str]] = {
    "gideon_admin_password": BREAK_GLASS.username,
    "grafana_admin_password": GRAFANA_ADMIN_USER,
}
PRINT_ONCE_SUFFIX: Final = " — into the office password manager now."
# An earlier tag's suffix carried a parenthesised trailer before its period;
# the line still matches it, so a transcript from that tag is redacted too.
PRINT_ONCE_LINE: Final = re.compile(
    r"^[^()\n]+ \([^)]*\): (?P<value>.+?)"
    + re.escape(PRINT_ONCE_SUFFIX[:-1])
    + r"(?:\s+\([^()\n]*\))?\."
    + r"$"
)


def _print_generated_secrets(result: secrets.EnsureResult) -> None:
    consumers = {secret.name: secret.consumer for secret in secrets.SECRET_REGISTRY}
    for name, value in result.printed.items():
        who = consumers.get(name, name)
        login = _PRINTED_LOGINS.get(name)
        if login is not None:
            who = f"{who} {login}"
        print(f"{name} ({who}): {value}{PRINT_ONCE_SUFFIX}")


def _render_stage(
    io: Host,
    *,
    rendered_dir: PathLike,
    site_path: PathLike,
    lock_path: PathLike,
    images_path: PathLike,
    models_path: PathLike,
    root: Path,
) -> tuple[StageResult, _ApplyContext | None]:
    def check(inputs: RenderInputs) -> report.Problem | None:
        if not inputs.site.https_address:
            return None
        # Caddy keeps the old leaf until it is recreated, and an apply whose
        # Caddyfile is unchanged does not recreate it, so verify would refuse.
        apply_command = report.command("apply")
        return tls.certificate_address_problem(
            io,
            inputs.site.https_address,
            after_reissue=(
                f"run {report.command('tls reload')} if https_address is already applied, "
                f"then re-run {apply_command}"
            ),
            after_withdrawal=f"then re-run {apply_command}",
            retry=f"then re-run {apply_command}",
        )

    try:
        outcome = render_to_disk(
            io,
            rendered_dir=rendered_dir,
            site_path=site_path,
            lock_path=lock_path,
            images_path=images_path,
            models_path=models_path,
            root=root,
            diff=False,
            command="apply",
            check=check,
        )
    except Exception as exc:  # noqa: BLE001  # command boundary must not traceback
        return (
            StageResult(
                "render",
                False,
                f"render failed: {type(exc).__name__}: {exc}",
                RENDER_FIX,
            ),
            None,
        )
    if outcome.problem is not None:
        return StageResult("render", False, outcome.problem.problem, outcome.problem.fix), None
    if outcome.exit_code != 0 or outcome.rendered is None or outcome.inputs is None:
        return (
            StageResult("render", False, "render inputs were refused", RENDER_FIX),
            None,
        )

    rendered_dir_path = Path(rendered_dir)
    try:
        applied = read_applied_manifest(io, rendered_dir_path / "applied.yaml")
    except (OSError, TypeError, ValueError, UnicodeError) as exc:
        return (
            StageResult(
                "render",
                False,
                f"applied manifest is unreadable: {exc}",
                "Repair the applied manifest, then re-run apply.",
            ),
            None,
        )

    target = parse_registry(outcome.inputs.site.registry)
    if target is None:
        return (
            StageResult(
                "render",
                False,
                f"registry is not usable: {outcome.inputs.site.registry}",
                "Correct registry in /etc/gideon/site.yaml, then re-run apply.",
            ),
            None,
        )
    current_services = service_names(outcome.inputs)
    digests = compose_digests(outcome.inputs)
    judgment = recreate_judgment(outcome.rendered, applied, current_services, digests)
    # The registry and pull stages judge the images the rendered stack names,
    # not every lock pin: a service the mode pins out is never pulled.
    references = service_images(outcome.inputs)
    return (
        StageResult(
            "render",
            True,
            f"rendered {len(outcome.rendered.files)} file(s)",
            "",
        ),
        _ApplyContext(
            rendered=outcome.rendered,
            inputs=outcome.inputs,
            target=target,
            references=references,
            judgment=judgment,
            applied=applied,
        ),
    )


def _network_stage(io: Host, context: _ApplyContext) -> StageResult:
    """Refuse a moved network that a container outside production still joins.

    Docker cannot remove a network while any container holds an endpoint on it,
    so the recreate would fail midway; the read runs before anything is pulled,
    stopped, or recreated. Production's own members are stopped by the recreate.
    """

    if not context.judgment.networks:
        return StageResult("network", True, "no network definition moved", "")

    details: list[str] = []
    for key in context.judgment.networks:
        docker_name = network_name(key)
        try:
            result = io.run(cotenants.network_ps_argv(docker_name))
        except OSError as exc:
            return StageResult(
                "network",
                False,
                f"cannot read what is attached to {docker_name}: {exc}",
                _docker_fix(),
            )
        if result.returncode != 0:
            return StageResult(
                "network",
                False,
                f"cannot read what is attached to {docker_name}: {command_detail(result)}",
                _docker_fix(),
            )
        attached = cotenants.parse_rows(result.stdout)
        foreign = cotenants.foreign(attached)
        if foreign:
            return StageResult(
                "network",
                False,
                f"{docker_name}'s definition moved and containers outside GIDEON's "
                f"projects are attached: {cotenants.describe(foreign)}",
                "Announce the change to the attached containers' operator, wait "
                f"until they have left {docker_name}, then re-run "
                f"{report.command('apply')}.",
            )

        siblings: dict[str | None, list[str]] = {}
        for row in attached:
            if cotenants.is_marked(row) and row.project != PROJECT_NAME:
                siblings.setdefault(row.project, []).append(row.name)
        if siblings:
            return StageResult(
                "network",
                False,
                f"{docker_name}'s definition moved and another GIDEON project's "
                f"containers are attached: {cotenants.describe(siblings)}",
                "Take the named project down (the CI sibling with sudo python3 -m "
                f"tools.cistack down), then re-run {report.command('apply')}.",
            )

        members = network_members(context.inputs, key)
        if len(members) == 1:
            member_detail = f"{members[0]} stops for its recreate"
        elif members:
            member_detail = f"{', '.join(members)} stop for their recreate"
        else:
            member_detail = "no rendered service stops for its recreate"
        details.append(f"network {docker_name} moved; {member_detail}")

    return StageResult("network", True, "; ".join(details), "")


def _registry_stage(io: Host, context: _ApplyContext) -> StageResult:
    environment: Mapping[str, str] | None = None
    if context.inputs.site.egress_proxy:
        proxy = proxy_environment(context.inputs.site, io)
        if not proxy.ok:
            return StageResult(
                "registry",
                False,
                proxy.problem or "proxy is unusable",
                proxy.fix,
            )
        environment = proxy.variables

    missing: list[str] = []
    failures: list[str] = []
    for image_reference in context.references:
        argv = manifest_inspect_argv(context.target, image_reference)
        try:
            result = io.run(argv, env=environment)
        except OSError as exc:
            failures.append(f"{image_reference} ({exc})")
        else:
            if result.returncode != 0:
                missing.append(image_reference)
    if missing or failures:
        names = missing + failures
        return StageResult(
            "registry",
            False,
            "missing image digest(s): " + ", ".join(names),
            _registry_fix(),
        )
    return StageResult("registry", True, "all locked image digests are present", "")


def _repo_digests(stdout: str) -> tuple[str, ...] | None:
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _pull_stage(
    io: Host, rendered_dir: PathLike, context: _ApplyContext
) -> StageResult:
    try:
        pulled = io.run(stack.compose_argv(rendered_dir, "pull"))
    except OSError as exc:
        return StageResult("pull", False, f"Compose pull failed: {exc}", _PULL_FIX)
    if pulled.returncode != 0:
        return StageResult(
            "pull", False, f"Compose pull failed: {command_detail(pulled)}", _PULL_FIX
        )

    mismatches: list[str] = []
    for image_reference in context.references:
        try:
            inspected = io.run(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    "{{json .RepoDigests}}",
                    image_reference,
                ]
            )
        except OSError as exc:
            mismatches.append(f"{image_reference} ({exc})")
            continue
        digests = _repo_digests(inspected.stdout) if inspected.returncode == 0 else None
        if digests is None or image_reference not in digests:
            mismatches.append(image_reference)
    if mismatches:
        return StageResult(
            "pull",
            False,
            "image digest verification failed for: " + ", ".join(mismatches),
            _PULL_FIX,
        )
    return StageResult("pull", True, "all locked images are pulled by digest", "")


# The weights pull apply runs between the image pull and the recreate; injectable
# so the apply tests prove the ordering and the tests of weights prove the pull.
class PullModels(Protocol):
    """The injected weights pull used by apply's models stage."""

    def __call__(
        self,
        io: Host,
        site: SiteConfig,
        profile: models.HardwareProfile,
        allowlist: EgressAllowlist,
        /,
        *,
        candidates: tuple[models.CandidatePin, ...],
        unserved: tuple[models.UnservedPin, ...],
        candidate: models.CandidatePin | None = None,
    ) -> weights.PullOutcome: ...


def _models_stage(
    io: Host,
    context: _ApplyContext,
    models_path: PathLike,
    egress_path: PathLike,
    pull_models: PullModels,
) -> StageResult:
    """Converge the weights tree to the profile before any service restarts."""

    models_result = models.load_models_lock(models_path, host=io)
    if not models_result.ok or models_result.lock is None:
        return StageResult(
            "models",
            False,
            models.render_errors(models_result.errors),
            f"{models.MODELS_LOCK_FIX} Then re-run apply.",
        )

    allowlist_result = egress.load_egress_allowlist(egress_path, host=io)
    if not allowlist_result.ok or allowlist_result.allowlist is None:
        return StageResult(
            "models",
            False,
            egress.render_errors(allowlist_result.errors),
            f"{egress.ALLOWLIST_FIX} Then re-run apply.",
        )

    try:
        outcome = pull_models(
            io,
            context.inputs.site,
            context.inputs.profile,
            allowlist_result.allowlist,
            candidates=models_result.lock.candidates,
            unserved=models_result.lock.unserved,
        )
    except Exception as exc:  # noqa: BLE001  # command boundary must not traceback
        return StageResult(
            "models",
            False,
            f"weights pull failed: {type(exc).__name__}: {exc}",
            "Inspect /data/models and the lines above, then re-run apply.",
        )
    if not outcome.ok:
        return StageResult("models", False, outcome.problem, outcome.fix)

    present = sum(model.kind == "present" for model in outcome.models)
    fetched = sum(model.kind == "fetched" for model in outcome.models)
    detail = (
        f"{fetched} model(s) fetched, {present} present"
        if fetched
        else f"{present} model(s) present"
    )
    if outcome.uncovered:
        detail += "; uncovered: " + ", ".join(outcome.uncovered)
    return StageResult("models", True, detail, "")


_logs_fix = stack.logs_fix


def force_recreate_services(
    io: Host,
    rendered_dir: PathLike,
    services: tuple[str, ...],
    stage: str,
) -> StageResult | None:
    for service in services:
        try:
            result = stack.force_recreate(io, rendered_dir, service)
        except OSError as exc:
            return StageResult(
                stage,
                False,
                f"recreate failed for {service}: {exc}",
                _logs_fix(rendered_dir, service),
            )
        if result.returncode != 0:
            return StageResult(
                stage,
                False,
                f"recreate failed for {service}: {command_detail(result)}",
                _logs_fix(rendered_dir, service),
            )
    return None


def _moved_network_members(context: _ApplyContext) -> tuple[str, ...]:
    """Every rendered member of a moved network, in render order."""

    members = {
        member
        for key in context.judgment.networks
        for member in network_members(context.inputs, key)
    }
    return tuple(service for service in service_names(context.inputs) if service in members)


def _recreated(context: _ApplyContext) -> tuple[str, ...]:
    """The judged services and every moved network's members, in render order.

    A stopped member Compose does not recreate keeps its endpoint on the removed
    network and fails at ``up -d``, so each member is force-recreated whether or
    not the judgment names it.
    """

    selected = {*context.judgment.services, *_moved_network_members(context)}
    return tuple(service for service in service_names(context.inputs) if service in selected)


def _disrupted_services(io: Host, rendered_dir: PathLike, context: _ApplyContext) -> tuple[str, ...]:
    """The rendered turn-path services this apply recreates or finds down."""

    try:
        running = set(stack.running_services(io, rendered_dir, timeout=ANNOUNCE_PS_TIMEOUT_SECONDS) or ())
    except UnicodeError:
        running = set()
    recreated = set(_recreated(context))
    return tuple(
        service for service in service_names(context.inputs)
        if service in TURN_PATH_SERVICES and (service in recreated or service not in running)
    )


def _recreate_detail(
    services: tuple[str, ...], judgment: RecreateJudgment, none_text: str
) -> str:
    """The stage's row: its services, then the reasons grouped in a fixed order.

    One reason stands bare; several are joined by ``; ``, each naming the
    stage's services it covers, a service under two reasons appearing in both.
    A service no reason covers is a moved network's member.
    """

    if not services:
        return none_text
    clauses = [
        (label, [service for service in services if service in covered])
        for label, covered in judgment.reasons()
    ]
    covered_any = {service for _, members in clauses for service in members}
    clauses.append(
        (
            "moved network member",
            [service for service in services if service not in covered_any],
        )
    )
    clauses = [(label, members) for label, members in clauses if members]
    if len(clauses) == 1:
        reason = clauses[0][0]
    else:
        reason = "; ".join(f"{label} ({', '.join(members)})" for label, members in clauses)
    return f"recreated {', '.join(services)}: {reason}"


def _recreate_stage(
    io: Host, rendered_dir: PathLike, context: _ApplyContext
) -> StageResult:
    stopped = _moved_network_members(context)
    if stopped:
        try:
            stop_result = io.run(stack.compose_argv(rendered_dir, "stop", *stopped))
        except OSError as exc:
            return StageResult(
                "recreate",
                False,
                f"Compose stop failed for {', '.join(stopped)}: {exc}",
                stack.logs_fix(rendered_dir, stopped[0]),
            )
        if stop_result.returncode != 0:
            return StageResult(
                "recreate",
                False,
                f"Compose stop failed for {', '.join(stopped)}: {command_detail(stop_result)}",
                stack.logs_fix(rendered_dir, stopped[0]),
            )

    store_recreate = tuple(
        service for service in _recreated(context) if service in STORE_SERVICES
    )
    failure = force_recreate_services(io, rendered_dir, store_recreate, "recreate")
    if failure is not None:
        return failure

    try:
        started = io.run(
            stack.compose_argv(rendered_dir, "up", "-d", *STORE_SERVICES)
        )
    except OSError as exc:
        return StageResult(
            "recreate",
            False,
            f"Compose store-tier start failed: {exc}",
            _logs_fix(rendered_dir, STORE_SERVICES[0]),
        )
    if started.returncode != 0:
        return StageResult(
            "recreate",
            False,
            f"Compose store-tier start failed: {command_detail(started)}",
            _logs_fix(rendered_dir, STORE_SERVICES[0]),
        )
    detail = _recreate_detail(
        store_recreate,
        context.judgment,
        "no store-tier rendered file or compose block changed",
    )
    if stopped:
        detail = f"stopped network members before recreate: {', '.join(stopped)}; {detail}"
    return StageResult("recreate", True, detail, "")


def _start_stage(
    io: Host, rendered_dir: PathLike, context: _ApplyContext
) -> StageResult:
    other_recreate = tuple(
        service for service in _recreated(context) if service not in STORE_SERVICES
    )
    failure = force_recreate_services(io, rendered_dir, other_recreate, "start")
    if failure is not None:
        return failure

    try:
        started = io.run(
            stack.compose_argv(rendered_dir, "up", "-d", "--remove-orphans")
        )
    except OSError as exc:
        service = other_recreate[0] if other_recreate else service_names(context.inputs)[0]
        return StageResult(
            "start",
            False,
            f"Compose start failed: {exc}",
            _logs_fix(rendered_dir, service),
        )
    if started.returncode != 0:
        service = other_recreate[0] if other_recreate else service_names(context.inputs)[0]
        return StageResult(
            "start",
            False,
            f"Compose start failed: {command_detail(started)}",
            _logs_fix(rendered_dir, service),
        )
    detail = _recreate_detail(
        other_recreate,
        context.judgment,
        "no other rendered file or compose block changed",
    )
    return StageResult("start", True, detail, "")


def _service_state(
    rows: tuple[Mapping[str, object], ...],
    expected: tuple[str, ...],
    *,
    exact: bool,
    require_healthy: bool,
) -> tuple[bool, str, str]:
    actual: set[str] = set()
    for row in rows:
        service = row.get("Service")
        if isinstance(service, str):
            actual.add(service)
    expected_set = set(expected)
    compared = actual if exact else actual.intersection(expected_set)
    if compared != expected_set:
        missing = sorted(expected_set - actual)
        extra = sorted(actual - expected_set) if exact else []
        details: list[str] = []
        if missing:
            details.append("missing service(s): " + ", ".join(missing))
        if extra:
            details.append("unexpected service(s): " + ", ".join(extra))
        service = missing[0] if missing else (extra[0] if extra else expected[0])
        return False, "; ".join(details), service
    for row in rows:
        service = row.get("Service")
        if not isinstance(service, str) or service not in expected_set:
            continue
        state = row.get("State", "")
        health = row.get("Health", "")
        if state != "running":
            return False, f"service {service} is not running (state: {state})", service
        if (require_healthy and health != "healthy") or (
            not require_healthy and health not in ("", "healthy")
        ):
            return False, f"service {service} is not healthy (health: {health})", service
    return True, "", expected[0]


def service_fix(rendered_dir: PathLike, service: str, expected: Collection[str]) -> str:
    """The next step for the service a wait names.

    A declared service's logs are read by its name. A service the render does
    not declare has no log source of that name, so the fix lists the project's
    containers, the same listing the wait read.
    """

    if service in expected:
        return stack.logs_fix(rendered_dir, service)
    listing = shlex.join(stack.compose_argv(rendered_dir, "ps", "--all"))
    return f"Run sudo {listing} to find the {service} container this render does not declare."


def wait_for_services(
    io: Host,
    rendered_dir: PathLike,
    expected: tuple[str, ...],
    sleep: Callable[[float], None],
    *,
    exact: bool,
    require_healthy: bool,
    attempts: int = _VERIFY_ATTEMPTS,
    wait_seconds: float | None = None,
    fail_on_command_error: bool = False,
) -> tuple[bool, str, str]:
    """Poll ``compose ps`` until *expected* services are running (and healthy).

    ``exact`` demands the running set equal *expected* (verify's contract);
    otherwise other services are ignored (the store tier is judged alone).
    ``require_healthy`` refuses a service without a healthcheck verdict.
    ``wait_seconds`` sets the number of attempts from the polling interval.
    ``fail_on_command_error`` ends the wait on a failed Compose invocation.
    """

    if not expected:
        return False, "no services are expected", ""
    if wait_seconds is not None:
        attempts = max(1, math.ceil(wait_seconds / _VERIFY_SLEEP_SECONDS))
    last_detail = "service state could not be read"
    last_service = expected[0]
    for attempt in range(attempts):
        try:
            result = io.run(
                stack.compose_argv(
                    rendered_dir, "ps", "--all", "--format", _PS_FORMAT
                )
            )
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            if not fail_on_command_error and not isinstance(exc, OSError):
                raise
            ready = False
            detail = f"Compose service check failed: {exc}"
            service = expected[0]
            if fail_on_command_error:
                return False, detail, service
        else:
            if result.returncode != 0:
                ready = False
                detail = f"Compose service check failed: {command_detail(result)}"
                service = expected[0]
                if fail_on_command_error:
                    return False, f"{detail} (exit {result.returncode})", service
            else:
                rows = stack.parse_ps(result.stdout)
                if rows is None:
                    ready = False
                    detail = "Compose service check returned invalid JSON"
                    service = expected[0]
                else:
                    ready, detail, service = _service_state(
                        rows,
                        expected,
                        exact=exact,
                        require_healthy=require_healthy,
                    )
        if ready:
            return True, "", service
        last_detail, last_service = detail, service
        if attempt + 1 < attempts:
            sleep(_VERIFY_SLEEP_SECONDS)
    return False, last_detail, last_service


def wait_for_store_tier(
    io: Host, rendered_dir: PathLike, sleep: Callable[[float], None]
) -> tuple[bool, str, str]:
    """Wait for every store service to report healthy."""

    return wait_for_services(
        io,
        rendered_dir,
        STORE_SERVICES,
        sleep,
        exact=False,
        require_healthy=True,
        wait_seconds=STORE_TIER_WAIT_SECONDS,
    )


def take_matters_lock(
    io: LockingHost, *, command_path: str, now: datetime, sleep: Callable[[float], None],
) -> backuplock.Outcome:
    """Wait for an in-flight check and name the command to repeat if the wait expires."""

    lock = backuplock.MATTERS_LOCK
    retry = report.command(command_path)
    try:
        outcome = backuplock.take_with_wait(
            io, command=report.command_name(command_path), now=now, lock=lock,
            wait_seconds=MATTERS_LOCK_WAIT_SECONDS, sleep=sleep,
        )
    except OSError as exc:
        return backuplock.Outcome(backuplock.State.UNREADABLE, report.Problem(
            f"the {lock.noun} lock could not be taken: {exc}",
            f"Repair access to the {lock.noun} lock, then run {retry} again.",
        ))
    if outcome.problem is None:
        return outcome
    if outcome.holder is not None:
        fix = f"Wait for {outcome.holder.command} to finish, then run {retry} again."
    else:
        fix = f"{outcome.problem.fix} Then run {retry} again."
    return replace(outcome, problem=report.Problem(outcome.problem.problem, fix))


def _stores_stage(
    io: LockingHost,
    rendered_dir: PathLike,
    context: _ApplyContext,
    sleep: Callable[[float], None],
    *,
    site_path: PathLike,
    now: datetime | None,
) -> StageResult:
    ready, detail, service = wait_for_store_tier(io, rendered_dir, sleep)
    if not ready:
        return StageResult("stores", False, detail, _logs_fix(rendered_dir, service))
    try:
        result = stores.converge(
            io, rendered_dir, root=context.inputs.checkout
        )
    except OSError as exc:
        return StageResult(
            "stores",
            False,
            f"store convergence failed: {exc}",
            _logs_fix(rendered_dir, STORE_SERVICES[0]),
        )
    if not result.ok:
        return StageResult(
            "stores",
            False,
            result.problem or "store convergence failed",
            result.fix,
        )
    for operation in (
        pgbackrest.ensure_repository,
        pgbackrest.ensure_stanza,
        pgbackrest.check,
        pgbackrest.archive_history,
    ):
        operation_result = operation(io, rendered_dir)
        if not operation_result.ok:
            return StageResult(
                "stores",
                False,
                operation_result.problem or "pgBackRest convergence failed",
                operation_result.fix,
            )
    found = pgbackrest.info(io, rendered_dir)
    cipher_problem = pgbackrest.require_cipher(found)
    if cipher_problem is not None:
        return StageResult("stores", False, cipher_problem.problem, cipher_problem.fix)
    context.repository_empty = not found.has_backup
    outcome = take_matters_lock(
        io, command_path="apply", now=now if now is not None else datetime.now(UTC), sleep=sleep,
    )
    if outcome.problem is not None:
        return StageResult("stores", False, outcome.problem.problem, outcome.problem.fix)
    try:
        generation = matters.ensure_generation(
            io, rendered_dir, Path(context.inputs.checkout), site_path,
            command_path="apply", profile=context.inputs.profile, carry_check=True,
            unchecked_marker=backupset.UNCHECKED_MATTERS_MARKER,
        )
    finally:
        if outcome.state is backuplock.State.HELD:
            backuplock.release(io, lock=backuplock.MATTERS_LOCK)
    if generation.problem is not None:
        return StageResult("stores", False, generation.problem.problem, generation.problem.fix)
    if generation.outcome == "held":
        # Let the other services come up before reporting the held generation at verify.
        assert generation.held_problem is not None
        context.held_problem = report.Problem(
            f"{generation.clause}: {generation.held_problem.problem}",
            f"Run {report.command('index level --repair')}, then run {report.command('apply')} again.",
        )
    changes: list[str] = []
    if result.created_roles:
        changes.append(f"created roles: {', '.join(result.created_roles)}")
    if result.created_databases:
        changes.append(
            f"created databases: {', '.join(result.created_databases)}"
        )
    if result.applied_migrations:
        changes.append(
            f"applied migrations: {', '.join(result.applied_migrations)}"
        )
    changes.append(
        f"pgBackRest stanza {pgbackrest.STANZA} current; archiving verified; "
        f"repository cipher {found.cipher}"
    )
    if context.repository_empty:
        changes.append("repository holds no backup; a full backup is due")
    changes.append(generation.clause)
    return StageResult(
        "stores",
        True,
        "; ".join(changes) or "roles, databases, and migrations are current",
        "",
    )


def _manifest_detail(
    result: owui.BootstrapReport, banners: owui.BannerSync, legal: coverage.CoverageOutcome | None,
) -> str:
    changes: list[str] = []
    if result.created_groups:
        changes.append(f"created groups: {', '.join(result.created_groups)}")
    if result.updated_groups:
        changes.append(f"updated groups: {', '.join(result.updated_groups)}")
    if result.removed_groups:
        changes.append(f"removed groups: {', '.join(result.removed_groups)}")
    if result.removed_functions:
        changes.append(
            f"removed functions: {', '.join(result.removed_functions)}"
        )
    if result.removed_models:
        changes.append(f"removed models: {', '.join(result.removed_models)}")
    if banners.added:
        changes.append(f"added banners: {', '.join(banners.added)}")
    if banners.removed:
        changes.append(f"removed banners: {', '.join(banners.removed)}")
    if banners.replaced:
        changes.append(f"replaced banners: {', '.join(banners.replaced)}")
    if result.minted:
        changes.append(f"minted secrets: {', '.join(result.minted)}")
    if not changes:
        changes.append("frontend state matches the manifest")
    if legal is not None:
        if legal.label is not None:
            changes.append(f"Legal coverage is from {legal.label}")
        else:
            changes.append(coverage.fixed_text_reason(legal.line))
    return "; ".join(changes)


def _load_frontend_manifest(
    io: Host, rendered_dir: PathLike,
) -> Mapping[str, object] | report.Problem:
    manifest_path = Path(rendered_dir) / "open-webui" / "manifest.yaml"
    try:
        return owui.load_manifest(io, manifest_path)
    except ValueError as exc:
        return report.Problem(
            f"manifest is unreadable: {manifest_path} ({exc})",
            _MANIFEST_FIX,
        )


def _read_coverage_under_matters_lock(
    io: ApplyHost,
    rendered_dir: PathLike,
    context: _ApplyContext,
    *,
    now: datetime,
    sleep: Callable[[float], None],
) -> coverage.CoverageOutcome | report.Problem:
    """Read Legal's coverage line while no matters check can write the generation record."""

    outcome = take_matters_lock(io, command_path="apply", now=now, sleep=sleep)
    if outcome.problem is not None:
        return outcome.problem
    try:
        return coverage.read_coverage(
            io, rendered_dir, Path(context.inputs.checkout), context.inputs.profile.corpus_line,
            command_path="apply",
        )
    finally:
        if outcome.state is backuplock.State.HELD:
            backuplock.release(io, lock=backuplock.MATTERS_LOCK)


def _apply_manifest_stage(
    io: ApplyHost,
    rendered_dir: PathLike,
    context: _ApplyContext,
    sleep: Callable[[float], None],
    client_factory: Callable[..., owui.Client],
    *,
    site_path: PathLike,
    now: datetime | None,
) -> StageResult:
    try:
        ready = owui.wait_ready(
            client_factory(), attempts=_READY_ATTEMPTS, sleep=sleep
        )
    except owui.OwuiError as exc:
        return StageResult("apply-manifest", False, exc.problem, exc.fix)
    if not ready.ok:
        return StageResult(
            "apply-manifest",
            False,
            ready.problem or "Open WebUI is not ready",
            ready.fix,
        )

    reader = stores.converge_owui_reader(io, rendered_dir)
    if isinstance(reader, report.Problem):
        return StageResult("apply-manifest", False, reader.problem, reader.fix)
    owner_change = stores.converge_owui_owner_change(io, rendered_dir)
    if isinstance(owner_change, report.Problem):
        return StageResult("apply-manifest", False, owner_change.problem, owner_change.fix)
    manifest = _load_frontend_manifest(io, rendered_dir)
    if isinstance(manifest, report.Problem):
        return StageResult("apply-manifest", False, manifest.problem, manifest.fix)
    model_lock = backuplock.MODEL_RECORDS_LOCK
    instant = now if now is not None else datetime.now(UTC)
    try:
        outcome = backuplock.take_with_wait(
            io, command=report.command_name("apply"), now=instant, lock=model_lock, sleep=sleep,
        )
    except OSError as exc:
        return StageResult(
            "apply-manifest", False, f"the {model_lock.noun} lock could not be taken: {exc}",
            f"Repair access to the {model_lock.noun} lock, then run {report.command('apply')} again.",
        )
    if outcome.problem is not None:
        return StageResult(
            "apply-manifest", False, outcome.problem.problem,
            f"Wait for the lock holder to finish, then run {report.command('apply')} again.",
        )

    legal: coverage.CoverageOutcome | None = None
    try:
        if owui.has_legal_record(manifest):
            source = _read_coverage_under_matters_lock(
                io, rendered_dir, context, now=instant, sleep=sleep,
            )
            if isinstance(source, report.Problem):
                return StageResult("apply-manifest", False, source.problem, source.fix)
            legal = source
        result = owui.bootstrap(
            io,
            client_factory,
            manifest,
            rendered_dir=rendered_dir,
            legal_coverage=legal.sentence if legal is not None else None,
        )
    except owui.OwuiError as exc:
        return StageResult("apply-manifest", False, exc.problem, exc.fix)
    finally:
        if outcome.state is backuplock.State.HELD:
            backuplock.release(io, lock=model_lock)
    if not result.ok:
        return StageResult(
            "apply-manifest",
            False,
            result.problem or "Open WebUI bootstrap failed",
            result.fix,
        )
    config = context.inputs.site
    synced = announcesync.sync(
        io, rendered_dir, hostname=config.hostname, timezone=ZoneInfo(config.office.timezone),
        site_path=site_path,
        now=now if now is not None else datetime.now(UTC), client_factory=client_factory,
    )
    if isinstance(synced, report.Problem):
        return StageResult("apply-manifest", False, synced.problem, synced.fix)
    detail = _manifest_detail(result, synced.changes, legal)
    return StageResult("apply-manifest", True, f"{detail}; {reader}; {owner_change}", "")


def _verify_stage(
    io: Host,
    rendered_dir: PathLike,
    context: _ApplyContext,
    sleep: Callable[[float], None],
    client_factory: Callable[..., owui.Client],
    grafana_client_factory: Callable[..., grafana.Client],
    *,
    start_time: float,
    clock: Callable[[], float],
) -> StageResult:
    expected = service_names(context.inputs)
    slow_start_healthy_seconds: int | None = None
    allowances = slow_start_services()
    slow_starters = tuple(service for service in expected if service in allowances)
    # The slow starters get the long wait, counted from the start stage on
    # the same clock as their healthchecks' start_period; every other service
    # keeps the default bound, so an unrelated failure is reported within a
    # minute with its own logs, never after a slow starter's full allowance.
    if slow_starters:
        without_slow_starters = tuple(
            service for service in expected if service not in allowances
        )
        if without_slow_starters:
            ready, detail, service = wait_for_services(
                io,
                rendered_dir,
                without_slow_starters,
                sleep,
                exact=False,
                require_healthy=False,
            )
            if not ready:
                return StageResult(
                    "verify", False, detail, _logs_fix(rendered_dir, service)
                )

        remaining_seconds = max(allowances[name] for name in slow_starters) - (
            clock() - start_time
        )
        slow_start_attempts = max(
            1, math.floor(remaining_seconds / _VERIFY_SLEEP_SECONDS)
        )
        ready, detail, service = wait_for_services(
            io,
            rendered_dir,
            slow_starters,
            sleep,
            exact=False,
            require_healthy=True,
            attempts=slow_start_attempts,
        )
        if not ready:
            return StageResult(
                "verify", False, detail, _logs_fix(rendered_dir, service)
            )
        slow_start_healthy_seconds = math.floor(clock() - start_time)

        ready, detail, service = wait_for_services(
            io,
            rendered_dir,
            expected,
            sleep,
            exact=True,
            require_healthy=False,
            attempts=1,
        )
        if not ready:
            return StageResult(
                "verify", False, detail, service_fix(rendered_dir, service, expected)
            )
    else:
        ready, detail, service = wait_for_services(
            io, rendered_dir, expected, sleep, exact=True, require_healthy=False
        )
        if not ready:
            return StageResult(
                "verify", False, detail, service_fix(rendered_dir, service, expected)
            )

    rows = record.read_generations(io, rendered_dir, command_path="apply")
    if isinstance(rows, report.Problem):
        return StageResult("verify", False, rows.problem, rows.fix)
    readers = derivedstores.verify_turn_readers(
        io, rendered_dir, tuple(row.gen_id for row in rows if row.state == "live"),
    )
    if isinstance(readers, report.Problem):
        return StageResult("verify", False, readers.problem, readers.fix)

    try:
        probe = tls.probe_ingress(
            io, context.inputs.site.hostname, sleep=sleep,
            address=context.inputs.site.https_address or None,
        )
    except Exception as exc:  # noqa: BLE001  # command boundary must not traceback
        return StageResult(
            "verify",
            False,
            f"ingress probe failed: {type(exc).__name__}: {exc}",
            _logs_fix(rendered_dir, expected[0]),
        )
    if not probe.ok:
        return StageResult(
            "verify", False, probe.detail, _logs_fix(rendered_dir, expected[0])
        )
    try:
        frontend_ready = client_factory().ready()
    except owui.OwuiError as exc:
        return StageResult(
            "verify", False, exc.problem, _logs_fix(rendered_dir, "open-webui")
        )
    if not frontend_ready:
        return StageResult(
            "verify",
            False,
            "Open WebUI /ready did not report status true",
            _logs_fix(rendered_dir, "open-webui"),
        )
    manifest = _load_frontend_manifest(io, rendered_dir)
    if isinstance(manifest, report.Problem):
        return StageResult("verify", False, manifest.problem, manifest.fix)
    try:
        listing = owui.verify_live_models(
            io,
            client_factory,
            manifest,
            sleep=sleep,
            clock=clock,
            missing_key_fix=f"Run {report.command('apply')} to mint the evaluation API key.",
        )
    except owui.OwuiError as exc:
        return StageResult("verify", False, exc.problem, exc.fix or _logs_fix(rendered_dir, "open-webui"))
    if not listing.ok:
        return StageResult(
            "verify",
            False,
            listing.problem or "Open WebUI live model listing could not be verified",
            listing.fix or _logs_fix(rendered_dir, "open-webui"),
        )
    # Grafana's health endpoint needs no credential; the break-glass
    # administrator is for `alerts test`, not for proving the door answers.
    try:
        grafana_ready = grafana.wait_ready(
            grafana_client_factory(), attempts=_READY_ATTEMPTS, sleep=sleep
        )
    except grafana.GrafanaError as exc:
        return StageResult(
            "verify", False, exc.problem, _logs_fix(rendered_dir, "grafana")
        )
    if not grafana_ready.ok:
        return StageResult(
            "verify",
            False,
            grafana_ready.problem or "Grafana is not ready",
            _logs_fix(rendered_dir, "grafana"),
        )
    if context.held_problem is not None:
        return StageResult("verify", False, context.held_problem.problem, context.held_problem.fix)
    verify_detail = (
        "Compose services are running, ingress is verified, and Open WebUI and Grafana are ready"
    )
    verify_detail += listing.success_clause()
    if slow_start_healthy_seconds is not None:
        verify_detail += f", model servers healthy {slow_start_healthy_seconds} s after start"
    verify_detail += f"; {readers.clause}"
    return StageResult(
        "verify",
        True,
        verify_detail,
        "",
    )


def _rendered_units(context: _ApplyContext, suffix: str) -> tuple[str, ...]:
    return tuple(
        rendered_file.relative_path
        for rendered_file in context.rendered.files
        if rendered_file.relative_path.startswith("systemd/")
        and rendered_file.relative_path.endswith(suffix)
    )


def applied_units(applied: AppliedManifest | None, suffix: str) -> set[str]:
    """Unit names with the given suffix in the last verified apply's record."""

    return {
        Path(path).name
        for path in (applied.files if applied is not None else {})
        if path.startswith("systemd/") and path.endswith(suffix)
    }


def never_loaded(io: Host, unit: str) -> bool:
    """Whether systemd knows no unit of this name, so it is already disabled."""

    try:
        result = io.run(["systemctl", "show", "--property=LoadState", "--value", unit])
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "not-found"


def _systemctl_problem(io: Host, argv: list[str], unit: str, action: str) -> str | None:
    try:
        result = io.run(argv)
    except OSError as exc:
        return f"systemctl {action} failed for {unit}: {exc}"
    if result.returncode != 0:
        return f"systemctl {action} failed for {unit}: {command_detail(result)}"
    return None


def disable_unit(io: Host, unit: str) -> str | None:
    """Disable a stale unit and report a failure unless it was never loaded."""

    problem = _systemctl_problem(io, ["systemctl", "disable", "--now", unit], unit, "disable")
    if problem is not None and not never_loaded(io, unit):
        return problem
    return None


@dataclass(frozen=True)
class _TimerState:
    active: str
    unit_file: str
    inactive_since: str


def _timer_state(io: Host, unit: str) -> _TimerState | None:
    """A timer's activity, enablement, and stop time, or None when unreadable."""

    try:
        result = io.run([
            "systemctl", "show", "--property=ActiveState,UnitFileState,InactiveEnterTimestamp", unit
        ])
    except OSError:
        return None
    if result.returncode != 0:
        return None
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" not in line:
            return None
        key, value = line.split("=", 1)
        if key in properties:
            return None
        properties[key] = value
    if not {"ActiveState", "UnitFileState", "InactiveEnterTimestamp"} <= properties.keys():
        return None
    return _TimerState(
        properties["ActiveState"], properties["UnitFileState"], properties["InactiveEnterTimestamp"]
    )


def _timers_stage(
    io: Host, rendered_dir: PathLike, context: _ApplyContext
) -> StageResult:
    """Link the rendered service units, then enable the rendered timers and start each one not stopped by a person.

    A timer refuses to start unless the service it triggers is a loaded unit,
    so services are linked (``systemctl link`` is idempotent) before any timer
    is enabled; units the previous apply rendered and this one does not are
    disabled first.  A stale unit systemd has never loaded here — an applied
    record restored from a host of another kind names units this host never
    linked — counts as disabled; any other disable failure refuses.  An
    absolute path to ``enable`` links and enables in one idempotent call.
    Each timer is read before it is started: one enabled and inactive is a
    person's stop, and starting it would fire the run it skipped at once, so
    it is enabled without starting — its unit file kept current — and the row
    names it with the command that resumes it.  Any other state, an unreadable
    one included, is enabled and started, so a failed timer still refuses.
    """

    service_paths = _rendered_units(context, ".service")
    timer_paths = _rendered_units(context, ".timer")
    stale_timers = tuple(sorted(applied_units(context.applied, ".timer") - {Path(p).name for p in timer_paths}))
    stale_services = tuple(sorted(applied_units(context.applied, ".service") - {Path(p).name for p in service_paths}))
    if not (service_paths or timer_paths or stale_timers or stale_services):
        return StageResult("timers", True, "timers are current", "")

    def run_systemctl(argv: list[str], unit: str, action: str) -> StageResult | None:
        problem = _systemctl_problem(io, argv, unit, action)
        if problem is None:
            return None
        source = logs.unit_source_name(unit)
        assert source is not None, f"Rendered unit {unit} has no log source."
        return StageResult("timers", False, problem, stack.logs_fix(rendered_dir, source))

    problem = _systemctl_problem(io, ["systemctl", "daemon-reload"], "systemd", "daemon-reload")
    if problem is not None:
        return StageResult("timers", False, problem, "journalctl -xe")
    for unit in stale_timers + stale_services:
        problem = disable_unit(io, unit)
        if problem is not None:
            return StageResult("timers", False, problem, stack.production_logs_fix(unit))
    rendered_root = Path(rendered_dir)
    for relative_path in service_paths:
        unit = Path(relative_path).name
        failure = run_systemctl(
            ["systemctl", "link", os.fspath(rendered_root / relative_path)], unit, "link"
        )
        if failure is not None:
            return failure
    enabled: list[str] = []
    stopped: list[str] = []
    for relative_path in timer_paths:
        unit = Path(relative_path).name
        state = _timer_state(io, unit)
        if state is not None and state.active == "inactive" and state.unit_file == "enabled":
            failure = run_systemctl(
                ["systemctl", "enable", os.fspath(rendered_root / relative_path)],
                unit,
                "enable",
            )
            if failure is not None:
                return failure
            match = re.search(r"\b\d{4}-\d{2}-\d{2} \d{2}:\d{2}\b", state.inactive_since)
            stop_time = match.group() if match is not None else "time unknown"
            stopped.append(f"{unit} (stopped {stop_time}; resume: sudo systemctl start {unit})")
            continue
        failure = run_systemctl(
            ["systemctl", "enable", "--now", os.fspath(rendered_root / relative_path)],
            unit,
            "enable",
        )
        if failure is not None:
            return failure
        failure = run_systemctl(["systemctl", "is-active", unit], unit, "is-active")
        if failure is not None:
            return failure
        enabled.append(unit)
    details: list[str] = []
    if enabled:
        details.append(f"enabled timers: {', '.join(enabled)}")
    details.extend(f"left stopped: {item}" for item in stopped)
    detail = "; ".join(details) if details else "timers are current"
    return StageResult("timers", True, detail, "")


def _record_stage(
    io: Host,
    rendered_dir: PathLike,
    site_path: PathLike,
    lock_path: PathLike,
    models_path: PathLike,
    root: Path,
    context: _ApplyContext,
) -> StageResult:
    try:
        site_text = io.read_text(site_path)
        lock_text = io.read_text(lock_path)
        models_lock_text = io.read_text(models_path)
        egress_text = io.read_text(root / "config/egress.yaml")
        manifest = manifest_document(
            context.rendered,
            context.inputs,
            site_text=site_text,
            lock_text=lock_text,
            models_lock_text=models_lock_text,
            egress_text=egress_text,
        )
        io.write_text(Path(rendered_dir) / "applied.yaml", manifest, mode=0o644)
    except (OSError, UnicodeError, ValueError) as exc:
        return StageResult(
            "record",
            False,
            f"could not record applied manifest: {exc}",
            "Repair the rendered output, then re-run apply.",
        )
    return StageResult("record", True, "applied manifest recorded", "")


def _prune_stage(io: Host, context: _ApplyContext) -> StageResult:
    result = imagestore.prune(io, context.target, context.inputs.images.images)
    if result.problem is not None:
        return StageResult("prune", False, result.problem, result.fix)
    return StageResult("prune", True, imagestore.detail(result), "")


def converge(
    io: ApplyHost,
    *,
    rendered_dir: PathLike,
    site_path: PathLike,
    lock_path: PathLike,
    images_path: PathLike,
    models_path: PathLike,
    egress_path: PathLike,
    pull_models: PullModels,
    root: Path,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    client_factory: Callable[..., owui.Client] | None,
    grafana_client_factory: Callable[..., grafana.Client] | None,
    prune_images: bool = False,
    announce: Callable[[_ApplyContext], StageResult] | None = None,
    on_success: Callable[[_ApplyContext], None] | None = None,
    now: datetime | None = None,
) -> int:
    """Run apply's convergence stages after the command preconditions row."""

    start_stage("secrets")
    secrets_result, ensured = _secrets_stage(io)
    print_stage(secrets_result)
    if not secrets_result.ok:
        return 1
    if ensured is not None:
        _print_generated_secrets(ensured)

    start_stage("render")
    rendered_result, context = _render_stage(
        io,
        rendered_dir=rendered_dir,
        site_path=site_path,
        lock_path=lock_path,
        images_path=images_path,
        models_path=models_path,
        root=root,
    )
    print_stage(rendered_result)
    if not rendered_result.ok or context is None:
        return 1
    if announce is not None:
        start_stage("announce")
        print_stage(announce(context))

    start_stage("network")
    network_result = _network_stage(io, context)
    print_stage(network_result)
    if not network_result.ok:
        return 1

    start_stage("registry")
    registry_result = _registry_stage(io, context)
    print_stage(registry_result)
    if not registry_result.ok:
        return 1

    start_stage("pull")
    pull_result = _pull_stage(io, rendered_dir, context)
    print_stage(pull_result)
    if not pull_result.ok:
        return 1

    start_stage("models")
    models_result = _models_stage(io, context, models_path, egress_path, pull_models)
    print_stage(models_result)
    if not models_result.ok:
        return 1

    start_stage("recreate")
    recreate_result = _recreate_stage(io, rendered_dir, context)
    print_stage(recreate_result)
    if not recreate_result.ok:
        return 1

    start_stage("stores")
    stores_result = _stores_stage(io, rendered_dir, context, sleep, site_path=site_path, now=now)
    print_stage(stores_result)
    if not stores_result.ok:
        return 1

    start_stage("start")
    start_result = _start_stage(io, rendered_dir, context)
    print_stage(start_result)
    if not start_result.ok:
        return 1
    start_time = clock()

    factory = client_factory or owui.ingress_client_factory(
        context.inputs.site.hostname, ca_path=tls.CA_PATH
    )
    grafana_factory = grafana_client_factory or grafana.ingress_client_factory(
        context.inputs.site.hostname, ca_path=tls.CA_PATH
    )
    start_stage("apply-manifest")
    apply_manifest_result = _apply_manifest_stage(
        io, rendered_dir, context, sleep, factory, site_path=site_path, now=now,
    )
    print_stage(apply_manifest_result)
    if not apply_manifest_result.ok:
        return 1

    start_stage("verify")
    verify_result = _verify_stage(
        io,
        rendered_dir,
        context,
        sleep,
        factory,
        grafana_factory,
        start_time=start_time,
        clock=clock,
    )
    print_stage(verify_result)
    if not verify_result.ok:
        return 1

    start_stage("timers")
    timers_result = _timers_stage(io, rendered_dir, context)
    print_stage(timers_result)
    if not timers_result.ok:
        return 1

    start_stage("record")
    record_result = _record_stage(
        io, rendered_dir, site_path, lock_path, models_path, root, context
    )
    print_stage(record_result)
    if not record_result.ok:
        return 1
    if prune_images:
        start_stage("prune")
        prune_result = _prune_stage(io, context)
        print_stage(prune_result)
        if not prune_result.ok:
            return 1
    if on_success is not None:
        on_success(context)
    return 0


def run_apply(
    args: object,
    *,
    host: ApplyHost | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    lock_path: PathLike | None = None,
    images_path: PathLike | None = None,
    models_path: PathLike | None = None,
    egress_path: PathLike | None = None,
    pull_models: PullModels | None = None,
    root: PathLike | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_factory: Callable[..., owui.Client] | None = None,
    grafana_client_factory: Callable[..., grafana.Client] | None = None,
    now: datetime | None = None,
) -> int:
    """Run the ordered render/apply/verify stages."""

    del args
    io = host or RealHost()
    if io.geteuid() != 0:
        print(refusal("apply", "root is required.", _root_fix()), file=sys.stderr)
        return 1
    start_stage("preconditions")
    preconditions_result = preconditions(io)
    if not preconditions_result.ok:
        print_stage(preconditions_result)
        return 1

    lock_claim = backuplock.claim(
        io,
        command=report.command_name("apply"),
        now=now if now is not None else datetime.now(UTC),
        wait_seconds=backuplock.ENGINE_WAIT_SECONDS,
        poll_seconds=backuplock.ENGINE_POLL_SECONDS,
        sleep=sleep,
    )
    if lock_claim.refusal is not None:
        print_stage(lock_claim.refusal)
        return 1
    preconditions_result = StageResult(
        preconditions_result.name,
        True,
        f"{preconditions_result.detail}; {lock_claim.detail}",
        preconditions_result.fix,
    )
    checkout = Path(__file__).parents[2] if root is None else Path(root)
    actual_lock = checkout / "host.lock" if lock_path is None else lock_path
    actual_images = checkout / "images.lock" if images_path is None else images_path
    actual_models = checkout / "models.lock" if models_path is None else models_path
    actual_egress = (
        checkout / "config" / "egress.yaml" if egress_path is None else egress_path
    )
    raised: tuple[announcesync.RaiseHandle, str, ZoneInfo] | None = None
    repository_empty = False

    def completed(context: _ApplyContext) -> None:
        nonlocal repository_empty
        repository_empty = context.repository_empty

    def announce(context: _ApplyContext) -> StageResult:
        nonlocal raised
        disrupted = _disrupted_services(io, rendered_dir, context)
        if not disrupted:
            return StageResult(
                "announce", True, "nothing raised (no service a turn passes through is recreated or down)", "",
            )
        config = context.inputs.site
        timezone = ZoneInfo(config.office.timezone)
        handle, row = announcesync.raise_announcement(
            io, rendered_dir, command=report.command_name("apply"), hostname=config.hostname,
            timezone=timezone, site_path=site_path,
            now=now if now is not None else datetime.now(UTC), client_factory=client_factory,
        )
        raised = (handle, config.hostname, timezone)
        return StageResult(row.name, row.ok, f"{row.detail} (disrupted services: {', '.join(disrupted)})", row.fix)

    try:
        problem = derivedstores.unfinished_reseed(io, command_path="apply")
        if problem is not None:
            print_stage(StageResult("preconditions", False, problem.problem, problem.fix))
            return 1
        print_stage(preconditions_result)
        exit_code = converge(
            io,
            rendered_dir=rendered_dir,
            site_path=site_path,
            lock_path=actual_lock,
            images_path=actual_images,
            models_path=actual_models,
            egress_path=actual_egress,
            pull_models=pull_models or weights.pull_profile,
            root=checkout,
            sleep=sleep,
            clock=clock,
            client_factory=client_factory,
            grafana_client_factory=grafana_client_factory,
            prune_images=True,
            announce=announce,
            on_success=completed,
            now=now,
        )
    finally:
        try:
            if raised is not None:
                handle, hostname, timezone = raised
                start_stage("clear")
                cleared = announcesync.clear_announcement(
                    io, rendered_dir, handle, hostname=hostname, timezone=timezone, site_path=site_path,
                    now=now if now is not None else datetime.now(UTC), client_factory=client_factory,
                )
                if cleared is not None:
                    print_stage(cleared)
        finally:
            backuplock.release_claim(io, lock_claim)
    if exit_code == 0 and repository_empty:
        print(report.next_step("backup run --full"))
    return exit_code
