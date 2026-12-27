"""KVM, local registry, and GitHub Actions runner host services."""

import json
import os
import re
import shlex
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired
from typing import cast
from urllib.parse import urlsplit

from gideon.host.lock import HostLock
from gideon.host.report import command_detail
from gideon.host.steps import (
    LIBVIRT_BRIDGE_CIDR,
    CheckResult,
    Disposition,
    PasswdEntry,
    ProvisionContext,
    Step,
    StepFailure,
    apt_install,
    checksum_matches,
    owned_file_check,
    package_installed,
    passwd_entry,
    runnerdaemon,
    wget_argv,
)
from gideon.host.sysio import CompletedText, LstatHost

_IMAGE_DIR = Path("/var/lib/libvirt/images")
_LIBVIRT_NETWORK = "default"
_BRIDGE_CIDR = LIBVIRT_BRIDGE_CIDR
_REGISTRY_TAG = "gideon-registry"
REGISTRY_UNIT = Path("/etc/systemd/system/gideon-registry.service")
_RUNNER_UNIT_MODE = 0o644
_RUNNER_EXTRACT_PENDING = ".gideon-extract-pending"
_RUNNER_USER = "gh-runner"
_RUNNER_HOME = Path("/home/gh-runner")


@dataclass(frozen=True, slots=True)
class RunnerInstance:
    """One registered runner and the files owned by its installation."""

    name: str
    directory: Path
    labels: tuple[str, ...]

    def archive(self, version: str) -> Path:
        return self.directory / f"actions-runner-linux-x64-{version}.tar.gz"

    @property
    def manifest(self) -> Path:
        return self.directory / "bin/Runner.Listener.deps.json"

    @property
    def settings_file(self) -> Path:
        return self.directory / ".runner"

    @property
    def migrated_settings(self) -> Path:
        return self.directory / ".runner_migrated"

    @property
    def unit(self) -> str:
        return f"actions.runner.{_RUNNER_ORGANIZATION}.{self.name}.service"

    @property
    def unit_file(self) -> Path:
        return Path("/etc/systemd/system") / self.unit


RUNNER_INSTANCES = (
    RunnerInstance("gideon", Path("/opt/gh-runner"), ("self-hosted", "linux", "x64", "gpu", "dl385-gen11")),
    RunnerInstance("gideon-checks", Path("/opt/gh-runner-checks"), ("self-hosted", "linux", "x64", "checks")),
)
_RUNNER_TOKEN = Path("/etc/gideon/secrets/gh_runner_token")
RUNNER_SUDOERS = Path("/etc/sudoers.d/gideon-acceptance")
MASK_WRAPPER_PATH = Path("/usr/local/sbin/gideon-mask")
SMOKE_WRAPPER_PATH = Path("/usr/local/sbin/gideon-ci-smoke")
WRAPPER_MODE = 0o755
MASK_WRAPPER_PATHS = (
    "/etc/gideon",
    "/opt/gideon",
    "/run/gideon",
    "/data",
    "/var/log/journal",
    "/run/log/journal",
    "/run/docker.sock",
    "/var/run/docker.sock",
)
MASK_SETUP_FAILURE_CODE = 71
_RUNNER_SUDOERS_CANDIDATE = Path("/etc/sudoers.d/gideon-acceptance.candidate")
_RUNNER_PACKAGE = "python3-venv"
# The runner matches the ACTIONS_RUNNER_INPUT_ prefix case-insensitively and
# looks the remainder up verbatim as the argument name; the lower-case suffix
# is therefore the exact form.
_RUNNER_TOKEN_VARIABLE = "ACTIONS_RUNNER_INPUT_token"
_RUNNER_URL = "https://github.com/TNMD-FDO"  # The product's GitHub organization.
_RUNNER_ORGANIZATION = _RUNNER_URL.rsplit("/", 1)[-1]
_RUNNER_REPOSITORY = "GIDEON-dev"
SMOKE_CHECKOUT = RUNNER_INSTANCES[0].directory / "_work" / _RUNNER_REPOSITORY / _RUNNER_REPOSITORY
_KVM_FIX = "Install and repair the libvirt KVM prerequisites, then re-run provision."
_IMAGE_FIX = "Download the lock-pinned acceptance VM image, then re-run provision."
_REGISTRY_FIX = "Repair the provision-owned registry service, then re-run provision."
_RUNNER_FIX = (
    "Get a fresh registration token from the organization's Settings → Actions → "
    "Runners page; it lives for one hour. Place it in "
    "/etc/gideon/secrets/gh_runner_token, then re-run provision."
)
_RUNNER_WAIT_FIX = "Wait for the running job to finish, then re-run provision."
_RUNNER_PROCPS_FIX = "Install procps so job state can be checked, then re-run provision."
_RUNNER_FRESH_TOKEN_FIX = (
    "Place a fresh registration token (they expire after one hour) in "
    "/etc/gideon/secrets/gh_runner_token, then re-run provision."
)
_RUNNER_EXTRACT_FIX = (
    "Re-run provision to extract the lock-pinned GitHub runner; if the extraction fails, read "
    "the runner folder's entries gh-runner does not own, hand them back to gh-runner, then "
    "re-run provision."
)
_RUNNER_VERSION_FIX = "Install the lock-pinned GitHub runner, then re-run provision."
_RUNNER_REGISTER_FIX = "Register the GitHub runner, then re-run provision."
_RUNNER_REREGISTER_FIX = (
    "Re-register the runner with updates disabled, then re-run provision."
)
_RUNNER_SERVICE_FIX = "Repair and start the GitHub runner unit, then re-run provision."
_RUNNER_SUDOERS_FIX = (
    "Repair /etc/sudoers.d/gideon-acceptance, then re-run provision."
)
_MASK_WRAPPER_FIX = "Repair /usr/local/sbin/gideon-mask, then re-run provision."
_SMOKE_WRAPPER_FIX = "Repair /usr/local/sbin/gideon-ci-smoke, then re-run provision."
_RUNNER_CREATE_FIX = "Create the gh-runner system user, then re-run provision."
_RUNNER_USER_FIX = (
    "Repair gh-runner as a system user with a home directory, then re-run provision."
)
_RUNNER_GROUP_FIX = "Re-run provision to remove gh-runner from the docker group and refresh its services."
_RUNNER_PRIMARY_GROUP_FIX = "Give gh-runner its own primary group, then re-run provision."
_RUNNER_GROUP_READ_FIX = "Repair access to the system account and process group records, then re-run provision."
_RUNNER_PACKAGE_FIX = "Run apt-get install -y python3-venv, then re-run provision."
_RUNNER_DOWNLOAD_FIX = "Download the lock-pinned GitHub runner, then re-run provision."
_RUNNER_CHECKSUM_FIX = (
    "Re-download the lock-pinned GitHub runner, then re-run provision."
)
_RUNNER_REREGISTERED_ANNOUNCEMENT = (
    "The runner is registered with automatic updates disabled; from now on a new "
    "runner release arrives as the pin watch's host.gh_runner pull request — merge "
    "it, bring the checkout to the merged commit, and re-run host provision within "
    "30 days of the release."
)


_MASK_SETUP = rf"""fail() {{
    case "$1" in
        arguments) fix="run it with no argument, the command one word per line on stdin" ;;
        identity) fix="run it through sudo from the calling account, never as root" ;;
        command) fix="send the command one word per line on stdin" ;;
        *) fix="repair the mask prerequisites, then re-run" ;;
    esac
    printf "%s\n" "mask: setup failed at $1. Fix: $fix." >&2
    exit {MASK_SETUP_FAILURE_CODE}
}}

setup() {{
    step=$1
    shift
    if "$@" >/dev/null 2>&1; then
        return 0
    fi
    fail "$step"
}}

"""

