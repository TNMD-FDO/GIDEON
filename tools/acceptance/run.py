"""The ordered acceptance stages and their box-side runner."""

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from gideon.host import install, report, site, tls
from gideon.host.checks import Severity
from gideon.host.checks.services import LdapCheck
from gideon.host.lock import load_host_lock
from gideon.host.lock import render_errors as render_lock_errors
from gideon.host.report import StageResult, print_stage, stage_line
from gideon.host.stages import site_problem
from gideon.host.steps.services import acceptance_image_path
from gideon.host.sysio import Host, LstatHost
from tools.acceptance import (
    cotenant,
    domain,
    fullrestore,
    hold,
    image,
    pair,
    rehearsal,
    seed,
    services,
    vm,
)
from tools.acceptance.context import (
    ACCEPTANCE_REGISTRY_AUTHORITY,
    HARNESS_ROOT,
    HarnessContext,
    RunSpec,
    SinkFactory,
    Stage,
    StandInFactory,
    authenticated_messages,
    checkout_git,
)
from tools.ownership import restore_ownership, sudo_ids
from tools.pinwatch.fetch import Fetcher, FetchError

_TOOLS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("virsh", ("virsh", "--version")),
    ("qemu-img", ("qemu-img", "--version")),
    ("guestfish", ("guestfish", "--version")),
    ("virt-customize", ("virt-customize", "--version")),
    ("cloud-localds", ("cloud-localds", "--version")),
    ("openssl", ("openssl", "version")),
    ("ssh", ("ssh", "-V")),
    ("git", ("git", "--version")),
)
_ROOT_FIX = "Run sudo python3 -m tools.acceptance <ref>, then retry."
_NETWORK_FIX = "Start and autostart libvirt's default network, then retry acceptance."
_REGISTRY_FIX = "Start the provisioned registry on the libvirt bridge, then retry acceptance."
_SITE_FIX = "Correct /etc/gideon/site.yaml, then retry acceptance."
_REF_FIX = "Correct the checkout ref, then retry python3 -m tools.acceptance <ref>."
_TEARDOWN_FIX = "Remove only the harness-owned VM, then retry acceptance."
_SINK_WAIT_SECONDS: Final = 60
_SINK_POLL_SECONDS: Final = 1
_PREFLIGHT_TIMEOUT_SECONDS: Final = 900
_INSTALL_TIMEOUT_SECONDS: Final = 3600
# alerts test waits for Grafana's readiness itself before sending.
_ALERTS_TIMEOUT_SECONDS: Final = 300
_PROBE_FIX = "Inspect openssl s_client and the VM's console.log, then retry acceptance."


def _kvm_fix() -> str:
    return f"Run {report.command('host provision --only kvm')}, then retry acceptance."


def _stage_refusal(detail: str, fix: str) -> StageResult:
    return StageResult("preconditions", False, detail, fix)


def _sha256_matches(io: Host, path: Path, expected: str) -> bool:
    result = io.run(["sha256sum", str(path)])
    if result.returncode != 0:
        return False
    fields = result.stdout.split()
    return bool(fields) and fields[0].casefold() == expected.casefold()


def _network_active(text: str) -> bool:
    return any(
        key.strip() == "Active" and value.strip().casefold() == "yes"
        for line in text.splitlines()
        for key, separator, value in (line.partition(":"),)
        if separator
    )


