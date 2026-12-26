"""The ordered host command for rotating one generated secret.

The seeded class resets Grafana's stored administrator password through its own
CLI, rewrites the file, and verifies sign-in without recreating anything.
The rewrite and remint classes regenerate one secret and recreate exactly the
services that loaded the old value, then converge the rest of the stack the way
``apply`` does. Every other registry name refuses before any change, naming the
class of its second home or the office's replacement path.
"""

import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from gideon.host import (
    apply,
    backuplock,
    derivedstores,
    grafana,
    owui,
    report,
    secrets,
    stack,
    tls,
    weights,
)
from gideon.host.render import RenderedSet, RenderInputs, render_all
from gideon.host.render import command as render_command
from gideon.host.render.compose import service_names
from gideon.host.render.consumers import SecretConsumers, consumers_of
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.owui import BREAK_GLASS, EVAL_IDENTITY
from gideon.host.render.services import slow_start_services
from gideon.host.report import StageResult, print_stage, refusal
from gideon.host.secrets import ROTATABLE_CLASSES, registry_entry, secret_path
from gideon.host.stores import ROLE_SPECS
from gideon.host.sysio import Host, PathLike, RealHost

_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_COMPOSE_FILE: Final = f"{_RENDERED_DIR}/compose.yaml"
_INPUTS_FIX: Final = "Correct the render inputs named above, then retry."
# A second home needs its consumer's own route; Grafana's seeded administrator
# is the exception whose stored value the command resets through its CLI.
_ONLY_HOME_RULE: Final = (
    "this command rotates only a secret whose file is its only home, or Grafana's "
    "seeded administrator, whose stored value it resets through Grafana's own CLI"
)
_GRAFANA_SERVICE: Final = "grafana"
_RESET_ARGV: Final = (
    "grafana", "cli", "admin", "reset-admin-password", "--password-from-stdin"
)
_RESET_SUCCESS: Final = "Admin password changed successfully"
# exempt: one Grafana CLI password reset must finish before the file is written.
_RESET_TIMEOUT: Final = 60

# Release identities the refusals name, never a value: the superuser is the
# image's fixed role, the application roles are the store convergence's own
# registry, and the two logins are the frontend's machine identities.
_ROLE_NAMES: Final[Mapping[str, str]] = {
    "postgres_superuser_password": "postgres",
    **{spec.secret_name: spec.name for spec in ROLE_SPECS if spec.secret_name is not None},
}
_ACCOUNT_LOGINS: Final[Mapping[str, str]] = {
    "gideon_admin_password": BREAK_GLASS.username,
    "gideon_eval_password": EVAL_IDENTITY.username,
}


def _apply_command() -> str:
    return report.command("apply")


def _rotate_command() -> str:
    return report.command("secrets rotate")


def _render_diff_command() -> str:
    return report.command("render --diff")


def _pending_fix() -> str:
    return f"Run {_render_diff_command()}, then {_apply_command()}, then retry."


def _apply_fix() -> str:
    return report.apply_fix()


@dataclass(frozen=True, slots=True)
class _RotationContext:
    inputs: RenderInputs
    rendered: RenderedSet
    consumers: SecretConsumers


def _refuse(problem: object, fix: str) -> int:
    print(refusal("secrets rotate", problem, fix), file=sys.stderr)
    return 1


def _role_fix(name: str, role: str) -> str:
    return (
        f"Change it in the role first (ALTER ROLE {role} PASSWORD over psql on stdin: "
        f"sudo docker compose -f {_COMPOSE_FILE} exec -T postgres psql -U postgres "
        f"-d postgres -f -), rewrite {secret_path(name)} in place, recreate every service "
        f"that mounts or carries it by hand (sudo docker compose -f {_COMPOSE_FILE} up -d "
        f"--no-deps --force-recreate <service>), then {_apply_command()}; a ticket of its "
        f"own — {_ONLY_HOME_RULE}."
    )