_MASK_READ_STAGE = "set -u\n\n" + _MASK_SETUP + r"""set --
# sh may export its own PWD even when started under env -i.
unset PWD
while IFS= read -r word || [ -n "$word" ]; do
    set -- "$@" "$word"
done
[ "$#" -gt 0 ] || fail command
exec "$@" </dev/null
"""

_MASK_INNER_STAGE = "set -u\n\n" + _MASK_SETUP + r"""uid=$1
gid=$2
groups=$3
home=$4
name=$5
read_stage=$6
shift 6

setup rprivate mount --make-rprivate /
for path do
    if [ -d "$path" ]; then
        setup "$path" mount -t tmpfs -o ro tmpfs "$path"
    elif [ -e "$path" ]; then
        setup "$path" mount --bind /dev/null "$path"
    fi
done
setup loopback ip link set lo up

set -- setpriv --reuid "$uid" --regid "$gid" --groups "$groups" \
    --no-new-privs env -i "HOME=$home" \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    "USER=$name" "LOGNAME=$name" LANG=C.UTF-8
setup drop "$@" true
exec "$@" sh -c "$read_stage" mask
"""


def mask_wrapper_text(paths: Sequence[str] = MASK_WRAPPER_PATHS) -> str:
    """The fixed root stages and the dropped-user reader for a masked command."""

    return (
        "#!/bin/sh\n"
        "# Owned by gideon host provision, which rewrites it at every run: an edit does not survive.\n"
        "set -u\n\n"
        f"inner={shlex.quote(_MASK_INNER_STAGE)}\n"
        f"read_stage={shlex.quote(_MASK_READ_STAGE)}\n\n"
        + _MASK_SETUP
        + r"""[ "$#" -eq 0 ] || fail arguments
uid=${SUDO_UID-}
gid=${SUDO_GID-}
case "$uid" in ""|*[!0-9]*) fail identity ;; esac
case "$gid" in ""|*[!0-9]*) fail identity ;; esac
[ "$uid" -ne 0 ] 2>/dev/null || fail identity
group_ids=$(id -G "$uid" 2>/dev/null) || fail identity
groups=
for group in $group_ids; do
    case "$group" in ""|*[!0-9]*) fail identity ;; esac
    groups=$groups${groups:+,}$group
done
[ -n "$groups" ] || fail identity
account=$(getent passwd "$uid" 2>/dev/null) || fail identity
IFS=: read -r name password account_uid account_gid gecos home login <<EOF
$account
EOF
[ "$?" -eq 0 ] || fail identity
[ "$account_uid" = "$uid" ] && [ -n "$name" ] && [ -n "$home" ] || fail identity
setup namespace unshare --mount --net -- true
exec unshare --mount --net -- sh -c "$inner" mask \
"""
        + '    "$uid" "$gid" "$groups" "$home" "$name" "$read_stage"'
        + "".join(f" {shlex.quote(path)}" for path in paths)
        + "\n"
    )


def smoke_wrapper_text(checkout: Path = SMOKE_CHECKOUT) -> str:
    """Bind the sibling program to the box runner's checkout."""

    source = Path(__file__).resolve().parent.parent / "siblingtree.py"
    try:
        program = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise StepFailure(
            f"cannot read the release's sibling wrapper source {source}",
            "Restore the sibling wrapper source in the release checkout, then re-run provision.",
        ) from exc
    return (
        "#!/usr/bin/python3 -I\n"
        "# Owned by gideon host provision, which rewrites it at every run: an edit does not survive.\n"
        f"{program.rstrip()}\n"
        f'raise SystemExit(main("smoke", sys.argv[1:], push_checkout=Path({str(checkout)!r})))\n'
    )


def _runner_wrappers() -> tuple[tuple[Path, str, str], ...]:
    return (
        (MASK_WRAPPER_PATH, mask_wrapper_text(), _MASK_WRAPPER_FIX),
        (SMOKE_WRAPPER_PATH, smoke_wrapper_text(), _SMOKE_WRAPPER_FIX),
    )


def _runner_settings_fix(instance: RunnerInstance) -> str:
    return (
        f"Run {instance.directory / 'config.sh'} remove --local as gh-runner, place a fresh "
        "registration token, then re-run provision."
    )


def _runner_manifest_fix(instance: RunnerInstance) -> str:
    return (
        f"Inspect {instance.manifest} and run "
        f"{instance.directory / 'bin/Runner.Listener'} --version, then re-run provision."
    )


def _runner_dir_fix(instance: RunnerInstance) -> str:
    return f"Create {instance.directory} for gh-runner, then re-run provision."


def _runner_ownership_fix(instance: RunnerInstance) -> str:
    return f"Set {instance.directory} ownership to gh-runner, then re-run provision."


# qemu-system-x86, not the qemu-kvm virtual package: dpkg-query only sees real
# packages, and a virtual name would never read as installed. The last three are
# the acceptance harness's tools (virt-customize/virt-resize, guestfish,
# cloud-localds), part of the build box's target state.
_KVM_PACKAGES = (
    "qemu-system-x86",
    "libvirt-daemon-system",
    "guestfs-tools",
    "libguestfs-tools",
    "cloud-image-utils",
)


def acceptance_image_path(lock: HostLock) -> Path:
    """Return the local path for the lock-pinned acceptance image."""

    name = Path(urlsplit(lock.acceptance_vm_image.url).path).name
    return _IMAGE_DIR / name


def _network_state(context: ProvisionContext) -> tuple[bool, bool] | None:
    result = context.host.run(["virsh", "net-info", _LIBVIRT_NETWORK])
    if result.returncode != 0:
        return None
    active = False
    autostart = False
    for line in result.stdout.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "Active":
            active = value.strip().lower() == "yes"
        elif key.strip() == "Autostart":
            autostart = value.strip().lower() == "yes"
    return active, autostart