def _resolve_ref(ctx: HarnessContext) -> StageResult | None:
    result = ctx.host.run(
        checkout_git(ctx.repository, "rev-parse", "--verify", f"{ctx.spec.ref}^{{commit}}"),
        cwd=ctx.repository,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return _stage_refusal(
            f"ref does not resolve in the checkout: {ctx.spec.ref}", _REF_FIX
        )
    ctx.spec = replace(ctx.spec, resolved_commit=result.stdout.strip())
    ctx.run_id = f"{ctx.spec.vm_name}-{ctx.spec.resolved_commit[:12]}"
    return None


def preconditions(ctx: HarnessContext) -> StageResult:
    """Check root, host tools, pins, networking, site, ref, and old VMs."""

    if ctx.host.geteuid() != 0:
        return _stage_refusal("root is required", _ROOT_FIX)
    ctx.host.mkdir(ctx.spec.out, mode=0o755, parents=True, exist_ok=True)

    try:
        lock_result = load_host_lock(ctx.checkout / "host.lock", host=ctx.host)
    except (OSError, UnicodeError) as exc:
        return _stage_refusal(f"host.lock could not be loaded: {exc}", _kvm_fix())
    if lock_result.errors or lock_result.lock is None:
        return _stage_refusal(render_lock_errors(lock_result.errors), _kvm_fix())
    ctx.lock = lock_result.lock

    # Only the seam's 127 means absent: a tool that answers its version probe
    # with any other status is installed.
    for name, argv in _TOOLS:
        try:
            result = ctx.host.run(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            return _stage_refusal(f"required tool is unavailable: {name} ({exc})", _kvm_fix())
        if result.returncode == 127:
            return _stage_refusal(f"required tool is not installed: {name}", _kvm_fix())

    image = acceptance_image_path(ctx.lock)
    if not ctx.host.exists(image):
        return _stage_refusal(f"pinned acceptance image is missing: {image}", _kvm_fix())
    if not _sha256_matches(ctx.host, image, ctx.lock.acceptance_vm_image.sha256):
        return _stage_refusal(
            f"pinned acceptance image checksum mismatch: {image}", _kvm_fix()
        )

    network = ctx.host.run(["virsh", "net-info", "default"])
    if network.returncode != 0 or not _network_active(network.stdout):
        return _stage_refusal("libvirt default network is not active", _NETWORK_FIX)

    try:
        response = ctx.fetcher.get(
            f"http://{ACCEPTANCE_REGISTRY_AUTHORITY}/v2/"
        )
    except FetchError as exc:
        return _stage_refusal(f"acceptance registry is unreachable: {exc}", _REGISTRY_FIX)
    del response  # Any HTTP response, including an error status, proves liveness.

    loaded = site.load_site(ctx.site_path, host=ctx.host)
    if loaded.errors or loaded.config is None:
        return _stage_refusal(site_problem(loaded) or "site file is invalid", _SITE_FIX)
    ctx.site = loaded.config

    unresolved = _resolve_ref(ctx)
    if unresolved is not None:
        return unresolved

    stale_rule = services.sweep_ufw(ctx)
    if stale_rule is not None:
        return stale_rule

    existing = domain.sweep_leftover(
        ctx.host,
        name=ctx.spec.vm_name,
        harness_root=HARNESS_ROOT,
        run_dir=ctx.spec.run_dir,
    )
    if not existing.ok:
        return existing
    detail = "acceptance preconditions passed"
    # A session without root cannot ask libvirt what an earlier run left behind.
    if existing.detail == domain.leftover_removed(ctx.spec.vm_name):
        detail = f"{detail}; {existing.detail}"
    return StageResult("preconditions", True, detail, "")


def _allocated_size(io: Host, run_dir: Path) -> str:
    # Allocated blocks, never the apparent size: the data disk is sparse.
    # The figure is a record, so a failed read never fails the teardown.
    try:
        result = io.run(["du", "-s", "-B1", str(run_dir)])
    except (OSError, subprocess.SubprocessError):
        return "run directory size unknown"
    fields = result.stdout.split()
    if result.returncode != 0 or not fields or not fields[0].isdigit():
        return "run directory size unknown"
    return f"run directory allocated {fields[0]} bytes"


def _teardown(ctx: HarnessContext, *, remove_vm: bool = True) -> StageResult:
    """Stop run services and, unless kept, remove only the owned VM/files."""

    failures: list[StageResult] = []
    details: list[str] = []
    had_sink = ctx.sink is not None
    had_rule = ctx.ufw_rule is not None
    stopped = services.stop_sink(ctx)
    if stopped is not None:
        failures.append(stopped)
    elif had_sink:
        details.append("SMTP sink stopped")
    standin = ctx.standin
    stopped = services.stop_standin(ctx)
    if stopped is not None:
        failures.append(stopped)
    elif standin is not None:
        details.append(
            f"LDAP stand-in stopped: {standin.binds_accepted} binds accepted, "
            f"{standin.binds_refused} binds refused, {standin.searches} searches"
        )
    had_standin_rule = ctx.standin_rule is not None
    removed_rule = services.remove_rule(ctx)
    if removed_rule is not None:
        failures.append(removed_rule)
    elif had_standin_rule:
        details.append("acceptance UFW rules removed")
    elif had_rule:
        details.append("acceptance UFW rule removed")

    if remove_vm:
        if ctx.run_dir_created or ctx.domain_defined:
            details.append(_allocated_size(ctx.host, ctx.spec.run_dir))
            vm_result = domain.teardown(
                ctx.host,
                name=ctx.spec.vm_name,
                run_dir=ctx.spec.run_dir,
                harness_root=HARNESS_ROOT,
                defined=ctx.domain_defined,
            )
        else:
            vm_result = StageResult("teardown", True, "nothing to tear down", "")
        if not vm_result.ok:
            failures.append(vm_result)
        else:
            details.insert(0, vm_result.detail)
    if failures:
        first = failures[0]
        return StageResult("teardown", False, first.detail, first.fix)
    return StageResult("teardown", True, "; ".join(details), "")


def _services_stage(ctx: HarnessContext) -> StageResult:
    return services.prepare(ctx)


def _first_provision(ctx: HarnessContext) -> StageResult:
    # Before the site file the site-dependent steps are blocked by design.
    return vm.provision(ctx, allow_blocked=True)


def _second_provision(ctx: HarnessContext) -> StageResult:
    return vm.provision(ctx, allow_blocked=False)


def _before_first_provision(ctx: HarnessContext) -> StageResult:
    return vm.provision(ctx, allow_blocked=True, acknowledge=True)


def _before_second_provision(ctx: HarnessContext) -> StageResult:
    return vm.provision(ctx, allow_blocked=False, acknowledge=True)


def _site_stage(ctx: HarnessContext) -> StageResult:
    return services.install_site(ctx)


def _authorize_stage(ctx: HarnessContext) -> StageResult:
    return services.authorize(ctx)


def _wait_for_messages(
    ctx: HarnessContext,
    before: int,
) -> tuple[bool, int]:
    attempts = max(1, int(_SINK_WAIT_SECONDS / _SINK_POLL_SECONDS) + 1)
    for attempt in range(attempts):
        count = len(authenticated_messages(ctx))
        if count > before:
            return True, count
        if attempt + 1 < attempts:
            ctx.sleep(_SINK_POLL_SECONDS)
    return False, len(authenticated_messages(ctx))


def _preflight_stage(ctx: HarnessContext) -> StageResult:
    # The second run finds the first run's message in the sink already.
    before = len(authenticated_messages(ctx))
    transcript = ctx.spec.out / f"{ctx.stage_index:02d}-preflight.txt"
    standin = ctx.standin if ctx.spec.synthetic_site else None
    binds_before = standin.binds_accepted if standin is not None else 0
    opening = f"{LdapCheck.name}: {Severity.PASS.value} — "
    ldap_passed = False

    # The row is judged before redaction, since a box site value equal to the
    # check's name would otherwise mask the opening in the stored transcript.
    def read_ldap_row(raw: str) -> None:
        nonlocal ldap_passed
        ldap_passed = any(line.startswith(opening) for line in raw.splitlines())

    result, _text = vm.run_product(
        ctx,
        "preflight",
        "preflight.txt",
        ["./preflight.sh"],
        timeout=_PREFLIGHT_TIMEOUT_SECONDS,
        inspect=read_ldap_row if ctx.spec.synthetic_site else None,
    )
    if not result.ok:
        return result
    directory_detail = ""
    if ctx.spec.synthetic_site:
        accepted = standin.binds_accepted if standin is not None else 0
        if accepted <= binds_before:
            problem = "preflight produced no new accepted bind at the LDAP stand-in"
        elif not ldap_passed:
            problem = f"preflight lacks the passing {LdapCheck.name} row"
        else:
            problem = ""
        if problem:
            return StageResult(
                "preflight", False, f"{problem}; transcript {transcript}",
                f"Inspect {transcript}, then retry acceptance.",
            )
        directory_detail = f"; LDAP stand-in holds {accepted} accepted bind(s)"
    found, authenticated = _wait_for_messages(ctx, before)
    if not found:
        return StageResult(
            "preflight",
            False,
            f"preflight produced no authenticated TLS SMTP message; transcript {transcript}",
            f"Inspect {transcript}, then retry acceptance.",
        )
    return StageResult(
        "preflight",
        True,
        f"preflight passed; sink holds {authenticated} authenticated TLS message(s){directory_detail}",
        "",
    )


def _install_stage(ctx: HarnessContext) -> StageResult:
    transcript = ctx.spec.out / f"{ctx.stage_index:02d}-install.txt"
    result, text = vm.run_product(
        ctx,
        "install",
        "install.txt",
        ["./install.sh"],
        timeout=_INSTALL_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return result
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith(("http://", "https://")):
        return StageResult(
            "install",
            False,
            f"install did not finish with a URL; transcript {transcript}",
            f"Inspect {transcript}, then retry acceptance.",
        )
    # The VM is a no-GPU host, so the only row a correct install prints
    # for the engine gate is the skip; the old inert row or any other detail is red here.
    expected_engine_verify = stage_line(
        StageResult("engine-verify", True, install.ENGINE_VERIFY_SKIPPED_DETAIL, "")
    )
    if expected_engine_verify not in lines:
        return StageResult(
            "install",
            False,
            f"install transcript lacks the required engine-verify row; transcript {transcript}",
            f"Inspect {transcript}, then retry acceptance.",
        )
    worker_row = vm.row_details(text).get("worker-verify")
    if worker_row is None or worker_row[0] != "ok":
        return StageResult(
            "install",
            False,
            f"install transcript lacks the required worker-verify ok row; transcript {transcript}",
            f"Inspect {transcript}, then retry acceptance.",
        )
    ctx.install_url = lines[-1]
    return StageResult(
        "install",
        True,
        f"installed at {ctx.install_url}; worker-verify ok; {install.ENGINE_VERIFY_SKIPPED_DETAIL}",
        "",
    )


def _alerts_stage(ctx: HarnessContext) -> StageResult:
    before = len(authenticated_messages(ctx))
    transcript = ctx.spec.out / f"{ctx.stage_index:02d}-alerts.txt"
    result, _text = vm.run_product(
        ctx,
        "alerts",
        "alerts.txt",
        ["python3", "-m", "gideon", "alerts", "test"],
        timeout=_ALERTS_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return result
    found, count = _wait_for_messages(ctx, before)
    if not found:
        return StageResult(
            "alerts",
            False,
            f"sink did not receive a new authenticated TLS alert; transcript {transcript}",
            f"Inspect {transcript} and the sink, then retry acceptance.",
        )
    return StageResult("alerts", True, f"alerts test delivered; sink holds {count} authenticated TLS message(s)", "")


def _probe_stage(ctx: HarnessContext) -> StageResult:
    material = ctx.services
    if material is None or ctx.address is None:
        return StageResult("probe", False, "probe inputs were not prepared", vm.VM_FIX)
    hostname = seed.hostname_for(ctx.spec.vm_name)
    served = tls.served_fingerprint(
        ctx.host,
        connect=f"{ctx.address}:443",
        hostname=hostname,
        cafile=ctx.spec.run_dir / "ca" / "bundle.pem",
    )
    if isinstance(served, tls.Problem):
        return StageResult("probe", False, served.problem, served.fix)
    placed = tls.file_fingerprint(ctx.host, ctx.spec.run_dir / "ca" / "vm.pem")
    if isinstance(placed, tls.Problem):
        return StageResult("probe", False, placed.problem, placed.fix)
    if served != placed:
        return StageResult(
            "probe",
            False,
            f"served certificate fingerprint {served} does not match VM leaf {placed}",
            _PROBE_FIX,
        )
    return StageResult("probe", True, "VM serves the acceptance leaf certificate", "")


STAGES: Final[tuple[Stage, ...]] = (
    Stage("preconditions", preconditions, _kvm_fix),
    Stage("image", image.build, image.IMAGE_FIX),
    Stage("seed", seed.build, seed.SEED_FIX),
    Stage("services", _services_stage, services.SERVICE_FIX),
    Stage("boot", vm.boot, vm.VM_FIX),
    Stage("clone", vm.clone, vm.VM_FIX),
    Stage("provision", _first_provision, vm.VM_FIX),
    Stage("reboot", vm.reboot, vm.VM_FIX),
    Stage("site", _site_stage, services.SERVICE_FIX),
    Stage("provision", _second_provision, vm.VM_FIX, key="provision-2"),
    Stage("authorize", _authorize_stage, services.SERVICE_FIX),
    Stage("preflight", _preflight_stage, vm.VM_FIX),
    Stage("install", _install_stage, vm.VM_FIX),
    Stage("alerts", _alerts_stage, vm.VM_FIX),
    Stage("probe", _probe_stage, vm.VM_FIX),
    Stage("rehearse", rehearsal.rehearse, rehearsal.REHEARSAL_FIX),
    Stage("restore", rehearsal.restore, rehearsal.RESTORE_FIX),
    Stage("verify", rehearsal.verify, rehearsal.VERIFY_FIX),
    Stage("teardown", _teardown, _TEARDOWN_FIX),
)
STAGE_IDENTIFIERS: Final[tuple[str, ...]] = tuple(stage.identifier for stage in STAGES)
# The receiving-office stages the full restore shares, image through preflight.
_SHARED: Final = STAGES[
    STAGE_IDENTIFIERS.index("image") : STAGE_IDENTIFIERS.index("preflight") + 1
]
_SHARED_THROUGH_INSTALL: Final = STAGES[
    STAGE_IDENTIFIERS.index("image") : STAGE_IDENTIFIERS.index("install") + 1
]
FULL_RESTORE_STAGES: Final[tuple[Stage, ...]] = (
    STAGES[0],
    # Second, so a set the box cannot open boots nothing.
    Stage("set", fullrestore.select_set, fullrestore.SET_FIX),
    *_SHARED,
    Stage("passphrase", fullrestore.place_passphrase, fullrestore.FULL_RESTORE_FIX),
    Stage("apply", fullrestore.apply_fresh, fullrestore.FULL_RESTORE_FIX),
    Stage("snapshot", fullrestore.snapshot, fullrestore.FULL_RESTORE_FIX),
    Stage("restore", fullrestore.restore_target, fullrestore.FULL_RESTORE_FIX),
    Stage("counts", fullrestore.counts, fullrestore.FULL_RESTORE_FIX),
    Stage("store", fullrestore.store, fullrestore.FULL_RESTORE_FIX),
    Stage("decrypt", fullrestore.decrypt, fullrestore.FULL_RESTORE_FIX),
    Stage("reinstall", fullrestore.reinstall, fullrestore.FULL_RESTORE_FIX),
    Stage("apply", fullrestore.apply_again, fullrestore.FULL_RESTORE_FIX, key="apply-2"),
    Stage("health", fullrestore.health, fullrestore.FULL_RESTORE_FIX),
    Stage("preflight", _preflight_stage, vm.VM_FIX, key="preflight-2"),
    Stage("mode", fullrestore.mode, fullrestore.FULL_RESTORE_FIX),
    Stage("users", fullrestore.users, fullrestore.FULL_RESTORE_FIX),
    Stage("backup", fullrestore.backup, fullrestore.FULL_RESTORE_FIX),
    Stage("audit", fullrestore.audit, fullrestore.FULL_RESTORE_FIX),
    Stage("drill", fullrestore.drill, fullrestore.FULL_RESTORE_FIX),
    STAGES[-1],
)
FULL_RESTORE_IDENTIFIERS: Final[tuple[str, ...]] = tuple(
    stage.identifier for stage in FULL_RESTORE_STAGES
)

_STAGE_BY_IDENTIFIER: Final = {stage.identifier: stage for stage in STAGES}
COTENANT_BEFORE_STAGES: Final[tuple[Stage, ...]] = (
    _STAGE_BY_IDENTIFIER["preconditions"],
    _STAGE_BY_IDENTIFIER["image"],
    _STAGE_BY_IDENTIFIER["seed"],
    _STAGE_BY_IDENTIFIER["services"],
    _STAGE_BY_IDENTIFIER["boot"],
    _STAGE_BY_IDENTIFIER["clone"],
    Stage("refuse-data", cotenant.refuse_data, cotenant.REFUSAL_FIX),
    Stage("cotenant", cotenant.arrive, cotenant.COTENANT_FIX),
    Stage("provision", _before_first_provision, vm.VM_FIX),
    _STAGE_BY_IDENTIFIER["reboot"],
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-provision"),
    _STAGE_BY_IDENTIFIER["site"],
    Stage("provision", _before_second_provision, vm.VM_FIX, key="provision-2"),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-provision-2"),
    Stage("refuse-source", cotenant.refuse_source, cotenant.REFUSAL_FIX),
    _STAGE_BY_IDENTIFIER["authorize"],
    _STAGE_BY_IDENTIFIER["preflight"],
    _STAGE_BY_IDENTIFIER["install"],
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-install"),
    Stage("upgrade", cotenant.upgrade, cotenant.UPGRADE_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-upgrade"),
    Stage("uninstall", cotenant.uninstall, cotenant.UNINSTALL_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-uninstall"),
    Stage("purge", cotenant.purge, cotenant.UNINSTALL_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-purge"),
    _STAGE_BY_IDENTIFIER["teardown"],
)
COTENANT_BEFORE_IDENTIFIERS: Final[tuple[str, ...]] = tuple(
    stage.identifier for stage in COTENANT_BEFORE_STAGES
)
COTENANT_AFTER_STAGES: Final[tuple[Stage, ...]] = (
    _STAGE_BY_IDENTIFIER["preconditions"],
    _STAGE_BY_IDENTIFIER["image"],
    _STAGE_BY_IDENTIFIER["seed"],
    _STAGE_BY_IDENTIFIER["services"],
    _STAGE_BY_IDENTIFIER["boot"],
    _STAGE_BY_IDENTIFIER["clone"],
    _STAGE_BY_IDENTIFIER["provision"],
    _STAGE_BY_IDENTIFIER["reboot"],
    _STAGE_BY_IDENTIFIER["site"],
    _STAGE_BY_IDENTIFIER["provision-2"],
    _STAGE_BY_IDENTIFIER["authorize"],
    _STAGE_BY_IDENTIFIER["preflight"],
    _STAGE_BY_IDENTIFIER["install"],
    Stage("cotenant", cotenant.arrive, cotenant.COTENANT_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-arrival"),
    Stage("upgrade", cotenant.upgrade, cotenant.UPGRADE_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-upgrade"),
    Stage("uninstall", cotenant.uninstall, cotenant.UNINSTALL_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-uninstall"),
    Stage("purge", cotenant.purge, cotenant.UNINSTALL_FIX),
    Stage("intact", cotenant.intact, cotenant.INTACT_FIX, key="intact-purge"),
    _STAGE_BY_IDENTIFIER["teardown"],
)
COTENANT_AFTER_IDENTIFIERS: Final[tuple[str, ...]] = tuple(
    stage.identifier for stage in COTENANT_AFTER_STAGES
)

PAIR_BEFORE_STAGES: Final[tuple[Stage, ...]] = (
    _STAGE_BY_IDENTIFIER["preconditions"],
    Stage("select", pair.select, pair.SELECT_FIX),
    _STAGE_BY_IDENTIFIER["image"],
    _STAGE_BY_IDENTIFIER["seed"],
    _STAGE_BY_IDENTIFIER["services"],
    _STAGE_BY_IDENTIFIER["boot"],
    _STAGE_BY_IDENTIFIER["clone"],
    Stage("data-mount", pair.mount_data, pair.MOUNT_FIX),
    Stage("transcribe-prepare", pair.prepare, pair.PREPARE_FIX),
    Stage("transcribe-clone", pair.clone, pair.CLONE_FIX),
    Stage("transcribe-images", pair.images, pair.IMAGES_FIX),
    Stage("transcribe-install", pair.install, pair.INSTALL_FIX),
    Stage("transcribe-up", pair.up, pair.UP_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-arrival"),
    Stage("provision", pair.first_provision, vm.VM_FIX),
    # The move's --only provision needs every prerequisite converged, so the
    # site file and a full provision precede it, as GIDEON's refusal of an
    # --only step with a pending-input prerequisite tells the operator; that
    # provision meets the same store refusal and is read the same way.
    _STAGE_BY_IDENTIFIER["site"],
    Stage("provision", pair.first_provision, vm.VM_FIX, key="provision-site"),
    Stage("store-move", pair.store_move, pair.STORE_MOVE_FIX),
    Stage("provision-moved", pair.provision_after_move, vm.VM_FIX),
    _STAGE_BY_IDENTIFIER["reboot"],
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-provision"),
    Stage("provision", _before_second_provision, vm.VM_FIX, key="provision-2"),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-provision-2"),
    _STAGE_BY_IDENTIFIER["authorize"],
    _STAGE_BY_IDENTIFIER["preflight"],
    _STAGE_BY_IDENTIFIER["install"],
    Stage("push", pair.push, pair.PUSH_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-install"),
    Stage("measure", pair.measure, pair.MEASURE_FIX),
    Stage("upgrade", cotenant.upgrade, cotenant.UPGRADE_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-upgrade"),
    Stage("uninstall", pair.uninstall, cotenant.UNINSTALL_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-uninstall"),
    Stage("purge", pair.purge, cotenant.UNINSTALL_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-purge"),
    _STAGE_BY_IDENTIFIER["teardown"],
)
PAIR_BEFORE_IDENTIFIERS: Final[tuple[str, ...]] = tuple(
    stage.identifier for stage in PAIR_BEFORE_STAGES
)
PAIR_AFTER_STAGES: Final[tuple[Stage, ...]] = (
    _STAGE_BY_IDENTIFIER["preconditions"],
    Stage("select", pair.select, pair.SELECT_FIX),
    *_SHARED_THROUGH_INSTALL,
    Stage("push", pair.push, pair.PUSH_FIX),
    Stage("transcribe-prepare", pair.prepare, pair.PREPARE_FIX),
    Stage("transcribe-clone", pair.clone, pair.CLONE_FIX),
    Stage("transcribe-images", pair.images, pair.IMAGES_FIX),
    Stage("transcribe-install", pair.install, pair.INSTALL_FIX),
    Stage("transcribe-up", pair.up, pair.UP_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-arrival"),
    Stage("measure", pair.measure, pair.MEASURE_FIX),
    Stage("upgrade", cotenant.upgrade, cotenant.UPGRADE_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-upgrade"),
    Stage("uninstall", pair.uninstall, cotenant.UNINSTALL_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-uninstall"),
    Stage("purge", pair.purge, cotenant.UNINSTALL_FIX),
    Stage("health", pair.health, pair.HEALTH_FIX, key="health-purge"),
    _STAGE_BY_IDENTIFIER["teardown"],
)
PAIR_AFTER_IDENTIFIERS: Final[tuple[str, ...]] = tuple(
    stage.identifier for stage in PAIR_AFTER_STAGES
)


def form_stages(spec: RunSpec) -> tuple[Stage, ...]:
    """Return the stages for the selected acceptance form."""

    if spec.full_restore:
        return FULL_RESTORE_STAGES
    if spec.cotenant == "before":
        return COTENANT_BEFORE_STAGES
    if spec.cotenant == "after":
        return COTENANT_AFTER_STAGES
    if spec.pair == "before":
        return PAIR_BEFORE_STAGES
    if spec.pair == "after":
        return PAIR_AFTER_STAGES
    return STAGES


def run(
    spec: RunSpec,
    *,
    host: LstatHost,
    fetcher: Fetcher,
    checkout: Path,
    source: Path | None = None,
    site_path: Path,
    template_path: Path,
    sleep: Callable[[float], None] = time.sleep,
    sink_factory: SinkFactory | None = None,
    standin_factory: StandInFactory | None = None,
    stages: Sequence[Stage] = STAGES,
) -> int:
    """Run stages through the requested point, always cleaning up if allowed."""

    ctx = HarnessContext(
        host,
        fetcher,
        checkout,
        site_path,
        template_path,
        spec,
        source=source,
        sleep=sleep,
        sink_factory=sink_factory,
        standin_factory=standin_factory,
    )
    successful = True
    started = time.monotonic()
    until = spec.until
    try:
        for index, stage in enumerate(stages, start=1):
            if stage.identifier == "teardown":
                break
            ctx.stage_index = index
            try:
                result = stage.callable(ctx)
            except Exception as exc:  # noqa: BLE001  # the command boundary: a traceback is a bug
                fix = stage.fix
                result = StageResult(
                    stage.name, False, f"internal error: {type(exc).__name__}: {exc}",
                    fix() if callable(fix) else fix,
                )
            print_stage(result)
            if not result.ok:
                successful = False
                break
            if until == stage.identifier:
                break
        if successful and spec.hold_seconds is not None:
            result = hold.wait(ctx, spec.hold_seconds)
            print_stage(result)
            successful = result.ok
    finally:
        if spec.keep:
            cleanup = _teardown(ctx, remove_vm=False)
            if not cleanup.ok:
                print_stage(cleanup)
                successful = False
            if ctx.address is not None:
                print(f"VM {spec.vm_name} kept at {ctx.address}")
        else:
            teardown_result = _teardown(ctx)
            print_stage(teardown_result)
            successful = successful and teardown_result.ok
        print(f"elapsed: {round(time.monotonic() - started)} s")
        # The transcripts belong to whoever ran sudo, as the build tool's
        # record does; run directly by root there is nothing to restore. Only
        # the harness's own tree is re-owned — never recursively, so an --out
        # naming a directory the harness did not fill cannot be handed over.
        # The bytecode caches root left under the checkout go back the same way.
        owner = sudo_ids()
        if owner is not None:
            restore_ownership(host, spec.out, owner, checkout=checkout)
    return int(not successful)