def _account_fix(name: str, login: str) -> str:
    return (
        f"Change {login}'s password in the frontend first (the account's own password "
        f"route, signed in as {login}), rewrite {secret_path(name)} in place, then "
        f"{_apply_command()}; a ticket of its own — {_ONLY_HOME_RULE}."
    )


def _pre_run_refusal(name: str) -> int | None:
    """The refusal for a name the command will not rotate, or None for a rotatable one."""

    entry = registry_entry(name)
    if entry is None:
        supplied = next(
            (candidate for candidate in secrets.SUPPLIED_REGISTRY if candidate.name == name),
            None,
        )
        if supplied is not None:
            return _refuse(
                f"{name} is a supplied secret, which the office replaces.",
                supplied.replaced_by,
            )
        rotatable = ", ".join(sorted(secrets.ROTATABLE_NAMES))
        generated = ", ".join(sorted(secrets.GENERATED_NAMES))
        supplied_names = ", ".join(sorted(secrets.SUPPLIED_NAMES))
        return _refuse(
            f"unknown secret name {name}.",
            f"Run {_rotate_command()} <name> with a rotatable name ({rotatable}); every other "
            f"registry name refuses naming its path (generated: {generated}; supplied: "
            f"{supplied_names}).",
        )
    if entry.rotation in ROTATABLE_CLASSES:
        return None
    if entry.rotation == "role":
        role = _ROLE_NAMES[name]
        return _refuse(
            f"{name} also lives in the Postgres role {role}, which apply never alters.",
            _role_fix(name, role),
        )
    if entry.rotation == "account":
        login = _ACCOUNT_LOGINS[name]
        return _refuse(
            f"{name} also lives in the frontend account {login}.",
            _account_fix(name, login),
        )
    if entry.rotation == "repository":
        return _refuse(
            f"{name} also lives in the pgBackRest repository, which pgBackRest cannot re-key.",
            "To change the passphrase, create a new repository by hand per "
            "docs/runbooks/backup-restore.md §9.",
        )
    return None


def _pending_reason(judgment: render_command.RecreateJudgment) -> str:
    reasons = [
        label if judgment.first_apply else f"{label}: {', '.join(services)}"
        for label, services in judgment.reasons()
    ]
    return "; ".join(reasons) or "pending change"


def _preconditions(
    io: Host,
    *,
    rendered_dir: PathLike,
    site_path: PathLike,
    lock_path: PathLike,
    images_path: PathLike,
    models_path: PathLike,
    root: Path,
    entry: secrets.GeneratedSecret,
) -> tuple[StageResult, _RotationContext | None]:
    """Docker Compose, the rendered tree, the applied record, and no pending change."""

    result = apply.preconditions(io)
    if not result.ok:
        return result, None

    rendered = Path(rendered_dir)
    compose_path = rendered / "compose.yaml"
    if not io.exists(compose_path):
        return (
            StageResult(
                "preconditions", False, f"rendered Compose file is missing: {compose_path}", _apply_fix()
            ),
            None,
        )
    applied_path = rendered / "applied.yaml"
    if not io.exists(applied_path):
        return (
            StageResult(
                "preconditions", False, f"no verified apply is recorded: {applied_path}", _apply_fix()
            ),
            None,
        )

    loaded = render_command.load_render_inputs(
        io,
        site_path=site_path,
        lock_path=lock_path,
        images_path=images_path,
        models_path=models_path,
        root=root,
        command="secrets rotate",
    )
    if loaded is None:
        return (
            StageResult("preconditions", False, "render inputs were refused", _INPUTS_FIX),
            None,
        )
    inputs = loaded[0]
    try:
        rendered_set = render_all(inputs)
        digests = render_command.compose_digests(inputs)
        applied = render_command.read_applied_manifest(io, applied_path)
        judgment = render_command.recreate_judgment(
            rendered_set, applied, service_names(inputs), digests
        )
    except Exception as exc:  # noqa: BLE001  # command boundary must not traceback
        return (
            StageResult(
                "preconditions", False, f"rendered state is unreadable: {exc}", _apply_fix()
            ),
            None,
        )
    if judgment.services:
        return (
            StageResult(
                "preconditions",
                False,
                f"apply has pending changes ({_pending_reason(judgment)}); a rotation "
                "recreates exactly the secret's consumers.",
                _pending_fix(),
            ),
            None,
        )
    if entry.rotation != "seeded" and inputs.site.https_address:
        command = report.command(f"secrets rotate {entry.name}")
        problem = tls.certificate_address_problem(
            io,
            inputs.site.https_address,
            after_reissue=f"run {report.command('tls reload')}, then re-run {command}",
            after_withdrawal=f"run {_apply_command()}, then re-run {command}",
            retry=f"then re-run {command}",
        )
        if problem is not None:
            return StageResult("preconditions", False, problem.problem, problem.fix), None
    return (
        StageResult(
            "preconditions",
            True,
            "Docker Compose is available, a verified apply is recorded, and no change is pending",
            "",
        ),
        _RotationContext(inputs, rendered_set, consumers_of(inputs, entry.name)),
    )