class KvmStep(Step):
    """Converge libvirt's default network and the pinned VM image."""

    name = "kvm"
    summary = "install libvirt and verify the pinned acceptance VM image"
    build_box_only = True

    def check(self, context: ProvisionContext) -> CheckResult:
        for package in _KVM_PACKAGES:
            if not package_installed(context, package):
                return CheckResult(Disposition.DRIFT, f"{package} is not installed", _KVM_FIX)
        enabled = context.host.run(["systemctl", "is-enabled", "libvirtd"])
        active = context.host.run(["systemctl", "is-active", "libvirtd"])
        if enabled.returncode != 0 or active.returncode != 0:
            return CheckResult(Disposition.DRIFT, "libvirtd is not enabled and active", _KVM_FIX)
        network = _network_state(context)
        if network is None or network != (True, True):
            return CheckResult(Disposition.DRIFT, "libvirt default network is not active and autostarted", _KVM_FIX)
        image = acceptance_image_path(context.lock)
        if not context.host.exists(image):
            return CheckResult(Disposition.DRIFT, f"{image} is missing", _IMAGE_FIX)
        if not checksum_matches(context, str(image), context.lock.acceptance_vm_image.sha256):
            return CheckResult(Disposition.DRIFT, f"{image} has a checksum mismatch", _IMAGE_FIX)
        return CheckResult(Disposition.CONVERGED, "KVM and the acceptance VM image are current", "")

    def apply(self, context: ProvisionContext) -> None:
        missing = [
            package
            for package in _KVM_PACKAGES
            if not package_installed(context, package)
        ]
        if missing:
            apt_install(context, missing)
        context.host.run(["systemctl", "enable", "--now", "libvirtd"], check=True)
        network = _network_state(context)
        if network is None:
            # An undefined default network is re-created from libvirt's own
            # shipped definition, then inspected again.
            context.host.run(
                ["virsh", "net-define", "/usr/share/libvirt/networks/default.xml"],
                check=True,
            )
            network = _network_state(context)
        if network is None:
            raise RuntimeError("cannot inspect the libvirt default network")
        if not network[0]:
            context.host.run(["virsh", "net-start", _LIBVIRT_NETWORK], check=True)
        if not network[1]:
            context.host.run(["virsh", "net-autostart", _LIBVIRT_NETWORK], check=True)

        image = acceptance_image_path(context.lock)
        if not context.host.exists(image) or not checksum_matches(
            context, str(image), context.lock.acceptance_vm_image.sha256
        ):
            context.host.unlink(image, missing_ok=True)
            context.host.mkdir(_IMAGE_DIR, mode=0o755, parents=True, exist_ok=True)
            context.host.run(
                wget_argv(context, str(image), context.lock.acceptance_vm_image.url),
                check=True,
            )
            if not checksum_matches(context, str(image), context.lock.acceptance_vm_image.sha256):
                raise RuntimeError("acceptance VM image checksum mismatch after download")


def _registry_unit_text(image: str) -> str:
    return (
        "[Unit]\n"
        "Description=GIDEON local container registry\n"
        "After=docker.service\n"
        "Requires=docker.service\n\n"
        "[Service]\n"
        "Restart=always\n"
        # rm -f the leftover container first: a named docker run cannot start
        # over a previous instance, and Restart=always would crash-loop on it.
        "ExecStartPre=-/usr/bin/docker rm -f gideon-registry\n"
        f"ExecStart=/usr/bin/docker run --rm --name gideon-registry --publish 127.0.0.1:5000:5000 --publish 192.168.122.1:5000:5000 --volume /data/registry:/var/lib/registry {image}\n"
        "ExecStop=/usr/bin/docker stop --time 10 gideon-registry\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _registry_rule(context: ProvisionContext) -> bool:
    # ufw show added lists configured rules even while ufw is inactive
    # (status numbered prints nothing then); activation belongs to the
    # firewall step, this step only owns its rule's presence.
    result = context.host.run(["ufw", "show", "added"])
    if result.returncode != 0:
        return False
    return any(
        "port 5000" in line and _BRIDGE_CIDR in line and _REGISTRY_TAG in line
        for line in result.stdout.splitlines()
    )


class RegistryStep(Step):
    """Run the pinned registry on localhost and libvirt's bridge address."""

    name = "registry"
    summary = "run the pinned local registry on the libvirt bridge"
    build_box_only = True
    requires = ("docker-engine", "disk-layout", "kvm")

    def check(self, context: ProvisionContext) -> CheckResult:
        expected = _registry_unit_text(context.lock.registry_image)
        if not context.host.exists(REGISTRY_UNIT):
            return CheckResult(Disposition.DRIFT, f"{REGISTRY_UNIT} is missing", _REGISTRY_FIX)
        try:
            current = context.host.read_text(REGISTRY_UNIT)
        except (OSError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot read {REGISTRY_UNIT}: {exc}", _REGISTRY_FIX)
        if current != expected:
            return CheckResult(Disposition.DRIFT, f"{REGISTRY_UNIT} differs from the pinned registry", _REGISTRY_FIX)
        enabled = context.host.run(["systemctl", "is-enabled", "gideon-registry"])
        active = context.host.run(["systemctl", "is-active", "gideon-registry"])
        if enabled.returncode != 0 or active.returncode != 0:
            return CheckResult(Disposition.DRIFT, "gideon-registry is not enabled and active", _REGISTRY_FIX)
        if not _registry_rule(context):
            return CheckResult(Disposition.DRIFT, "the gideon-registry bridge firewall rule is missing", _REGISTRY_FIX)
        return CheckResult(Disposition.CONVERGED, "gideon-registry is current and active", "")

    def apply(self, context: ProvisionContext) -> None:
        image = context.lock.registry_image
        context.host.run(["docker", "pull", image], check=True)
        if not _registry_rule(context):
            context.host.run(
                [
                    "ufw",
                    "allow",
                    "proto",
                    "tcp",
                    "from",
                    _BRIDGE_CIDR,
                    "to",
                    "any",
                    "port",
                    "5000",
                    "comment",
                    _REGISTRY_TAG,
                ],
                check=True,
            )
        expected = _registry_unit_text(image)
        changed = True
        if context.host.exists(REGISTRY_UNIT):
            try:
                changed = context.host.read_text(REGISTRY_UNIT) != expected
            except (OSError, UnicodeError):
                changed = True
        context.host.write_text(REGISTRY_UNIT, expected)
        if changed:
            context.host.run(["systemctl", "daemon-reload"], check=True)
            if context.host.exists(REGISTRY_UNIT):
                context.host.run(["systemctl", "restart", "gideon-registry"], check=True)
        context.host.run(["systemctl", "enable", "--now", "gideon-registry"], check=True)


def _docker_group(context: ProvisionContext) -> tuple[int, list[str]] | None:
    try:
        result = context.host.run(["getent", "group", "docker"])
    except (OSError, UnicodeError) as exc:
        raise StepFailure("cannot read docker group with getent", _RUNNER_GROUP_READ_FIX) from exc
    if result.returncode == 2:
        return None
    if result.returncode != 0:
        raise StepFailure(f"cannot read docker group (getent exited {result.returncode})", _RUNNER_GROUP_READ_FIX)
    try:
        name, _, gid, members = result.stdout.rstrip("\n").split(":")
        if name != "docker" or not gid.isdecimal():
            raise ValueError
        return int(gid), members.split(",")
    except ValueError as exc:
        raise StepFailure("cannot read docker group record", _RUNNER_GROUP_READ_FIX) from exc


def _runner_in_docker_group(context: ProvisionContext) -> bool:
    group = _docker_group(context)
    return group is not None and _RUNNER_USER in group[1]


def _runner_docker_group_id(context: ProvisionContext) -> int | None:
    group = _docker_group(context)
    return group[0] if group is not None else None


def _runner_account_group(context: ProvisionContext, account: PasswdEntry) -> int | None:
    if not 0 < account.uid < 1000 or not account.home:
        raise StepFailure("gh-runner is not a system user with a home", _RUNNER_USER_FIX)
    docker_gid = _runner_docker_group_id(context)
    if account.gid == docker_gid:
        raise StepFailure("gh-runner has the docker group as its primary group", _RUNNER_PRIMARY_GROUP_FIX)
    return docker_gid


def _runner_unit_text(instance: RunnerInstance) -> str:
    return f"""[Unit]
Description=GitHub Actions Runner ({_RUNNER_ORGANIZATION}.{instance.name})
After=network-online.target

[Service]
ExecStart={instance.directory}/runsvc.sh
User={_RUNNER_USER}
WorkingDirectory={instance.directory}
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=5min

[Install]
WantedBy=multi-user.target
"""


def _runner_unit_check(context: ProvisionContext, instance: RunnerInstance) -> CheckResult | None:
    return owned_file_check(
        context.host, instance.unit_file, _runner_unit_text(instance), _RUNNER_UNIT_MODE,
        "Re-run provision to repair the GitHub runner unit.", kind="unit",
    )


def _runner_unit_installed(context: ProvisionContext, instance: RunnerInstance) -> bool:
    try:
        return context.host.read_text(instance.unit_file) == _runner_unit_text(instance)
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"cannot read {instance.unit_file}", _RUNNER_SERVICE_FIX) from exc


def _runner_reload_owed(context: ProvisionContext, instance: RunnerInstance) -> bool:
    result = _runner_command(
        context, ["systemctl", "show", "-p", "NeedDaemonReload", "--value", instance.unit], _RUNNER_SERVICE_FIX,
    )
    answer = result.stdout.strip()
    if answer not in ("yes", "no"):
        raise StepFailure(f"cannot read NeedDaemonReload for {instance.unit}", _RUNNER_SERVICE_FIX)
    return answer == "yes"


def _runner_enabled(context: ProvisionContext, instance: RunnerInstance) -> bool:
    result = _runner_command(
        context, ["systemctl", "is-enabled", instance.unit], _RUNNER_SERVICE_FIX, allowed=(0, 1),
    )
    return result.returncode == 0


def _runner_active(context: ProvisionContext, instance: RunnerInstance) -> bool:
    result = _runner_command(
        context, ["systemctl", "is-active", instance.unit], _RUNNER_SERVICE_FIX, allowed=(0, 3),
    )
    return result.returncode == 0


@dataclass(frozen=True)
class _UnitProcess:
    state: str
    pid: int

    @property
    def stopped(self) -> bool:
        return self.state in ("inactive", "failed") and self.pid == 0


def _runner_command(
    context: ProvisionContext, argv: list[str], fix: str, *,
    timeout: float | None = None, allowed: tuple[int, ...] = (0,),
) -> CompletedText:
    try:
        result = context.host.run(argv, timeout=timeout)
    except TimeoutExpired as exc:
        raise StepFailure(f"{' '.join(argv)} exceeded its deadline", fix) from exc
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"{' '.join(argv)} could not run", fix) from exc
    if result.returncode not in allowed:
        raise StepFailure(f"{' '.join(argv)} exited {result.returncode}", fix)
    return result


def _unit_process(context: ProvisionContext, unit: str, *, timeout: float | None = None) -> _UnitProcess:
    result = _runner_command(
        context, ["systemctl", "show", "-p", "ActiveState,MainPID", unit],
        _RUNNER_GROUP_READ_FIX, timeout=timeout,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    try:
        pid = int(fields["MainPID"])
        state = fields["ActiveState"]
        if pid < 0 or not state or (state == "active" and not pid):
            raise ValueError
    except (KeyError, ValueError) as exc:
        raise StepFailure(f"cannot read {unit} main process", _RUNNER_GROUP_READ_FIX) from exc
    return _UnitProcess(state, pid)


def _process_holds_group(context: ProvisionContext, unit: str, pid: int, docker_gid: int) -> bool:
    if not pid:
        return False
    path = f"/proc/{pid}/status"
    try:
        contents = context.host.read_text(path)
        groups = next(line.split()[1:] for line in contents.splitlines() if line.startswith("Groups:"))
        if any(not group.isdecimal() for group in groups):
            raise ValueError
        return docker_gid in {int(group) for group in groups}
    except (OSError, UnicodeError, StopIteration, ValueError) as exc:
        raise StepFailure(f"cannot read {unit} main process groups in {path}", _RUNNER_GROUP_READ_FIX) from exc


def _user_manager(account: PasswdEntry) -> str:
    return f"user@{account.uid}.service"


def _runner_group_holders(
    context: ProvisionContext, account: PasswdEntry, docker_gid: int | None,
) -> list[tuple[str, str]]:
    """The account's membership and every runner unit still holding the group.

    A running unit can hold the group even after its file disappears.
    """
    if docker_gid is None:
        return []
    holders = []
    if _runner_in_docker_group(context):
        holders.append(("account", "gh-runner is in the docker group"))
    for unit in [instance.unit for instance in RUNNER_INSTANCES] + [_user_manager(account)]:
        process = _unit_process(context, unit)
        if _process_holds_group(context, unit, process.pid, docker_gid):
            holders.append((unit, f"{unit} main process holds the docker group"))
    return holders


def _runner_group_findings(
    context: ProvisionContext, holders: Sequence[tuple[str, str]],
) -> list[tuple[str, CheckResult]]:
    if not holders:
        return []
    for instance in RUNNER_INSTANCES:
        busy = _runner_busy(context, instance)
        if isinstance(busy, CheckResult):
            return [
                (name, CheckResult(busy.disposition, f"{detail}; {busy.detail}", busy.fix))
                for name, detail in holders
            ]
        if busy:
            return [
                (name, CheckResult(Disposition.PENDING_INPUT, f"{detail}; a job is running on {instance.name}", _RUNNER_WAIT_FIX))
                for name, detail in holders
            ]
    return [(name, CheckResult(Disposition.DRIFT, detail, _RUNNER_GROUP_FIX)) for name, detail in holders]


def _restart_runner_manager(
    context: ProvisionContext, account: PasswdEntry, docker_gid: int, process: _UnitProcess, *,
    clock: Callable[[], float], sleep: Callable[[float], None],
) -> None:
    unit = _user_manager(account)
    fix = f"Repair {unit}, then re-run provision."
    previous_daemon = runnerdaemon.daemon_main_pid(context, account)
    deadline = clock() + runnerdaemon.START_TIMEOUT

    def remaining() -> float:
        budget = deadline - clock()
        if budget <= 0:
            raise StepFailure(f"{unit} did not become ready before its deadline", fix)
        return budget

    _runner_command(context, ["systemctl", "--no-block", "restart", unit], fix, timeout=remaining())
    while True:
        current = _unit_process(context, unit, timeout=remaining())
        budget = remaining()
        if current.state == "active" and current.pid != process.pid:
            if _process_holds_group(context, unit, current.pid, docker_gid):
                raise StepFailure(f"{unit} new main process still holds the docker group", _RUNNER_GROUP_FIX)
            remaining()
            runnerdaemon.wait_for_daemon(context, account, previous_daemon, deadline=deadline, clock=clock, sleep=sleep)
            return
        sleep(min(runnerdaemon.POLL_INTERVAL, budget))


def _runner_cutover(
    context: ProvisionContext, account: PasswdEntry, *,
    clock: Callable[[], float], sleep: Callable[[float], None],
) -> None:
    docker_gid = _runner_account_group(context, account)
    if docker_gid is None or not _runner_group_holders(context, account, docker_gid):
        return
    for instance in RUNNER_INSTANCES:
        _refuse_when_busy(context, instance)
    restart = [
        instance for instance in RUNNER_INSTANCES
        if _runner_unit_installed(context, instance)
        and _runner_enabled(context, instance)
        and not _runner_reload_owed(context, instance)
        and _runner_directory(context, instance) is not None
        and not context.host.exists(instance.directory / _RUNNER_EXTRACT_PENDING)
    ]
    # Even a missing or changed file can leave a running process holding the group.
    for instance in RUNNER_INSTANCES:
        if not _unit_process(context, instance.unit).stopped:
            _refuse_when_busy(context, instance)
            _runner_command(context, ["systemctl", "stop", instance.unit], _RUNNER_SERVICE_FIX)
        if not _unit_process(context, instance.unit).stopped:
            raise StepFailure(f"{instance.unit} did not stop", _RUNNER_SERVICE_FIX)
    for instance in RUNNER_INSTANCES:
        _refuse_when_busy(context, instance)
    if _runner_in_docker_group(context):
        _runner_command(context, ["gpasswd", "-d", _RUNNER_USER, "docker"], _RUNNER_GROUP_FIX)
        if _runner_in_docker_group(context):
            raise StepFailure("gh-runner is still in the docker group", _RUNNER_GROUP_FIX)
    manager = _user_manager(account)
    process = _unit_process(context, manager)
    if _process_holds_group(context, manager, process.pid, docker_gid):
        _restart_runner_manager(context, account, docker_gid, process, clock=clock, sleep=sleep)
    for instance in restart:
        _refresh_service_wrapper(context, instance)
        if _unit_process(context, instance.unit).state != "active":
            _runner_command(context, ["systemctl", "start", instance.unit], _RUNNER_SERVICE_FIX)
        current = _unit_process(context, instance.unit)
        if current.state != "active":
            raise StepFailure(f"{instance.unit} did not start", _RUNNER_SERVICE_FIX)
        if _process_holds_group(context, instance.unit, current.pid, docker_gid):
            raise StepFailure(f"{instance.unit} main process still holds the docker group", _RUNNER_GROUP_FIX)


def _runner_entry(context: ProvisionContext, path: Path, fix: str) -> os.stat_result | None:
    try:
        return cast(LstatHost, context.host).lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StepFailure(f"cannot inspect {path}", fix) from exc


def _runner_directory(context: ProvisionContext, instance: RunnerInstance) -> os.stat_result | None:
    path = instance.directory
    details = _runner_entry(context, path, _runner_dir_fix(instance))
    if details is not None and not stat.S_ISDIR(details.st_mode):
        raise StepFailure(f"{path} is not a directory", _runner_dir_fix(instance))
    return details


def _runner_archive_matches(context: ProvisionContext, archive: Path) -> bool:
    """Only a successful checksum read can justify replacing an existing archive."""

    result = _runner_command(context, ["sha256sum", str(archive)], _RUNNER_CHECKSUM_FIX)
    fields = result.stdout.split(maxsplit=1)
    if len(fields) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
        raise StepFailure(f"cannot read the checksum of {archive}", _RUNNER_CHECKSUM_FIX)
    return fields[0].lower() == context.lock.gh_runner.sha256.lower()


def _runner_extracted(context: ProvisionContext, instance: RunnerInstance) -> bool:
    """The release's entry point and the unit's wrapper source are both in place."""

    return all(context.host.exists(instance.directory / name) for name in ("config.sh", "bin/runsvc.sh"))


def _runner_ready(context: ProvisionContext, instance: RunnerInstance, uid: int, gid: int) -> CheckResult | None:
    try:
        details = _runner_directory(context, instance)
        if details is None:
            return CheckResult(Disposition.DRIFT, f"{instance.directory} is missing", _runner_dir_fix(instance))
        if details.st_uid != uid or details.st_gid != gid:
            return CheckResult(
                Disposition.DRIFT, f"{instance.directory} is not owned by gh-runner", _runner_ownership_fix(instance),
            )
        archive = instance.archive(context.lock.gh_runner.version)
        if not context.host.exists(archive):
            return CheckResult(Disposition.DRIFT, f"{archive} is missing", _RUNNER_DOWNLOAD_FIX)
        if not _runner_archive_matches(context, archive):
            return CheckResult(Disposition.DRIFT, f"{archive} has a checksum mismatch", _RUNNER_CHECKSUM_FIX)
    except StepFailure as exc:
        return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
    if not _runner_extracted(context, instance):
        return CheckResult(Disposition.DRIFT, f"{instance.directory} runner release is not extracted", _RUNNER_EXTRACT_FIX)
    if context.host.exists(instance.directory / _RUNNER_EXTRACT_PENDING):
        return CheckResult(Disposition.DRIFT, "the runner release's extraction did not finish", _RUNNER_EXTRACT_FIX)
    return None


def _runner_token(context: ProvisionContext) -> str | None | CheckResult:
    """The registration token on disk: None when absent or empty."""

    if not context.host.exists(_RUNNER_TOKEN):
        return None
    try:
        token = context.host.read_text(_RUNNER_TOKEN).strip()
    except (OSError, UnicodeError) as exc:
        return CheckResult(Disposition.UNFIXABLE, f"cannot read {_RUNNER_TOKEN}: {exc}", _RUNNER_FIX)
    return token or None


def _runner_busy(context: ProvisionContext, instance: RunnerInstance) -> bool | CheckResult:
    """Whether this instance's worker process is running under gh-runner."""

    pattern = rf"^{re.escape(str(instance.directory / 'bin/Runner.Worker'))}( |$)"
    result = context.host.run(["pgrep", "-u", _RUNNER_USER, "-f", pattern])
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return CheckResult(
        Disposition.UNFIXABLE, "cannot tell whether a job is running", _RUNNER_PROCPS_FIX
    )


def _runner_installed_version(context: ProvisionContext, instance: RunnerInstance) -> str | CheckResult:
    """The installed listener's version, from the .NET dependency manifest it ships.

    The manifest names the assembly ``Runner.Listener/<version>`` under its
    targets; reading it is a file read, never an execution of the runner.
    """

    if not context.host.exists(instance.manifest):
        return CheckResult(
            Disposition.DRIFT, f"{instance.manifest} is missing", _RUNNER_EXTRACT_FIX
        )
    try:
        document = json.loads(context.host.read_text(instance.manifest))
    except (OSError, UnicodeError, ValueError) as exc:
        return CheckResult(
            Disposition.UNFIXABLE, f"cannot read {instance.manifest}: {exc}", _runner_manifest_fix(instance)
        )
    targets = document.get("targets") if isinstance(document, dict) else None
    for target in (targets.values() if isinstance(targets, dict) else ()):
        if not isinstance(target, dict):
            continue
        for name in target:
            if isinstance(name, str) and name.startswith("Runner.Listener/"):
                version = name.removeprefix("Runner.Listener/")
                if version:
                    return version
    return CheckResult(
        Disposition.UNFIXABLE,
        f"{instance.manifest} names no Runner.Listener version",
        _runner_manifest_fix(instance),
    )


def _runner_settings(context: ProvisionContext, instance: RunnerInstance) -> list[dict[str, object]] | CheckResult:
    """Every runner settings file present, parsed (the runner writes a UTF-8 BOM)."""

    settings: list[dict[str, object]] = []
    for path in (instance.settings_file, instance.migrated_settings):
        if not context.host.exists(path):
            continue
        try:
            document = json.loads(context.host.read_text(path).removeprefix("\ufeff"))
        except (OSError, UnicodeError, ValueError) as exc:
            return CheckResult(
                Disposition.UNFIXABLE, f"{path} is not valid runner settings JSON: {exc}", _runner_settings_fix(instance)
            )
        if not isinstance(document, dict):
            return CheckResult(
                Disposition.UNFIXABLE, f"{path} is not a runner settings object", _runner_settings_fix(instance)
            )
        settings.append(document)
    return settings


def _runner_updates_disabled(context: ProvisionContext, instance: RunnerInstance) -> bool | CheckResult:
    """True iff every settings file present carries the flag --disableupdate writes.

    RunnerSettings.DisableUpdate is omitted when false, so an absent key means
    updates are on.
    """

    settings = _runner_settings(context, instance)
    if isinstance(settings, CheckResult):
        return settings
    return bool(settings) and all(document.get("disableUpdate") is True for document in settings)


def _runner_release_stale(context: ProvisionContext, instance: RunnerInstance) -> bool:
    """Whether the extracted release is missing or is not the pinned version."""

    if context.host.exists(instance.directory / _RUNNER_EXTRACT_PENDING):
        return True
    if not _runner_extracted(context, instance):
        return True
    version = _runner_installed_version(context, instance)
    if isinstance(version, CheckResult):
        if version.disposition is Disposition.UNFIXABLE:
            raise StepFailure(version.detail, version.fix)
        return True
    return version != context.lock.gh_runner.version


def _refuse_when_busy(context: ProvisionContext, instance: RunnerInstance) -> None:
    """Never stop a runner with a job in flight."""

    busy = _runner_busy(context, instance)
    if isinstance(busy, CheckResult):
        raise StepFailure(busy.detail, busy.fix)
    if busy:
        raise StepFailure(f"a job is running on {instance.name}", _RUNNER_WAIT_FIX)


def _run_as_runner(context: ProvisionContext, instance: RunnerInstance, argv: list[str], fix: str) -> None:
    """Run the account's command without exposing its arguments or output on failure."""

    try:
        result = context.host.run(["runuser", "-u", _RUNNER_USER, "--", *argv], cwd=instance.directory)
    except TimeoutExpired as exc:
        raise StepFailure(f"{argv[0]} exceeded its deadline on {instance.name}", fix) from exc
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"cannot run {argv[0]} as {_RUNNER_USER} on {instance.name}", fix) from exc
    if result.returncode != 0:
        raise StepFailure(f"{argv[0]} on {instance.name} exited {result.returncode}", fix)