def _plan(name: str, entry: secrets.GeneratedSecret, consumers: SecretConsumers) -> StageResult:
    """What the run will do: the class, the consumers, and each consumer's unavailability."""

    if entry.rotation == "seeded":
        return StageResult(
            "plan",
            True,
            f"{name}: seeded — Grafana's stored password reset through its CLI in the "
            f"{_GRAFANA_SERVICE} service with the value on stdin, then the file rewritten; "
            f"{', '.join(consumers.mounts)} reads the file at first start only and is not "
            "recreated; copy the new value into the office password manager",
            "",
        )
    if entry.rotation == "remint":
        return StageResult(
            "plan",
            True,
            f"{name}: remint — the file removed and re-minted by the apply-manifest stage; "
            "no service recreated",
            "",
        )
    if not consumers.mounts and not consumers.carried:
        return StageResult(
            "plan", True, f"no service on this host consumes {name}; nothing rotated", ""
        )
    parts: list[str] = []
    if consumers.mounts:
        allowances = slow_start_services()
        mounts = ", ".join(
            f"{service} (cold start; apply waits up to {allowances[service]} s)"
            if service in allowances
            else f"{service} (seconds)"
            for service in consumers.mounts
        )
        parts.append(f"recreated by mount: {mounts}")
    if consumers.carried:
        parts.append(
            "recreated by the converge for changed rendered files: "
            + ", ".join(consumers.carried)
        )
    return StageResult("plan", True, f"{name}: rewrite — " + "; ".join(parts), "")


def _rotate(io: Host, name: str, entry: secrets.GeneratedSecret) -> StageResult:
    """Write a new secret file, or remove a minted key's file; never its value."""

    path = secret_path(name)
    if entry.rotation == "rewrite":
        rotation = secrets.rotate_generated(io, name)
        if not rotation.ok:
            return StageResult("rotate", False, rotation.problem or "rotation failed", rotation.fix)
        if entry.kind == "key":
            certificate = secrets.issued_certificate(name)
            detail = (
                f"{name}: new key written to {path} and certificate re-issued at "
                f"{secret_path(certificate.name)} (root:gideon 0440)"
            )
        elif entry.kind == "certificate":
            detail = f"{name}: certificate re-issued at {path} (root:gideon 0440)"
        else:
            detail = f"{name}: new value written to {path} (root:gideon 0440)"
        return StageResult(
            "rotate", True, detail, ""
        )
    try:
        io.unlink(path, missing_ok=True)
    except OSError as exc:
        return StageResult(
            "rotate",
            False,
            f"could not remove {path}: {exc}",
            f"Correct {path}, then {_apply_command()}, then retry.",
        )
    return StageResult("rotate", True, f"{name}: file removed; re-minted below", "")


def _reset(io: Host, rendered_dir: PathLike, name: str, value: str) -> StageResult:
    """Reset Grafana's stored administrator password, carrying the value on stdin."""

    fix = (
        "Nothing was written; read the logs with "
        f"{stack.logs_fix(rendered_dir, _GRAFANA_SERVICE)}, "
        f"then run {_rotate_command()} {name} again."
    )
    try:
        result = io.run(
            stack.exec_argv(rendered_dir, _GRAFANA_SERVICE, *_RESET_ARGV),
            input=value + "\n",
            timeout=_RESET_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return StageResult(
            "reset", False, f"Grafana password reset exceeded {_RESET_TIMEOUT} s", fix
        )
    except (OSError, subprocess.SubprocessError):
        return StageResult("reset", False, "could not run Grafana's password reset CLI", fix)
    if result.returncode != 0 or _RESET_SUCCESS not in result.stdout:
        return StageResult(
            "reset", False, report.command_detail(result).replace(value, "<redacted>"), fix
        )
    return StageResult(
        "reset", True,
        f"stored password for {GRAFANA_ADMIN_USER} reset through the CLI in the "
        f"{_GRAFANA_SERVICE} service, the value on stdin",
        "",
    )


def _write_seeded(io: Host, name: str, value: str) -> StageResult:
    """Record the seeded password as an owned secret file after its CLI reset."""

    path = secret_path(name)
    try:
        problem = secrets.write_secret(io, name, value)
    except (OSError, subprocess.SubprocessError):
        problem = "could not write the secret or resolve the service group"
    if problem is not None:
        return StageResult(
            "rotate", False, problem.replace(value, "<redacted>"),
            f"Correct {path} to root:gideon 0440, then run {_rotate_command()} {name} "
            "again: Grafana already holds a value the file does not, and a re-run resets "
            "it needing no old value.",
        )
    return StageResult("rotate", True, f"{name}: new value written to {path} (root:gideon 0440)", "")


def _verify_sign_in(
    io: Host,
    name: str,
    hostname: str,
    grafana_client_factory: Callable[..., grafana.Client] | None,
) -> StageResult:
    """Read back the secret file and check its administrator credential through ingress."""

    access = grafana.administrator(io, hostname, client_factory=grafana_client_factory)
    if isinstance(access, report.Problem):
        return StageResult(
            "verify", False, access.problem, f"Run {_rotate_command()} {name} again."
        )
    try:
        problem = grafana.verify_sign_in(access.client())
    except grafana.GrafanaError as exc:
        problem = exc.problem
    if problem is not None:
        return StageResult(
            "verify", False, problem,
            f"The file holds the value Grafana was given; run {_rotate_command()} {name} "
            "again.",
        )
    return StageResult(
        "verify", True,
        f"signed in as {GRAFANA_ADMIN_USER} through the ingress with the file's value",
        "",
    )


def _rotate_seeded(
    io: Host,
    name: str,
    entry: secrets.GeneratedSecret,
    context: _RotationContext,
    rendered_dir: PathLike,
    grafana_client_factory: Callable[..., grafana.Client] | None,
) -> int:
    """Reset, record, and verify the seeded password, stopping at the first failed row."""

    print_stage(_plan(name, entry, context.consumers))
    value = secrets.mint_password()
    for step in (
        lambda: _reset(io, rendered_dir, name, value),
        lambda: _write_seeded(io, name, value),
        lambda: _verify_sign_in(io, name, context.inputs.site.hostname, grafana_client_factory),
    ):
        result = step()
        print_stage(result)
        if not result.ok:
            return 1
    print(f"Copy the new value from {secret_path(name)} into the office password manager.")
    return 0


def _recreate(
    io: Host, rendered_dir: PathLike, name: str, mounts: tuple[str, ...]
) -> StageResult:
    """Force-recreate each service that mounts the secret, once, in service order."""

    failure = apply.force_recreate_services(io, rendered_dir, mounts, "recreate")
    if failure is not None:
        # The value is written and this consumer still holds the old one: apply
        # converges the carriers and clears the precondition, then a fresh
        # rotation reaches every consumer.
        return StageResult(
            "recreate",
            False,
            failure.detail,
            f"Run {failure.fix}, then {_apply_command()}, then {_rotate_command()} {name} again.",
        )
    if not mounts:
        return StageResult("recreate", True, f"no service mounts {name}", "")
    return StageResult("recreate", True, f"recreated {', '.join(mounts)}: mount {name}", "")


def run_secrets_rotate(
    args: object,
    *,
    host: apply.ApplyHost | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    lock_path: PathLike | None = None,
    images_path: PathLike | None = None,
    models_path: PathLike | None = None,
    egress_path: PathLike | None = None,
    pull_models: apply.PullModels | None = None,
    root: PathLike | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    client_factory: Callable[..., owui.Client] | None = None,
    grafana_client_factory: Callable[..., grafana.Client] | None = None,
    now: datetime | None = None,
) -> int:
    """Rotate one generated secret through its registry class's route."""

    name = str(getattr(args, "name", ""))
    io = host or RealHost()
    if io.geteuid() != 0:
        return _refuse("root is required.", report.root_fix(f"secrets rotate {name}"))
    refusal_code = _pre_run_refusal(name)
    if refusal_code is not None:
        return refusal_code
    entry = registry_entry(name)
    assert entry is not None

    checkout = Path(__file__).parents[2] if root is None else Path(root)
    actual_lock = checkout / "host.lock" if lock_path is None else lock_path
    actual_images = checkout / "images.lock" if images_path is None else images_path
    actual_models = checkout / "models.lock" if models_path is None else models_path
    actual_egress = (
        checkout / "config" / "egress.yaml" if egress_path is None else egress_path
    )
    preconditions, context = _preconditions(
        io,
        rendered_dir=rendered_dir,
        site_path=site_path,
        lock_path=actual_lock,
        images_path=actual_images,
        models_path=actual_models,
        root=checkout,
        entry=entry,
    )
    if not preconditions.ok or context is None:
        print_stage(preconditions)
        return 1

    if entry.rotation == "seeded":
        print_stage(StageResult(
            preconditions.name,
            True,
            f"{preconditions.detail}; no engine lock taken — nothing is recreated",
            preconditions.fix,
        ))
        return _rotate_seeded(io, name, entry, context, rendered_dir, grafana_client_factory)

    lock_claim = backuplock.claim(
        io,
        command=report.command_name(f"secrets rotate {name}"),
        now=now if now is not None else datetime.now(UTC),
    )
    if lock_claim.refusal is not None:
        print_stage(lock_claim.refusal)
        return 1
    preconditions = StageResult(
        preconditions.name,
        True,
        f"{preconditions.detail}; {lock_claim.detail}",
        preconditions.fix,
    )
    try:
        problem = derivedstores.unfinished_reseed(io, command_path=f"secrets rotate {name}")
        if problem is not None:
            print_stage(StageResult("preconditions", False, problem.problem, problem.fix))
            return 1
        print_stage(preconditions)
        consumers = context.consumers
        print_stage(_plan(name, entry, consumers))
        if entry.rotation == "rewrite" and not consumers.mounts and not consumers.carried:
            return 0

        rotate_result = _rotate(io, name, entry)
        print_stage(rotate_result)
        if not rotate_result.ok:
            return 1

        recreate_result = _recreate(io, rendered_dir, name, consumers.mounts)
        print_stage(recreate_result)
        if not recreate_result.ok:
            return 1

        return apply.converge(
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
        )
    finally:
        backuplock.release_claim(io, lock_claim)