def _ensure_runner_directory(context: ProvisionContext, instance: RunnerInstance, account: PasswdEntry) -> None:
    path = instance.directory
    details = _runner_directory(context, instance)
    if details is None:
        try:
            context.host.mkdir(path, mode=0o755)
        except OSError as exc:
            raise StepFailure(f"cannot create {path}", _runner_dir_fix(instance)) from exc
    elif details.st_uid == account.uid and details.st_gid == account.gid:
        return
    try:
        context.host.chown(path, account.uid, account.gid)
    except OSError as exc:
        raise StepFailure(f"cannot hand {path} to {_RUNNER_USER}", _runner_ownership_fix(instance)) from exc


def _wrapper_mode(context: ProvisionContext, instance: RunnerInstance) -> int | None:
    details = _runner_entry(context, instance.directory / "runsvc.sh", _RUNNER_SERVICE_FIX)
    return details.st_mode if details is not None else None


def _wrapper_matches(context: ProvisionContext, instance: RunnerInstance) -> bool:
    try:
        incoming = context.host.read_text(instance.directory / "bin/runsvc.sh")
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"cannot read {instance.directory}/bin/runsvc.sh", _RUNNER_EXTRACT_FIX) from exc
    try:
        current = context.host.read_text(instance.directory / "runsvc.sh")
    except UnicodeError:
        return False
    except OSError as exc:
        raise StepFailure(f"cannot read {instance.directory}/runsvc.sh", _RUNNER_SERVICE_FIX) from exc
    return current == incoming


def _refresh_service_wrapper(context: ProvisionContext, instance: RunnerInstance) -> None:
    """Repair the unit's executable as its account, replacing links before copying."""

    mode = _wrapper_mode(context, instance)
    if mode is not None and not stat.S_ISREG(mode):
        _run_as_runner(context, instance, ["rm", "-f", "--", "runsvc.sh"], _RUNNER_SERVICE_FIX)
        mode = None
    if mode is None or not _wrapper_matches(context, instance):
        _run_as_runner(context, instance, ["cp", "--", "bin/runsvc.sh", "runsvc.sh"], _RUNNER_SERVICE_FIX)
        mode = _wrapper_mode(context, instance)
    if mode is None or not stat.S_ISREG(mode):
        raise StepFailure(f"{instance.directory}/runsvc.sh is not a regular file", _RUNNER_SERVICE_FIX)
    if stat.S_IMODE(mode) != 0o755:
        _run_as_runner(context, instance, ["chmod", "0755", "--", "runsvc.sh"], _RUNNER_SERVICE_FIX)


def _remove_superseded_archives(context: ProvisionContext, instance: RunnerInstance, archive: Path) -> None:
    try:
        names = context.host.listdir(instance.directory)
    except OSError as exc:
        raise StepFailure(f"cannot list {instance.directory}", _RUNNER_EXTRACT_FIX) from exc
    superseded = sorted(
        name for name in names
        if name.startswith("actions-runner-linux-x64-") and name.endswith(".tar.gz") and name != archive.name
    )
    if superseded:
        _run_as_runner(context, instance, ["rm", "-f", "--", *superseded], _RUNNER_EXTRACT_FIX)


def _take_down_runner(context: ProvisionContext, instance: RunnerInstance) -> None:
    _refuse_when_busy(context, instance)
    if not _unit_process(context, instance.unit).stopped:
        _runner_command(context, ["systemctl", "stop", instance.unit], _RUNNER_SERVICE_FIX)
        if not _unit_process(context, instance.unit).stopped:
            raise StepFailure(f"{instance.unit} did not stop", _RUNNER_SERVICE_FIX)
    if context.host.exists(instance.unit_file) and _runner_enabled(context, instance):
        _runner_command(context, ["systemctl", "disable", instance.unit], _RUNNER_SERVICE_FIX)


def _runner_unit_foreign(context: ProvisionContext, path: Path) -> bool:
    try:
        details = context.host.stat(path)
    except OSError as exc:
        raise StepFailure(f"cannot stat {path}", _RUNNER_SERVICE_FIX) from exc
    return details.st_uid != 0 or details.st_gid != 0


def _ensure_runner_unit(context: ProvisionContext, instance: RunnerInstance, *, taken_down: bool) -> None:
    finding = _runner_unit_check(context, instance)
    if finding is None:
        return
    if finding.disposition is Disposition.UNFIXABLE:
        raise StepFailure(finding.detail, finding.fix)
    path = instance.unit_file
    differs = not _runner_unit_installed(context, instance)
    if differs and not taken_down and context.host.exists(path):
        _take_down_runner(context, instance)
    # A file another account owns may be held open for writing, so it is
    # replaced by a new file rather than handed over in place.
    write = differs or _runner_unit_foreign(context, path)
    try:
        if write:
            context.host.write_text(path, _runner_unit_text(instance), mode=_RUNNER_UNIT_MODE)
        context.host.chmod(path, _RUNNER_UNIT_MODE)
        context.host.chown(path, 0, 0)
    except OSError as exc:
        raise StepFailure(f"cannot repair {path}", _RUNNER_SERVICE_FIX) from exc
    if write:
        _runner_command(context, ["systemctl", "daemon-reload"], _RUNNER_SERVICE_FIX)


def _start_runner(context: ProvisionContext, instance: RunnerInstance) -> None:
    _refresh_service_wrapper(context, instance)
    if _runner_reload_owed(context, instance):
        _runner_command(context, ["systemctl", "daemon-reload"], _RUNNER_SERVICE_FIX)
    if not _runner_enabled(context, instance):
        _runner_command(context, ["systemctl", "enable", instance.unit], _RUNNER_SERVICE_FIX)
    if not _runner_active(context, instance):
        _runner_command(context, ["systemctl", "start", instance.unit], _RUNNER_SERVICE_FIX)
    if not _runner_active(context, instance):
        raise StepFailure(f"{instance.unit} did not start", _RUNNER_SERVICE_FIX)


def _register(context: ProvisionContext, instance: RunnerInstance, token: str) -> None:
    """Register the runner, taking over the organization's record of the same name.

    The token rides in the child's environment, never argv; the environment is
    the inherited one plus that variable, since Host.run passes it whole.
    """

    config = context.host.run(
        [
            "runuser",
            "-u",
            _RUNNER_USER,
            "--",
            "./config.sh",
            "--unattended",
            "--replace",
            "--disableupdate",
            "--url",
            _RUNNER_URL,
            "--name",
            instance.name,
            "--labels",
            ",".join(instance.labels),
        ],
        cwd=instance.directory,
        env={**os.environ, _RUNNER_TOKEN_VARIABLE: token},
    )
    if config.returncode != 0:
        lines = [line.strip() for line in config.stderr.splitlines() if line.strip()] or [
            line.strip() for line in config.stdout.splitlines() if line.strip()
        ]
        diagnostic = lines[-1] if lines else f"exit code {config.returncode}"
        raise StepFailure(
            f"config.sh refused the registration: {diagnostic}", _RUNNER_FRESH_TOKEN_FIX
        )


class GhRunnerStep(Step):
    """Converge two organization runner instances under one user and sudoers file.

    Root runs no file from an instance's folder and writes nothing below it.
    A job on one instance never holds the other's release or registration.
    The shared gh-runner account drives its own rootless daemon and holds no
    container group. Its sudoers rules admit the provision-owned gideon-ci-smoke
    and gideon-mask wrappers. The smoke wrapper copies the runner checkout's
    named inputs as data and runs the installed release's code over the copy.
    """

    name = "gh-runner"
    summary = "install the pinned GitHub Actions runners with their own daemon and no container group"
    build_box_only = True
    requires = ("docker-engine", "disk-layout")

    @staticmethod
    def _sudoers_text() -> str:
        return (
            f"{_RUNNER_USER} ALL=(root) NOPASSWD: "
            f"{SMOKE_WRAPPER_PATH}\n"
            f"{_RUNNER_USER} ALL=(root) NOPASSWD: "
            f"{MASK_WRAPPER_PATH}\n"
        )

    def _sudoers_check(self, context: ProvisionContext) -> CheckResult | None:
        if not context.host.exists(RUNNER_SUDOERS):
            return CheckResult(
                Disposition.DRIFT,
                f"{RUNNER_SUDOERS} is missing",
                _RUNNER_SUDOERS_FIX,
            )
        try:
            current = context.host.read_text(RUNNER_SUDOERS)
        except (OSError, UnicodeError) as exc:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read {RUNNER_SUDOERS}: {exc}",
                _RUNNER_SUDOERS_FIX,
            )
        if current != self._sudoers_text():
            return CheckResult(
                Disposition.DRIFT,
                f"{RUNNER_SUDOERS} differs from the runner's rules",
                _RUNNER_SUDOERS_FIX,
            )
        try:
            details = context.host.stat(RUNNER_SUDOERS)
        except OSError as exc:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot stat {RUNNER_SUDOERS}: {exc}",
                _RUNNER_SUDOERS_FIX,
            )
        mode = stat.S_IMODE(details.st_mode)
        if mode != 0o440:
            return CheckResult(
                Disposition.DRIFT,
                f"{RUNNER_SUDOERS} has mode {mode:04o}, expected 0440",
                _RUNNER_SUDOERS_FIX,
            )
        if details.st_uid != 0 or details.st_gid != 0:
            return CheckResult(
                Disposition.DRIFT,
                f"{RUNNER_SUDOERS} is owned by {details.st_uid}:{details.st_gid}, expected root:root",
                _RUNNER_SUDOERS_FIX,
            )
        return None

    def _check_instance(
        self,
        context: ProvisionContext,
        instance: RunnerInstance,
        uid: int,
        gid: int,
        token: str | None | CheckResult,
    ) -> CheckResult:
        ready = _runner_ready(context, instance, uid, gid)
        if ready is not None:
            return ready
        version = _runner_installed_version(context, instance)
        if isinstance(version, CheckResult):
            return version
        if version != context.lock.gh_runner.version:
            return CheckResult(
                Disposition.DRIFT,
                f"installed GitHub runner version {version} differs from "
                f"lock version {context.lock.gh_runner.version}",
                _RUNNER_VERSION_FIX,
            )
        if not context.host.exists(instance.settings_file):
            if isinstance(token, CheckResult):
                return token
            if token is None:
                return CheckResult(Disposition.PENDING_INPUT, "installed, unregistered", _RUNNER_FIX)
            return CheckResult(
                Disposition.DRIFT,
                "installed, unregistered; registration token is available",
                _RUNNER_REGISTER_FIX,
            )
        updates_disabled = _runner_updates_disabled(context, instance)
        if isinstance(updates_disabled, CheckResult):
            return updates_disabled
        if not updates_disabled:
            if isinstance(token, CheckResult):
                return token
            if token is None:
                return CheckResult(
                    Disposition.PENDING_INPUT, "registered with automatic updates on", _RUNNER_FIX
                )
            busy = _runner_busy(context, instance)
            if isinstance(busy, CheckResult):
                return busy
            if busy:
                return CheckResult(
                    Disposition.PENDING_INPUT,
                    f"registered with automatic updates on; a job is running on {instance.name}",
                    _RUNNER_WAIT_FIX,
                )
            return CheckResult(
                Disposition.DRIFT,
                "registered with automatic updates on; registration token is available",
                _RUNNER_REREGISTER_FIX,
            )

        finding = _runner_unit_check(context, instance)
        if finding is not None:
            return finding
        try:
            mode = _wrapper_mode(context, instance)
            if (
                mode is None or not stat.S_ISREG(mode)
                or stat.S_IMODE(mode) != 0o755 or not _wrapper_matches(context, instance)
            ):
                return CheckResult(Disposition.DRIFT, f"{instance.directory}/runsvc.sh needs repair", _RUNNER_SERVICE_FIX)
            if _runner_reload_owed(context, instance):
                return CheckResult(Disposition.DRIFT, f"{instance.unit} needs a daemon-reload", _RUNNER_SERVICE_FIX)
            enabled = _runner_enabled(context, instance)
            active = _runner_active(context, instance)
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        if not enabled or not active:
            return CheckResult(
                Disposition.DRIFT,
                "the GitHub runner service is not enabled and active",
                _RUNNER_SERVICE_FIX,
            )
        return CheckResult(
            Disposition.CONVERGED,
            "converged",
            "",
        )

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            wrappers = _runner_wrappers()
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        account = passwd_entry(context, _RUNNER_USER)
        if account is None:
            return CheckResult(Disposition.DRIFT, "gh-runner does not exist", _RUNNER_CREATE_FIX)
        try:
            docker_gid = _runner_account_group(context, account)
            holders = _runner_group_holders(context, account, docker_gid)
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        findings = _runner_group_findings(context, holders)
        findings.extend(runnerdaemon.check(context, account, lambda: _runner_busy(context, RUNNER_INSTANCES[0])))
        if not package_installed(context, _RUNNER_PACKAGE):
            findings.append((_RUNNER_PACKAGE, CheckResult(Disposition.DRIFT, f"{_RUNNER_PACKAGE} is not installed", _RUNNER_PACKAGE_FIX)))

        token = _runner_token(context)
        findings.extend(
            (instance.name, self._check_instance(context, instance, account.uid, account.gid, token))
            for instance in RUNNER_INSTANCES
        )
        for path, expected, fix in wrappers:
            wrapper = owned_file_check(context.host, path, expected, WRAPPER_MODE, fix, kind="wrapper")
            if wrapper is not None:
                findings.append((path.name, wrapper))
        sudoers = self._sudoers_check(context)
        if sudoers is not None:
            findings.append(("sudoers", sudoers))
        if all(finding.disposition is Disposition.CONVERGED for _, finding in findings):
            names = " and ".join(instance.name for instance in RUNNER_INSTANCES)
            return CheckResult(
                Disposition.CONVERGED,
                f"runners {names} registered with updates disabled and active",
                "",
            )
        detail = "; ".join(f"{name}: {finding.detail}" for name, finding in findings)
        for disposition in (Disposition.DRIFT, Disposition.UNFIXABLE, Disposition.PENDING_INPUT):
            for _, finding in findings:
                if finding.disposition is disposition:
                    return CheckResult(disposition, detail, finding.fix)
        raise AssertionError("unexpected runner finding")

    def apply(
        self, context: ProvisionContext, *, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> str | None:
        account = passwd_entry(context, _RUNNER_USER)
        if account is None:
            context.host.run(
                [
                    "useradd",
                    "--system",
                    "--create-home",
                    "--home-dir",
                    str(_RUNNER_HOME),
                    "--shell",
                    "/usr/sbin/nologin",
                    _RUNNER_USER,
                ],
                check=True,
            )
            account = passwd_entry(context, _RUNNER_USER)
        if account is None:
            raise StepFailure("cannot read gh-runner account after creation", _RUNNER_CREATE_FIX)
        _runner_account_group(context, account)
        runnerdaemon.converge(context, account, lambda: _runner_busy(context, RUNNER_INSTANCES[0]), clock=clock, sleep=sleep)
        if not package_installed(context, _RUNNER_PACKAGE):
            apt_install(context, [_RUNNER_PACKAGE])
        self._ensure_wrappers(context)
        self._ensure_sudoers(context)
        _runner_cutover(context, account, clock=clock, sleep=sleep)
        token = _runner_token(context)
        failures: list[tuple[str, StepFailure]] = []
        registered_any = False
        registration_refused = False
        replaced_any = False
        for instance in RUNNER_INSTANCES:
            try:
                if self._check_instance(
                    context, instance, account.uid, account.gid, token
                ).disposition is Disposition.CONVERGED:
                    continue
                replaced, registered = self._apply_instance(context, instance, account, token)
                replaced_any |= replaced
                registered_any |= registered
            except StepFailure as exc:
                failures.append((instance.name, exc))
                if exc.fix == _RUNNER_FRESH_TOKEN_FIX:
                    registration_refused = True
        if registered_any and not registration_refused:
            context.host.unlink(_RUNNER_TOKEN, missing_ok=True)
        if failures:
            detail = "; ".join(f"{name}: {failure.detail}" for name, failure in failures)
            raise StepFailure(detail, failures[0][1].fix)
        return _RUNNER_REREGISTERED_ANNOUNCEMENT if replaced_any else None

    def _apply_instance(
        self,
        context: ProvisionContext,
        instance: RunnerInstance,
        account: PasswdEntry,
        token: str | None | CheckResult,
    ) -> tuple[bool, bool]:
        _ensure_runner_directory(context, instance, account)
        archive = instance.archive(context.lock.gh_runner.version)
        archive_changed = not context.host.exists(archive) or not _runner_archive_matches(context, archive)
        registered = context.host.exists(instance.settings_file)
        reregister = False
        if registered:
            updates_disabled = _runner_updates_disabled(context, instance)
            if isinstance(updates_disabled, CheckResult):
                raise StepFailure(updates_disabled.detail, updates_disabled.fix)
            reregister = not updates_disabled
        if (reregister or not registered) and isinstance(token, CheckResult):
            raise StepFailure(token.detail, token.fix)

        extract = archive_changed or _runner_release_stale(context, instance)
        replaced = reregister and isinstance(token, str)
        # The unit goes down before the download: a busy refusal after it would
        # leave a restored archive beside a release that was never extracted
        # again, which the next check reads as converged.
        if extract or replaced:
            _take_down_runner(context, instance)
        # Marked before the download, since a run interrupted between the
        # download and the extraction finds a pinned archive and manifest.
        if extract:
            _run_as_runner(context, instance, ["touch", "--", _RUNNER_EXTRACT_PENDING], _RUNNER_EXTRACT_FIX)
        if archive_changed:
            url = (
                "https://github.com/actions/runner/releases/download/"
                f"v{context.lock.gh_runner.version}/{archive.name}"
            )
            _run_as_runner(context, instance, wget_argv(context, str(archive), url), _RUNNER_DOWNLOAD_FIX)
            if not _runner_archive_matches(context, archive):
                raise StepFailure(f"{archive} has a checksum mismatch after download", _RUNNER_CHECKSUM_FIX)
        if extract:
            _run_as_runner(context, instance, ["tar", "-xzf", str(archive)], _RUNNER_EXTRACT_FIX)
            _run_as_runner(context, instance, ["rm", "-f", "--", _RUNNER_EXTRACT_PENDING], _RUNNER_EXTRACT_FIX)
            _remove_superseded_archives(context, instance, archive)
        if replaced:
            _run_as_runner(context, instance, ["./config.sh", "remove", "--local"], _RUNNER_REREGISTER_FIX)
            registered = False
        registered_now = False
        if not registered and isinstance(token, str):
            _register(context, instance, token)
            registered = True
            registered_now = True
        if not registered:
            return False, False
        _ensure_runner_unit(context, instance, taken_down=extract or replaced)
        _start_runner(context, instance)
        return replaced, registered_now

    def _ensure_wrappers(self, context: ProvisionContext) -> None:
        """Write the fixed wrappers before promoting the rules that admit them."""

        for path, expected, fix in _runner_wrappers():
            if owned_file_check(context.host, path, expected, WRAPPER_MODE, fix, kind="wrapper") is None:
                continue
            context.host.mkdir(path.parent, mode=0o755, parents=True, exist_ok=True)
            context.host.write_text(path, expected, mode=WRAPPER_MODE)
            context.host.chmod(path, WRAPPER_MODE)
            context.host.chown(path, 0, 0)

    def _ensure_sudoers(self, context: ProvisionContext) -> None:
        """Validate the runner's wrapper rules as a candidate, then promote them."""

        if self._sudoers_check(context) is None:
            return
        expected = self._sudoers_text()
        context.host.write_text(_RUNNER_SUDOERS_CANDIDATE, expected, mode=0o440)
        candidate = context.host.run(
            ["visudo", "-c", "-f", str(_RUNNER_SUDOERS_CANDIDATE)]
        )
        if candidate.returncode != 0:
            context.host.unlink(_RUNNER_SUDOERS_CANDIDATE, missing_ok=True)
            diagnostic = command_detail(candidate)
            raise StepFailure(
                f"{_RUNNER_SUDOERS_CANDIDATE} was rejected by visudo: {diagnostic}",
                _RUNNER_SUDOERS_FIX,
            )
        context.host.run(
            [
                "mv",
                "-f",
                str(_RUNNER_SUDOERS_CANDIDATE),
                str(RUNNER_SUDOERS),
            ],
            check=True,
        )
        context.host.chmod(RUNNER_SUDOERS, 0o440)
        context.host.chown(RUNNER_SUDOERS, 0, 0)
