"""Host-step truth tables, including the post-reinstall baseline.

Beyond the leaf's entry: `gideon-command`'s text and mode, containerd
restarted before Docker when its file changed, `age-identity` repairing
custody in place, and the Docker, Compose, toolkit, and driver refusals
each read before any write.
"""

import base64
import contextlib
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]

from gideon.host import (
    backupset,
    dockerdaemon,
    egress,
    importwalk,
    releasetag,
    report,
    sessionadapter,
    sessionhook,
    siblingtree,
)
from gideon.host.browserenv import read_lock
from gideon.host.checks import format_gb
from gideon.host.cotenants import (
    DOCKER_ACTIVE_ARGV,
    DOCKER_PS_ARGV,
    DOCKER_VERSION_ARGV,
)
from gideon.host.journal import JOURNAL_RETENTION_DAYS
from gideon.host.lock import load_host_lock
from gideon.host.models import GIGABYTE, ModelsLock, load_models_lock, select_profile
from gideon.host.provision import run_provision
from gideon.host.render import parse, worker
from gideon.host.render.ci import CI_ROOT
from gideon.host.render.drill import DRILL_ROOT
from gideon.host.render.loki import LOKI_DATA_ROOT
from gideon.host.render.opensearch import (
    OPENSEARCH_DATA_ROOT,
    OPENSEARCH_GID,
    OPENSEARCH_SNAPSHOTS_ROOT,
    OPENSEARCH_UID,
)
from gideon.host.render.owui import OWUI_DATA_DIR
from gideon.host.render.qdrant import QDRANT_DATA_ROOT, QDRANT_SNAPSHOTS_ROOT
from gideon.host.report import Problem
from gideon.host.site import SiteConfig, load_site, load_site_text
from gideon.host.steps import (
    BOX_WIDE_SHORTFALL_FIX,
    SITE_MISSING_FIX,
    STEPS,
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    apt_install,
    browserenv,
    devaccount,
    openpgp_fingerprint,
    package_version,
    runnerdaemon,
)
from gideon.host.steps import devwrappers as wrappers
from gideon.host.steps.accounts import (
    SSH_RELOAD_FIX,
    SSHD_RANGE_POLICY,
    SSHD_READ_FIX,
    CsaAccountsStep,
    ServiceUserStep,
    SshdConfigProblem,
    ssh_range_allowgroups,
    ssh_range_policy_text,
    ssh_range_precedence,
    ssh_range_rate_limit,
    ssh_range_shortfalls,
    ssh_root_login_problem,
    sshd_config_test,
    sshd_effective,
)
from gideon.host.steps.command import (
    COMMAND_ANNOUNCEMENT,
    COMMAND_FIX,
    COMMAND_MODE,
    COMMAND_PATH,
    INSTALL_HOME,
    GideonCommandStep,
    command_text,
)
from gideon.host.steps.disk import (
    _DATA_DIRS,
    DATA_MOUNT,
    GRAFANA_GID,
    GRAFANA_UID,
    PROMETHEUS_GID,
    PROMETHEUS_UID,
    DiskLayoutStep,
    _owner_ids,
    data_directories,
    data_directory_permissions,
    opensearch_data_root_permissions,
)
from gideon.host.steps.docker import (
    _ARCHITECTURE,
    _COMPONENT,
    _CONTAINERD_CONFIG,
    _CONTAINERD_DEFAULT_ROOT,
    _CONTAINERD_DUMP,
    _CONTAINERD_ROOT,
    _CONTAINERD_STORE_PATHS,
    _CONTAINERD_TEXT,
    _CONTAINERD_VERIFY,
    _DAEMON,
    _JOURNALD_CAT,
    _JOURNALD_TEXT,
    _KEY_FINGERPRINT,
    _KEY_URL,
    _KEYRING,
    _PACKAGES,
    _REPO,
    _REPOSITORY,
    _SOURCE,
    _SUITE,
    JOURNALD_DROP_IN,
    DockerEngineStep,
    _verify_keyring,
)
from gideon.host.steps.maintenance import (
    _PERIODIC,
    AUTO_UPGRADES_DROP_IN,
    NEEDRESTART_DROP_IN,
    NEEDRESTART_DROP_IN_TEXT,
    UnattendedUpgradesStep,
)
from gideon.host.steps.network import (
    _DOCKER_USER_UNIT_TEXT,
    _JUMP,
    _WAIT_ONLINE_FIX,
    _WAIT_ONLINE_TEXT,
    AFTER_RULES,
    DOCKER_USER_UNIT,
    WAIT_ONLINE_DROPIN,
    FirewallStep,
    TimeSyncStep,
    WaitOnlineStep,
    _docker_user_block,
    _docker_user_rules,
    ufw_active,
    without_block,
)
from gideon.host.steps.nvidia import (
    _DEB_TMP,
    _DRIVER_PACKAGES,
    _KERNEL_RELEASE,
    _KEYRING_FILE,
    _LEGACY_KEYRING,
    _LEGACY_SOURCE,
    _LOADED_TAINT,
    _LOADED_VERSION,
    _MODINFO_LICENSE,
    _MODINFO_VERSION,
    _TOOLKIT_POLICY,
    NvidiaDriverStep,
    NvidiaToolkitStep,
)
from gideon.host.steps.platform import PlatformStep
from gideon.host.steps.proxy import EgressProxyStep
from gideon.host.steps.services import (
    _RUNNER_EXTRACT_PENDING,
    _RUNNER_FRESH_TOKEN_FIX,
    _RUNNER_REREGISTERED_ANNOUNCEMENT,
    _RUNNER_TOKEN_VARIABLE,
    _RUNNER_WAIT_FIX,
    MASK_SETUP_FAILURE_CODE,
    MASK_WRAPPER_PATH,
    MASK_WRAPPER_PATHS,
    RUNNER_INSTANCES,
    SMOKE_WRAPPER_PATH,
    GhRunnerStep,
    KvmStep,
    RegistryStep,
    _runner_unit_text,
    acceptance_image_path,
    mask_wrapper_text,
    smoke_wrapper_text,
)
from gideon.host.steps.session import (
    _DROP_IN,
    _HOOK_TIMEOUT,
    _MCP_ALLOWLIST_ENV,
    _PROOF_CALLS,
    _PROOF_SERVER,
    MANAGED_MARKER,
    SessionHookStep,
    codex_requirements,
    opencode_config,
)
from gideon.host.steps.site_dirs import (
    AGE_IDENTITY_LINE,
    AGE_IDENTITY_MODE,
    AGE_IDENTITY_PATH,
    AGE_RECIPIENT_PATH,
    AgeIdentityStep,
    AgeRecipientStep,
    BackupKeypairStep,
    SecretsDirsStep,
    age_identity_fix,
)
from gideon.host.steps.timezone import TimezoneStep
from gideon.host.steps.tools import ArchiveToolsStep, HostToolsStep
from gideon.host.sysio import Command, PathLike
from tools.exportboundary import absent_from_export
from tools.mask import WRAPPER_PATH, wrap

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "host.lock"
MODELS = ROOT / "models.lock"
EXAMPLE = ROOT / "config/site.example.yaml"
BASELINE = ROOT / "tests/fixtures/host/baseline-post-reinstall"
DOCKER_RELEASE_KEY = (ROOT / "tests/fixtures/docker-release-ce-deb.asc").read_text(encoding="utf-8")
MODELS_LOCK = load_models_lock(MODELS).lock
assert MODELS_LOCK is not None


class FakeHost:
    """An in-memory Host with command and file operations in one state model."""

    def __init__(
        self,
        *,
        commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
        files: Mapping[str, str] | None = None,
        stats: Mapping[str, os.stat_result] | None = None,
    ) -> None:
        self.commands = dict(commands or {})
        self.files = dict(files or {})
        self.stats = dict(stats or {})
        self.calls: list[tuple[str, object]] = []
        self.write_modes: list[tuple[str, int]] = []
        self.runs: list[
            tuple[tuple[str, ...], PathLike | None, Mapping[str, str] | None]
        ] = []

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del input, timeout
        command = tuple(argv)
        self.calls.append(("run", (command, check)))
        self.runs.append((command, cwd, dict(env) if env is not None else None))
        result = self.commands.get(
            command, subprocess.CompletedProcess(list(command), 1, "", "not found")
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, list(command), result.stdout, result.stderr
            )
        return result

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.calls.append(("read_text", key))
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(path).encode()

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding
        key = os.fspath(path)
        self.calls.append(("write_text", (key, text)))
        self.write_modes.append((key, mode))
        self.files[key] = text

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        self.calls.append(("exists", key))
        return key in self.files or key in self.stats

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path)
        self.calls.append(("listdir", key))
        if key in self.files:
            raise NotADirectoryError(f"{key} is not a directory")
        return [Path(name).name for name in self.files if Path(name).parent == Path(key)]

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        key = os.fspath(path)
        self.calls.append(("unlink", key))
        if key not in self.files:
            if missing_ok:
                return
            raise FileNotFoundError(key)
        del self.files[key]

    def lstat(self, path: PathLike) -> os.stat_result:
        return self.stat(path)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        self.calls.append(("stat", key))
        if key not in self.stats:
            raise FileNotFoundError(key)
        return self.stats[key]

    def chmod(self, path: PathLike, mode: int) -> None:
        self.calls.append(("chmod", (os.fspath(path), mode)))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.calls.append(("chown", (os.fspath(path), uid, gid)))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        self.calls.append(
            ("mkdir", (os.fspath(path), mode, parents, exist_ok))
        )

    def geteuid(self) -> int:
        return 0


def assert_no_host_mutation(
    test: unittest.TestCase, host: FakeHost, read_commands: set[tuple[str, ...]]
) -> None:
    mutations = [
        call
        for call in host.calls
        if call[0] in {"write_text", "unlink", "mkdir"}
        or (
            call[0] == "run"
            and isinstance(call[1], tuple)
            and (call[1][0] not in read_commands or call[1][1] is True)
        )
    ]
    test.assertEqual(mutations, [])


class PermissionErrorHost(FakeHost):
    """A fake host whose configured store directory cannot be listed."""

    def __init__(
        self,
        blocked_path: PathLike,
        *,
        commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(commands=commands, files=files)
        self.blocked_path = os.fspath(blocked_path)

    def listdir(self, path: PathLike) -> list[str]:
        if os.fspath(path) == self.blocked_path:
            raise PermissionError("permission denied")
        return super().listdir(path)


def completed(command: Sequence[str], stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(command), 0, stdout, "")


def context(
    host: FakeHost,
    *,
    site: SiteConfig | None = None,
    no_site: bool = False,
    models: ModelsLock | None = MODELS_LOCK,
    no_gpu: bool = False,
) -> ProvisionContext:
    lock_result = load_host_lock(LOCK)
    assert lock_result.lock is not None
    if no_site:
        site = None
    elif site is None:
        site_result = load_site(EXAMPLE)
        assert site_result.config is not None
        site = site_result.config
    return ProvisionContext(host, lock_result.lock, site, models, no_gpu)


# The committed pins every fake below must agree with: derived once from the
# loaded lock, never typed.
HOST_LOCK = context(FakeHost()).lock

CUDA_REPOSITORY = (
    "https://developer.download.nvidia.com/compute/cuda/repos/"
    f"{HOST_LOCK.driver.repo}"
)
CUDA_SOURCE = (
    "/etc/apt/sources.list.d/"
    f"cuda-{HOST_LOCK.driver.repo.replace('/', '-')}.list"
)
CUDA_ENTRY = (
    f"deb [signed-by={_KEYRING_FILE}] {CUDA_REPOSITORY}/ /\n"
)
TOOLKIT_PACKAGE = "nvidia-container-toolkit"
CDI_PATH = "/etc/cdi/nvidia.yaml"
CDI_READ = ("nvidia-ctk", "cdi", "generate")
CDI_WRITE = (*CDI_READ, f"--output={CDI_PATH}")


def nvidia_generate_commands(
    text: str, *, diagnostic: str | None = None
) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    """Answer a read-only generate and allow the file-writing form."""

    read = (
        completed(CDI_READ, text)
        if diagnostic is None
        else subprocess.CompletedProcess(
            list(CDI_READ), 1, "", f"discovering fictitious devices\n{diagnostic}\n\n"
        )
    )
    return {CDI_READ: read, CDI_WRITE: completed(CDI_WRITE)}


def nvidia_driver_host(
    *,
    loaded_version: str | None = None,
    disk_version: str | None = None,
    loaded_closed: bool = False,
    disk_open: bool = True,
    packages: Mapping[str, str] | None = None,
    held: bool = False,
    files: Mapping[str, str] | None = None,
    commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
) -> FakeHost:
    """Build module, package, and apt readings through one fake Host."""

    installed = dict(packages or {})
    module_files = {_KERNEL_RELEASE.as_posix(): "0.0.0-fictitious\n", **(files or {})}
    lsmod = ("lsmod",)
    version_probe = _MODINFO_VERSION
    license_probe = _MODINFO_LICENSE
    package_names = sorted(name for name in installed if name.startswith("nvidia-"))
    listing = "".join(
        f"{name} install ok installed {installed[name]}\n" for name in package_names
    )
    responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
        lsmod: completed(lsmod, "nvidia 1 0\n" if loaded_version else ""),
        version_probe: subprocess.CompletedProcess(
            list(version_probe), 0 if disk_version else 1,
            f"{disk_version}\n" if disk_version else "", "" if disk_version else "not found",
        ),
        license_probe: subprocess.CompletedProcess(
            list(license_probe), 0 if disk_version else 1,
            "Dual MIT/GPL\n" if disk_version and disk_open else "NVIDIA\n" if disk_version else "",
            "" if disk_version else "not found",
        ),
        _DRIVER_PACKAGES: subprocess.CompletedProcess(
            list(_DRIVER_PACKAGES), 0 if package_names else 1,
            listing, "" if package_names else "no packages found matching nvidia-*",
        ),
        ("apt-mark", "showhold"): completed(
            ("apt-mark", "showhold"),
            f"{HOST_LOCK.driver.package}\n" if held else "",
        ),
    }
    if loaded_version is not None:
        module_files.update(
            {
                "/proc/driver/nvidia": "",
                _LOADED_VERSION.as_posix(): f"{loaded_version}\n",
                _LOADED_TAINT.as_posix(): "P\n" if loaded_closed else "G\n",
            }
        )
    for name, version in installed.items():
        query, response = package_result(name, version)
        responses[query] = response
    responses.update(commands or {})
    return FakeHost(files=module_files, commands=responses)


def nvidia_install_commands(*packages: str) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    """The keyring deb and absent-package apt commands the recipe invokes."""

    deb = str(_DEB_TMP)
    url = f"{CUDA_REPOSITORY}/{HOST_LOCK.driver.keyring_deb}"
    wget = ("wget", "-qO", f"{deb}.partial", url)
    move = ("mv", "-f", f"{deb}.partial", deb)
    sha = ("sha256sum", deb)
    dpkg = ("dpkg", "-i", "--force-confmiss", deb)
    commands = {
        wget: completed(wget),
        move: completed(move),
        sha: completed(sha, f"{HOST_LOCK.driver.keyring_sha256}  {deb}\n"),
        dpkg: completed(dpkg),
        DOCKER_VERSION_ARGV: completed(DOCKER_VERSION_ARGV),
        DOCKER_ACTIVE_ARGV: completed(DOCKER_ACTIVE_ARGV, "active\n"),
        DOCKER_PS_ARGV: completed(DOCKER_PS_ARGV),
        ("apt-mark", "hold", HOST_LOCK.driver.package): completed(
            ("apt-mark", "hold", HOST_LOCK.driver.package)
        ),
    }
    for package in packages:
        commands.update(dict(apt_command_results([package])))
    return commands


def assert_nvidia_read_only(test: unittest.TestCase, host: FakeHost) -> None:
    """Assert a refusal made no filesystem or install-side mutation."""

    writes = [
        call for call in host.calls
        if call[0] in {"write_text", "unlink", "mkdir", "chmod", "chown"}
    ]
    test.assertEqual(writes, [])
    installs = [
        argv for argv, _, _ in host.runs
        if argv[0] in {"apt-get", "dpkg", "wget", "mv"}
        or (argv[0] == "nvidia-ctk" and any(arg.startswith("--output=") for arg in argv))
        or argv[:2] in {
            ("apt-mark", "hold"),
            ("systemctl", "enable"),
        }
    ]
    test.assertEqual(installs, [])


class UnreadableCdiHost(FakeHost):
    """A fake host whose CDI file raises a read error."""

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if os.fspath(path) == CDI_PATH:
            self.calls.append(("read_text", CDI_PATH))
            raise OSError("fictitious CDI read error")
        return super().read_text(path, encoding=encoding)


def baseline_host() -> FakeHost:
    document = json.loads((BASELINE / "commands.json").read_text())
    commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}
    for entry in document["commands"]:
        argv = tuple(entry["argv"])
        commands[argv] = subprocess.CompletedProcess(
            list(argv),
            int(entry.get("returncode", 0)),
            str(entry.get("stdout", "")),
            str(entry.get("stderr", "")),
        )
    lsblk = ("lsblk", "-J", "-b", "-o", "NAME,TYPE,SIZE,WWN,FSTYPE,MOUNTPOINT,PKNAME")
    commands[lsblk] = completed(lsblk, (BASELINE / "lsblk.json").read_text())
    files = {
        "/etc/os-release": (BASELINE / "os-release").read_text(),
        "/etc/fstab": (BASELINE / "fstab").read_text(),
        "/home/fpdadmin/.ssh/authorized_keys": (BASELINE / "fpdadmin-authorized_keys").read_text(),
        os.fspath(LOCK): LOCK.read_text(),
        os.fspath(MODELS): MODELS.read_text(),
    }
    return FakeHost(files=files, commands=commands)


class RegistryContract(unittest.TestCase):
    def test_names_are_unique_and_require_only_earlier_steps(self) -> None:
        names: set[str] = set()
        for step in STEPS:
            self.assertNotIn(step.name, names)
            self.assertTrue(
                all(requirement in names for requirement in step.requires),
                step.name,
            )
            names.add(step.name)
        self.assertEqual(
            [step.name for step in STEPS[:5]],
            ["platform", "wait-online", "egress-proxy", "host-tools", "gideon-command"],
        )
        self.assertEqual(len(STEPS), 28)
        self.assertEqual(
            {step.name for step in STEPS if step.gpu_host_only},
            {"nvidia-driver", "nvidia-toolkit"},
        )
        self.assertEqual(
            {step.name for step in STEPS if step.build_box_only},
            {"kvm", "registry", "gh-runner", "archive-tools", "session-hook", "browser-env", "dev-wrappers", "dev-account"},
        )
        self.assertTrue(
            {
                step.name for step in STEPS if step.gpu_host_only
            }.isdisjoint({step.name for step in STEPS if step.build_box_only})
        )
        ordered_names = [step.name for step in STEPS]
        self.assertEqual(ordered_names[ordered_names.index("time-sync") + 1], "timezone")
        self.assertEqual(ordered_names[ordered_names.index("archive-tools") + 1], "session-hook")
        self.assertEqual(ordered_names[ordered_names.index("session-hook") + 1], "browser-env")
        self.assertEqual(ordered_names[ordered_names.index("browser-env") + 1], "dev-wrappers")
        self.assertEqual(ordered_names[ordered_names.index("dev-wrappers") + 1], "dev-account")
        self.assertEqual(ordered_names[-1], "roots-wall")



class BrowserHost(FakeHost):
    """Recorded build-box reads with real release metadata and no network."""

    def __init__(self) -> None:
        super().__init__()
        self.lock = read_lock(browserenv.LOCK)
        self.files[str(browserenv.LOCK)] = browserenv.LOCK.read_text()
        allowlist = egress.default_egress_path()
        self.files[str(allowlist)] = allowlist.read_text()
        self.stats[str(browserenv.HOME)] = directory_stat(0o755)
        self.stats[str(browserenv.ENV_HOME)] = directory_stat(0o755)
        self.files[str(browserenv.LAUNCHER)] = browserenv.LAUNCHER_TEXT
        self.stats[str(browserenv.LAUNCHER)] = file_stat(0o755, 0, 0)
        self.old = browserenv.ENV_HOME / self.lock.directory_name()
        self.new = browserenv.ENV_HOME / self.lock.directory_name()
        self.stats[str(self.old)] = directory_stat(0o755)
        self.stats[str(browserenv.CURRENT)] = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        self.record(tuple(browserenv._TAG), self.lock.python)
        self.record(("/usr/bin/readlink", "--", str(browserenv.CURRENT)), self.old.name + "\n")
        self.record(self.child("verify", self.old))
        self.record(self.child("unpack", browserenv.FETCH, self.new))
        self.record(self.child("verify", self.new))
        for package in browserenv.PACKAGES[context(self).lock.os_lts]:
            argv, answer = package_result(package, "1.0-fictitious")
            self.commands[argv] = answer
        name = browserenv.ACCOUNT
        self.record(("getent", "passwd"), f"{name}:x:2042:2042::{browserenv.HOME}:{browserenv.SHELL}\n")
        self.record(("getent", "group"), f"{name}:x:2042:\n")
        self.record(("passwd", "--status", name), f"{name} L\n")
        for tool in ("getfacl", "setfacl"):
            self.record(("which", tool), f"/usr/bin/{tool}")
        for root in devaccount.WALLED_ROOTS:
            self.stats[str(root)] = directory_stat(0o755)
            self.record(self.acl(root), "user:2042:---\n")
            self.record(self.traverse(root), status=devaccount._REFUSED)

    holder: str | None = None
    locked = False

    def take_lock(self, path: PathLike, record: str) -> str | None:
        self.calls.append(("take_lock", (str(path),)))
        if self.holder is None:
            self.locked = True
        return self.holder

    def release_lock(self, path: PathLike) -> None:
        self.calls.append(("release_lock", (str(path),)))
        self.locked = False

    def listdir(self, path: PathLike) -> list[str]:
        if Path(path) == browserenv.ENV_HOME:
            return [Path(key).name for key in self.stats if Path(key).parent == browserenv.ENV_HOME]
        return super().listdir(path)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
        self.stats.setdefault(str(path), directory_stat(mode))

    def record(self, argv: tuple[str, ...], stdout: str = "", *, status: int = 0, stderr: str = "") -> None:
        self.commands[argv] = subprocess.CompletedProcess(argv, status, stdout, stderr)

    def child(self, verb: str, *paths: Path) -> tuple[str, ...]:
        return (browserenv.PYTHON, "-I", str(browserenv.PROGRAM), verb, str(browserenv.LOCK), *map(str, paths))

    def acl(self, root: Path) -> tuple[str, ...]:
        return ("getfacl", "--numeric", "--absolute-names", "--omit-header", "--no-effective", str(root))

    def traverse(self, root: Path) -> tuple[str, ...]:
        return ("setpriv", "--reuid", "2042", "--regid", "2042", "--init-groups",
                "/usr/bin/python3", "-I", "-c", devaccount._TRAVERSAL_PROBE, str(root))

    def downloads(self) -> None:
        from gideon.host.checks.network import PROBE_TIMEOUT_SECONDS

        result = egress.load_egress_allowlist(egress.default_egress_path(), host=self)
        assert result.allowlist
        group = result.allowlist.group("browser-tools")
        assert group
        for entry in group.hosts:
            self.record(("wget", "--tries=1", "-S", f"--connect-timeout={PROBE_TIMEOUT_SECONDS}",
                         f"--read-timeout={PROBE_TIMEOUT_SECONDS}", "-qO", "/dev/null", entry.probe_url),
                        status=8, stderr="  HTTP/1.1 404 Not Found\n")
        for archive in self.lock.archives:
            path = str(browserenv.FETCH / archive.name)
            self.record(("wget", "-qO", path, archive.url))
            self.stats[path] = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, archive.size, 0, 0, 0))
            self.record(("sha256sum", path), f"{archive.sha256}  {path}\n")
        link = str(browserenv.FETCH / "current")
        self.record(("/usr/bin/ln", "-s", "--", self.new.name, link))
        self.record(("/usr/bin/mv", "-Tf", "--", link, str(browserenv.CURRENT)))
        for directory in (self.old, browserenv.FETCH):
            self.record(("/usr/bin/rm", "-rf", "--", str(directory)))


class BrowserEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.host = BrowserHost()
        self.step = browserenv.BrowserEnvStep()
        self.inputs = context(self.host, no_site=True)

    def test_converged_and_apply_noop(self) -> None:
        self.assertFalse(self.step.needs_site)
        self.assertTrue(self.step.build_box_only)
        self.assertEqual(self.step.requires, ("session-hook", "disk-layout", "secrets-dirs"))
        for entry in (browserenv.SEAT_LOCK, browserenv.SESSION_RECORD):
            self.host.stats[str(entry)] = file_stat(0o600, 0, 0)
        result = self.step.check(self.inputs)
        self.assertEqual(result.disposition, Disposition.CONVERGED, result)
        self.assertIn(str(len(self.host.lock.files)), result.detail)
        self.assertIsNone(self.step.apply(self.inputs))
        self.assertFalse(any(argv[0] == "wget" for argv, _, _ in self.host.runs))
        self.assertFalse(self.host.write_modes)

    def test_unfixable_inputs_precede_mutation(self) -> None:
        for case in ("absent", "invalid", "python", "foreign", "account", "shared", "group"):
            with self.subTest(case=case):
                host = BrowserHost()
                if case == "absent":
                    del host.files[str(browserenv.LOCK)]
                elif case == "invalid":
                    host.files[str(browserenv.LOCK)] = "{}"
                elif case == "python":
                    host.record(tuple(browserenv._TAG), "cp999")
                elif case == "foreign":
                    host.stats[str(browserenv.ENV_HOME / "foreign")] = file_stat(0o644)
                elif case == "account":
                    host.record(("getent", "passwd"), f"{browserenv.ACCOUNT}:x:0:0::/root:/bin/bash")
                elif case == "shared":
                    host.record(("getent", "group"), f"{browserenv.ACCOUNT}:x:2042:someone-else")
                else:
                    host.record(("getent", "passwd"), "")
                inputs = context(host)
                result = self.step.check(inputs)
                self.assertEqual(result.disposition, Disposition.UNFIXABLE, result)
                if case in ("absent", "invalid", "python"):
                    self.assertIn("tools.browserenv", result.fix)
                with self.assertRaises(StepFailure):
                    self.step.apply(inputs)
                self.assertFalse(host.write_modes)
                self.assertFalse(any(argv[0] in ("wget", "apt-get", "useradd", "/usr/bin/rm")
                                     for argv, _, _ in host.runs))

    def test_each_repairable_finding(self) -> None:
        for case in ("package", "account", "acl", "home", "store", "link", "digest", "verify",
                     "leftover", "fetch", "text", "mode", "owner", "linger", "password", "groups"):
            with self.subTest(case=case):
                host = BrowserHost()
                if case == "package":
                    del host.commands[package_result(next(iter(browserenv.PACKAGES[self.inputs.lock.os_lts])), "x")[0]]
                elif case == "account":
                    host.record(("getent", "passwd"))
                    host.record(("getent", "group"))
                    del host.stats[str(browserenv.HOME)]
                elif case == "acl":
                    host.record(host.acl(devaccount.WALLED_ROOTS[0]))
                elif case == "home":
                    host.stats[str(browserenv.HOME)] = directory_stat(0o755, 2042, 2042)
                elif case == "store":
                    host.stats[str(browserenv.ENV_HOME)] = directory_stat(0o775)
                elif case == "link":
                    del host.stats[str(browserenv.CURRENT)]
                elif case == "digest":
                    host.record(("/usr/bin/readlink", "--", str(browserenv.CURRENT)), "env-foreign")
                elif case == "verify":
                    host.record(host.child("verify", host.old), status=1)
                elif case in ("leftover", "fetch"):
                    path = browserenv.ENV_HOME / host.lock.directory_name() if case == "leftover" else browserenv.FETCH
                    host.stats[str(path)] = directory_stat(0o755)
                elif case == "text":
                    host.files[str(browserenv.LAUNCHER)] = "stale"
                elif case == "mode":
                    host.stats[str(browserenv.LAUNCHER)] = file_stat(0o700, 0, 0)
                elif case == "owner":
                    host.stats[str(browserenv.LAUNCHER)] = file_stat(0o755)
                elif case == "linger":
                    host.files[f"/var/lib/systemd/linger/{browserenv.ACCOUNT}"] = ""
                elif case == "password":
                    host.record(("passwd", "--status", browserenv.ACCOUNT), f"{browserenv.ACCOUNT} P")
                else:
                    host.record(("getent", "group"), f"{browserenv.ACCOUNT}:x:2042:\nextra:x:2043:{browserenv.ACCOUNT}")
                result = self.step.check(context(host))
                self.assertEqual(result.disposition, Disposition.DRIFT, result)
                self.assertIn("--only browser-env", result.fix)

    def test_first_install_creates_locked_account_and_checks_both_walls_before_fetch(self) -> None:
        host = self.host
        host.record(("getent", "passwd"))
        host.record(("getent", "group"))
        for path in (browserenv.HOME, browserenv.ENV_HOME, browserenv.CURRENT, host.old):
            del host.stats[str(path)]
        host.downloads()
        name = browserenv.ACCOUNT
        uid = str(devaccount._MIN_UID)
        create = [
            ("groupadd", "--gid", uid, name),
            ("useradd", "--uid", uid, "--gid", uid, "--home-dir", str(browserenv.HOME),
             "--no-create-home", "--shell", browserenv.SHELL,
             "--key", "SUB_UID_COUNT=0", "--key", "SUB_GID_COUNT=0", name),
            ("passwd", "--lock", name),
        ]
        for argv in create:
            host.record(argv)
        for root in devaccount.WALLED_ROOTS:
            host.record(host.acl(root))
            host.record(("setfacl", "--no-mask", "--modify", f"user:{uid}:---", str(root)))
            host.record(("setpriv", "--reuid", uid, "--regid", uid, "--init-groups",
                         "/usr/bin/python3", "-I", "-c", devaccount._TRAVERSAL_PROBE, str(root)),
                        status=devaccount._REFUSED)
        with patch.object(type(host.lock), "directory_name", return_value=host.new.name):
            self.step.apply(self.inputs)
        commands = [argv for argv, _, _ in host.runs]
        self.assertEqual([argv for argv in commands if argv in create], create)
        changes = [argv[0] for argv in commands if argv[0] in ("setfacl", "setpriv", "wget")]
        self.assertEqual(changes[:5], ["setfacl", "setfacl", "setpriv", "setpriv", "wget"])
        self.assertNotIn("loginctl", [cmd[0] for cmd in commands])
        self.assertIn(("chown", (str(browserenv.HOME), 0, 0)), host.calls)
        self.assertIn(("chmod", (str(browserenv.HOME), 0o755)), host.calls)
        self.assertEqual([cmd for cmd in commands if cmd[0] == "/usr/bin/rm"],
                         [("/usr/bin/rm", "-rf", "--", str(browserenv.FETCH))])

    def test_repair_order_and_effective_wall(self) -> None:
        host = self.host
        host.downloads()
        root = devaccount.WALLED_ROOTS[0]
        host.record(host.acl(root))
        write = ("setfacl", "--no-mask", "--modify", "user:2042:---", str(root))
        host.record(write)
        absent = browserenv.PACKAGES[self.inputs.lock.os_lts][0]
        del host.commands[package_result(absent, "x")[0]]
        host.commands.update(apt_command_results([absent]))
        host.record(("passwd", "--status", browserenv.ACCOUNT), f"{browserenv.ACCOUNT} P")
        host.record(("passwd", "--lock", browserenv.ACCOUNT))
        other = browserenv.ENV_HOME / host.lock.directory_name()
        host.stats[str(other)] = directory_stat(0o755)
        host.record(("/usr/bin/rm", "-rf", "--", str(other)))
        with patch.object(type(host.lock), "directory_name", return_value=host.new.name):
            self.assertIn(str(len(host.lock.files)), self.step.apply(self.inputs) or "")
        commands = [argv for argv, _, _ in host.runs]
        expected = [
            ("apt-get", "install", "-y", absent), ("passwd", "--lock", browserenv.ACCOUNT),
            write, host.traverse(root), ("/usr/bin/rm", "-rf", "--", str(other)),
            *[argv for argv in host.commands if argv[0] in ("wget", "sha256sum")],
            host.child("unpack", browserenv.FETCH, host.new), host.child("verify", host.new),
        ]
        self.assertEqual([argv for argv in commands if argv in expected], expected)
        actions = [value[0][0] for kind, value in host.calls if kind == "run" and isinstance(value, tuple)]
        self.assertLess(actions.index("/usr/bin/ln"), actions.index("/usr/bin/mv"))
        publish = next(i for i, (kind, value) in enumerate(host.calls)
                       if kind == "run" and isinstance(value, tuple) and value[0][0] == "/usr/bin/mv")
        launcher = host.calls.index(("write_text", (str(browserenv.LAUNCHER), browserenv.LAUNCHER_TEXT)))
        self.assertLess(publish, launcher)
        self.assertEqual(commands[-2:], [("/usr/bin/rm", "-rf", "--", str(path))
                                        for path in (host.old, browserenv.FETCH)])

    def test_build_holds_the_seat_and_a_busy_seat_removes_nothing(self) -> None:
        host = self.host
        host.downloads()
        host.record(host.child("verify", host.old), status=1)
        with patch.object(type(host.lock), "directory_name", return_value=host.new.name):
            self.step.apply(self.inputs)
        seat = (str(browserenv.SEAT_LOCK),)
        taken = host.calls.index(("take_lock", seat))
        released = host.calls.index(("release_lock", seat))
        changes = [index for index, (kind, value) in enumerate(host.calls)
                   if kind == "run" and isinstance(value, tuple)
                   and value[0][0] in ("/usr/bin/rm", "wget", "/usr/bin/mv")]
        self.assertTrue(changes)
        self.assertLess(taken, min(changes))
        self.assertLess(max(changes), released)
        self.assertFalse(host.locked)

        busy = BrowserHost()
        busy.downloads()
        busy.record(busy.child("verify", busy.old), status=1)
        busy.holder = "4242\n"
        with self.assertRaises(StepFailure) as caught:
            self.step.apply(context(busy, no_site=True))
        self.assertIn("busy", caught.exception.detail)
        self.assertFalse(any(argv[0] in ("/usr/bin/rm", "wget", "/usr/bin/mv") for argv, _, _ in busy.runs))
        self.assertNotIn(("release_lock", seat), busy.calls)

    def test_failed_build_preserves_current_and_launcher(self) -> None:
        for failure in ("probe", "wget", "size", "digest", "checksum-tool", "unpack", "verify", "move"):
            with self.subTest(failure=failure):
                host = BrowserHost()
                host.downloads()
                host.files[str(browserenv.LAUNCHER)] = "previous"
                archive = host.lock.archives[0]
                path = str(browserenv.FETCH / archive.name)
                if failure == "probe":
                    host.record(next(cmd for cmd in host.commands if cmd[:2] == ("wget", "--tries=1")), status=4)
                elif failure == "wget":
                    host.record(("wget", "-qO", path, archive.url), status=4)
                elif failure == "size":
                    host.stats[path] = file_stat(0o600)
                elif failure in ("digest", "checksum-tool"):
                    host.record(("sha256sum", path), "0" * 64 + "  archive", status=0 if failure == "digest" else 127)
                elif failure == "unpack":
                    host.record(host.child("unpack", browserenv.FETCH, host.new), status=1)
                elif failure == "verify":
                    host.record(host.child("verify", host.new), status=1)
                else:
                    host.record(next(cmd for cmd in host.commands if cmd[0] == "/usr/bin/mv"), status=1)
                with patch.object(type(host.lock), "directory_name", return_value=host.new.name), self.assertRaises(
                    StepFailure
                ) as failure_result:
                    self.step.apply(context(host, no_site=True))
                commands = [argv for argv, _, _ in host.runs]
                if failure == "probe":
                    self.assertIn("config/egress.yaml", failure_result.exception.fix)
                    self.assertFalse(any(argv[:2] == ("wget", "-qO") for argv in commands))
                if failure != "move":
                    self.assertFalse(any(argv[0] == "/usr/bin/mv" for argv in commands))
                self.assertFalse(host.write_modes)
                self.assertFalse(any(str(host.old) in argv and argv[0] == "/usr/bin/rm" for argv in commands))


class PlatformStepTests(unittest.TestCase):
    def test_supported_platform_converges_and_is_check_only(self) -> None:
        host = FakeHost(
            files={"/etc/os-release": 'ID=ubuntu\nVERSION_ID="26.04"\n'},
            commands={("uname", "-m"): completed(("uname", "-m"), "x86_64\n")},
        )
        step = PlatformStep()
        result = step.check(context(host))
        self.assertEqual(result, CheckResult(Disposition.CONVERGED, "supported platform", ""))
        with self.assertRaises(NotImplementedError):
            step.apply(context(host))

    def test_platform_mismatch_is_halting_unfixable(self) -> None:
        host = FakeHost(
            files={"/etc/os-release": "ID=debian\nVERSION_ID=13\n"},
            commands={("uname", "-m"): completed(("uname", "-m"), "x86_64\n")},
        )
        result = PlatformStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertTrue(result.halts_run)
        self.assertEqual(
            result.fix,
            "Reinstall Ubuntu 26.04 Server on this host, then re-run provision.",
        )


class ProxyStepTests(unittest.TestCase):
    def test_empty_proxy_is_a_noop(self) -> None:
        host = FakeHost()
        current_site = context(host).site
        assert current_site is not None
        site = replace(current_site, egress_proxy="")
        result = EgressProxyStep().check(context(host, site=site))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertEqual(
            [call for call in host.calls if call[0] in ("write_text", "unlink")], []
        )

    def test_empty_proxy_removes_a_stale_conf(self) -> None:
        conf = "/etc/apt/apt.conf.d/99gideon-proxy"
        host = FakeHost(files={conf: 'Acquire::http::Proxy "http://old:3128";\n'})
        current_site = context(host).site
        assert current_site is not None
        site = replace(current_site, egress_proxy="")
        step = EgressProxyStep()
        self.assertEqual(step.check(context(host, site=site)).disposition, Disposition.DRIFT)
        step.apply(context(host, site=site))
        self.assertNotIn(conf, host.files)
        self.assertEqual(step.check(context(host, site=site)).disposition, Disposition.CONVERGED)

    def test_proxy_missing_and_different_are_drift_and_apply_writes(self) -> None:
        host = FakeHost()
        current_site = context(host).site
        assert current_site is not None
        site = replace(current_site, egress_proxy="http://proxy.example:3128")
        step = EgressProxyStep()
        self.assertEqual(step.check(context(host, site=site)).disposition, Disposition.DRIFT)
        step.apply(context(host, site=site))
        self.assertEqual(
            host.files["/etc/apt/apt.conf.d/99gideon-proxy"],
            'Acquire::http::Proxy "http://proxy.example:3128";\n'
            'Acquire::https::Proxy "http://proxy.example:3128";\n',
        )
        self.assertEqual(step.check(context(host, site=site)).disposition, Disposition.CONVERGED)


class AccountStepTests(unittest.TestCase):
    SSHD = ("sshd", "-T")
    SSHD_TEST = ("sshd", "-t")
    SSH_ACTIVE = ("systemctl", "is-active", "ssh")
    SSH_RELOAD = ("systemctl", "reload", "ssh")
    CONFIG = "/etc/ssh/sshd_config"
    INCLUDE = "Include /etc/ssh/sshd_config.d/*.conf\n"
    POLICY = "/etc/ssh/sshd_config.d/00-gideon-key-only.conf"
    RETIRED = "/etc/ssh/sshd_config.d/99-gideon-key-only.conf"
    EARLIER_TEXT = "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
    POLICY_TEXT = EARLIER_TEXT + "PermitRootLogin no\n"
    ALICE_KEYS = "/home/alice/.ssh/authorized_keys"
    BOB_KEYS = "/home/bob/.ssh/authorized_keys"
    ALICE_KEYGEN = ("ssh-keygen", "-l", "-f", ALICE_KEYS)
    BOB_KEYGEN = ("ssh-keygen", "-l", "-f", BOB_KEYS)
    ALICE_FINGERPRINT = "SHA256:fictitious-alice"
    BOB_FINGERPRINT = "SHA256:fictitious-bob"
    ACCOUNT_READS = {
        ("getent", "group", "sudo"), ("getent", "passwd", "alice"),
        ("getent", "passwd", "bob"), ALICE_KEYGEN, BOB_KEYGEN,
    }
    POLICY_STATES: tuple[tuple[str, dict[str, str], Disposition, str, Disposition], ...] = (
        ("absent", {}, Disposition.CONVERGED, "outside GIDEON's drop-in", Disposition.DRIFT),
        ("current", {POLICY: POLICY_TEXT}, Disposition.CONVERGED, "is current", Disposition.UNFIXABLE),
        ("stale", {POLICY: EARLIER_TEXT}, Disposition.DRIFT, "stale", Disposition.DRIFT),
        ("retired", {RETIRED: EARLIER_TEXT}, Disposition.DRIFT, "retired name", Disposition.DRIFT),
        ("current beside retired", {POLICY: POLICY_TEXT, RETIRED: EARLIER_TEXT},
         Disposition.DRIFT, "current beside its retired file", Disposition.UNFIXABLE),
    )

    def csa_host(
        self, *, password: str = "no", keyboard: str = "no", root: str | None = "no",
        files: Mapping[str, str] | None = None,
    ) -> FakeHost:
        effective = f"passwordauthentication {password}\nkbdinteractiveauthentication {keyboard}\n"
        if root is not None:
            effective += f"permitrootlogin {root}\n"
        commands = {
            ("getent", "group", "sudo"): completed(
                ("getent", "group", "sudo"), "sudo:x:27:alice,bob\n"
            ),
            ("getent", "passwd", "alice"): completed(
                ("getent", "passwd", "alice"),
                "alice:x:1001:27::/home/alice:/bin/bash\n",
            ),
            ("getent", "passwd", "bob"): completed(
                ("getent", "passwd", "bob"),
                "bob:x:1002:27::/home/bob:/bin/bash\n",
            ),
            self.ALICE_KEYGEN: completed(self.ALICE_KEYGEN, f"256 {self.ALICE_FINGERPRINT} alice (ED25519)\n"),
            self.BOB_KEYGEN: completed(self.BOB_KEYGEN, f"256 {self.BOB_FINGERPRINT} bob (ED25519)\n"),
            self.SSHD: completed(self.SSHD, effective),
            self.SSHD_TEST: completed(self.SSHD_TEST),
            self.SSH_ACTIVE: completed(self.SSH_ACTIVE, "active\n"),
            self.SSH_RELOAD: completed(self.SSH_RELOAD),
        }
        keys = {
            self.CONFIG: self.INCLUDE,
            self.ALICE_KEYS: "ssh-ed25519 AAAA\n",
            self.BOB_KEYS: "ssh-ed25519 BBBB\n",
        }
        keys.update(files or {})
        return FakeHost(commands=commands, files=keys)

    def assert_csa_reads(self, host: FakeHost, *, accounts_only: bool = False) -> None:
        allowed = self.ACCOUNT_READS if accounts_only else self.ACCOUNT_READS | {self.SSHD}
        assert_no_host_mutation(self, host, allowed)
        if accounts_only:
            self.assertFalse(any(
                operation in {"read_text", "exists", "listdir", "stat"} and str(path).startswith("/etc/ssh")
                for operation, path in host.calls
            ))

    def assert_csa_refusal(self, host: FakeHost, *details: str, accounts_only: bool = False) -> CheckResult:
        step = CsaAccountsStep()
        before = dict(host.files)
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        for detail in details:
            self.assertIn(detail, reading.detail)
        self.assertTrue(reading.fix)
        self.assert_csa_reads(host, accounts_only=accounts_only)
        self.assertEqual(host.files, before)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (reading.detail, reading.fix))
        self.assert_csa_reads(host, accounts_only=accounts_only)
        self.assertEqual(host.files, before)
        for sensitive in ("alice", "bob", self.ALICE_FINGERPRINT, self.BOB_FINGERPRINT):
            self.assertNotIn(sensitive, reading.detail + reading.fix)
        return reading

    def test_service_user_missing_drifts_and_useradd_applies(self) -> None:
        command = ("useradd", "--system", "--shell", "/usr/sbin/nologin", "gideon")
        host = FakeHost(commands={command: completed(command)})
        step = ServiceUserStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertIn(
            ("run", (("useradd", "--system", "--shell", "/usr/sbin/nologin", "gideon"), True)),
            host.calls,
        )

    def test_service_user_system_nologin_converges(self) -> None:
        host = FakeHost(
            commands={
                ("getent", "passwd", "gideon"): completed(
                    ("getent", "passwd", "gideon"),
                    "gideon:x:998:998::/nonexistent:/usr/sbin/nologin\n",
                )
            }
        )
        self.assertEqual(
            ServiceUserStep().check(context(host)).disposition,
            Disposition.CONVERGED,
        )

    def test_csa_accounts_need_two_keys_before_policy_apply(self) -> None:
        host = self.csa_host(files={self.POLICY: self.EARLIER_TEXT})
        group = ("getent", "group", "sudo")
        host.commands[group] = completed(group, "sudo:x:27:alice\n")
        result = self.assert_csa_refusal(host, "only 1 sudo account(s)", accounts_only=True)
        self.assertIn("at least two CSA accounts", result.fix)
        self.assertIn(("run", (self.ALICE_KEYGEN, False)), host.calls)
        self.assertNotIn(("run", (self.BOB_KEYGEN, False)), host.calls)

    def test_accounts_count_only_successful_fingerprint_reads(self) -> None:
        fingerprint_line = f"256 {self.BOB_FINGERPRINT} bob (ED25519)\n"
        cases = (
            ("no fingerprint", completed(self.BOB_KEYGEN, "fictitious tool output\n")),
            ("failed tool", subprocess.CompletedProcess(self.BOB_KEYGEN, 1, fingerprint_line, "fictitious error")),
            ("cannot start", OSError("fictitious missing tool")),
            ("absent file", None),
        )
        for label, reply in cases:
            with self.subTest(label=label):
                host = self.csa_host(files={self.POLICY: self.EARLIER_TEXT})
                if reply is None:
                    del host.files[self.BOB_KEYS]
                elif isinstance(reply, subprocess.CompletedProcess):
                    host.commands[self.BOB_KEYGEN] = reply

                def run(
                    argv: Command, *, check: bool = False, host: FakeHost = host,
                    reply: subprocess.CompletedProcess[str] | OSError | None = reply,
                ) -> subprocess.CompletedProcess[str]:
                    if tuple(argv) == self.BOB_KEYGEN and isinstance(reply, OSError):
                        raise reply
                    return FakeHost.run(host, argv, check=check)

                with patch.object(host, "run", side_effect=run) as called:
                    reading = self.assert_csa_refusal(host, "only 1 sudo account(s)", accounts_only=True)
                    self.assertEqual(
                        any(tuple(call.args[0]) == self.BOB_KEYGEN for call in called.call_args_list),
                        reply is not None,
                    )
                self.assertIn("ssh-keygen", reading.fix)
                self.assertIn("openssh-client", reading.fix)
                self.assertNotIn("fictitious tool output", reading.detail + reading.fix)
                self.assertNotIn("fictitious error", reading.detail + reading.fix)
                self.assertNotIn("fictitious missing tool", reading.detail + reading.fix)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is unavailable")
    def test_accounts_use_openssh_public_key_parser(self) -> None:
        with TemporaryDirectory() as directory:
            home = Path(directory)
            key = home / "fictitious-key"
            generated = subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "fictitious-test-key", "-f", str(key)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(generated.returncode, 0)
            public_key = key.with_suffix(".pub").read_text()
            path = home / ".ssh" / "authorized_keys"
            path.parent.mkdir()
            keygen = ("ssh-keygen", "-l", "-f", str(path))
            key_type, blob, _ = public_key.split(maxsplit=2)
            for label, text, count in (
                ("comments", "# fictitious comment\n", 0),
                ("blank", "\n\n", 0),
                ("commented-out", "# " + public_key, 0),
                ("truncated", f"{key_type} {blob[:len(blob) // 2]}\n", 0),
                ("plain", public_key, 1),
                ("options", 'restrict,command="true" ' + public_key, 1),
            ):
                with self.subTest(label=label):
                    path.write_text(text)
                    host = self.csa_host()
                    group = ("getent", "group", "sudo")
                    passwd = ("getent", "passwd", "alice")
                    host.commands[group] = completed(group, "sudo:x:27:alice\n")
                    host.commands[passwd] = completed(passwd, f"alice:x:1001:27::{home}:/bin/bash\n")
                    host.files[str(path)] = text

                    def run(
                        argv: Command, *, check: bool = False, host: FakeHost = host,
                    ) -> subprocess.CompletedProcess[str]:
                        if tuple(argv) == keygen:
                            host.commands[keygen] = subprocess.run(argv, capture_output=True, text=True, check=False)
                        return FakeHost.run(host, argv, check=check)

                    with patch.object(host, "run", side_effect=run):
                        reading = CsaAccountsStep().check(context(host))
                    self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
                    self.assertIn(f"only {count} sudo account(s)", reading.detail)
                    self.assertIn(("run", (keygen, False)), host.calls)
                    assert_no_host_mutation(self, host, {group, passwd, keygen})
                    for line in host.commands[keygen].stdout.splitlines():
                        for field in line.split():
                            if field.startswith("SHA256:"):
                                self.assertNotIn(field, reading.detail + reading.fix)

    def test_two_csa_keys_allow_policy_to_converge(self) -> None:
        host = self.csa_host(root="prohibit-password", files={self.RETIRED: self.EARLIER_TEXT})
        step = CsaAccountsStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        host.calls.clear()
        step.apply(context(host))
        self.assertEqual(host.files[self.POLICY], self.POLICY_TEXT)
        self.assertNotIn(self.RETIRED, host.files)
        mutations = [
            call for call in host.calls if call[0] in {"write_text", "unlink"}
            or (call[0] == "run" and isinstance(call[1], tuple) and call[1][0] not in self.ACCOUNT_READS | {self.SSHD})
        ]
        self.assertEqual(
            mutations,
            [("write_text", (self.POLICY, self.POLICY_TEXT)),
             ("run", (self.SSHD_TEST, False)), ("run", (self.SSH_ACTIVE, False)),
             ("run", (self.SSH_RELOAD, False)), ("unlink", self.RETIRED)],
        )
        host.commands[self.SSHD] = completed(
            self.SSHD, "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no\n"
        )
        recheck = step.check(context(host))
        self.assertEqual(recheck.disposition, Disposition.CONVERGED, recheck)

    def test_login_rule_truth_table(self) -> None:
        for state, password, keyboard, root in product(
            self.POLICY_STATES, ("no", "yes"), ("no", "yes"), ("no", "prohibit-password", "without-password"),
        ):
            name, files, met, met_detail, unmet = state
            with self.subTest(name=name, password=password, keyboard=keyboard, root=root):
                shortfalls = [
                    f"{keyword} {value}" for keyword, value in (
                        ("PasswordAuthentication", password), ("KbdInteractiveAuthentication", keyboard),
                        ("PermitRootLogin", root),
                    ) if value != "no"
                ]
                if name == "absent" and not shortfalls:
                    files = {self.CONFIG: self.INCLUDE + self.POLICY_TEXT}
                host = self.csa_host(password=password, keyboard=keyboard, root=root, files=files)
                disposition = unmet if shortfalls else met
                reading = CsaAccountsStep().check(context(host))
                self.assertEqual(reading.disposition, disposition)
                for fingerprint in (self.ALICE_FINGERPRINT, self.BOB_FINGERPRINT):
                    self.assertNotIn(fingerprint, reading.detail + reading.fix)
                self.assert_csa_reads(host)
                if disposition is Disposition.UNFIXABLE:
                    refusal = self.assert_csa_refusal(host, "SSH login rule", *shortfalls, "no for all three", f"a file ahead of {self.POLICY}")
                    self.assertEqual(refusal.fix, BOX_WIDE_SHORTFALL_FIX)
                else:
                    self.assertIn("installed default" if shortfalls else met_detail, reading.detail)
                    self.assertIn("key-only login", reading.detail)
                    self.assertIn("no root login", reading.detail)
                if disposition is Disposition.CONVERGED:
                    before = dict(host.files)
                    host.calls.clear()
                    CsaAccountsStep().apply(context(host))
                    self.assert_csa_reads(host)
                    self.assertEqual(host.files, before)

    def test_default_login_rule_writes_the_new_policy(self) -> None:
        for root in ("prohibit-password", "without-password"):
            with self.subTest(root=root):
                host = self.csa_host(root=root, files={self.CONFIG: self.INCLUDE + self.EARLIER_TEXT})
                step = CsaAccountsStep()
                self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
                host.calls.clear()
                step.apply(context(host))
                self.assertEqual(host.files[self.POLICY], self.POLICY_TEXT)
                self.assertNotIn(("unlink", self.RETIRED), host.calls)
                self.assertIn(("run", (self.SSH_RELOAD, False)), host.calls)

    def test_earlier_policy_converges_and_second_apply_changes_nothing(self) -> None:
        host = self.csa_host(root="without-password", files={self.POLICY: self.EARLIER_TEXT})
        step = CsaAccountsStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertEqual(host.files[self.POLICY], self.POLICY_TEXT)
        self.assertEqual(host.calls.count(("run", (self.SSH_RELOAD, False))), 1)
        host.commands[self.SSHD] = completed(
            self.SSHD, "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no\n"
        )
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        before = dict(host.files)
        host.calls.clear()
        step.apply(context(host))
        self.assert_csa_reads(host)
        self.assertEqual(host.files, before)

    def test_moved_root_login_refuses_before_mutation(self) -> None:
        for state, root in product(self.POLICY_STATES, ("yes", "forced-commands-only")):
            name, files, _, _, _ = state
            with self.subTest(name=name, root=root):
                host = self.csa_host(password="yes", root=root, files=files)
                reading = self.assert_csa_refusal(host, "SSH login rule", f"PermitRootLogin {root}", "PermitRootLogin no")
                self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
                self.assertNotIn(("read_text", self.CONFIG), host.calls)

    def test_missing_or_unrecognised_root_value_refuses(self) -> None:
        for root in (None, "fictitious-value"):
            with self.subTest(root=root):
                host = self.csa_host(root=root)
                reading = self.assert_csa_refusal(host, "sshd -T could not report the complete login rule")
                self.assertEqual(reading.fix, SSHD_READ_FIX)
                self.assertNotIn(("read_text", self.CONFIG), host.calls)

    def test_match_root_value_refuses_before_drift(self) -> None:
        criteria = "User fictitious-admin Address 198.51.100.7"
        block = f"Match {criteria}\n  PermitRootLogin yes\n"
        for path, text in (
            (self.CONFIG, self.INCLUDE + block),
            (str(SSHD_RANGE_POLICY.parent / "00-example.conf"), block),
            (str(SSHD_RANGE_POLICY.parent / "50-example.conf"), block),
            (str(SSHD_RANGE_POLICY), block),
        ):
            for state, root in product(self.POLICY_STATES, ("no", "prohibit-password")):
                name, files, _, _, _ = state
                with self.subTest(path=path, name=name, root=root):
                    host = self.csa_host(root=root, files={**files, path: text})
                    reading = self.assert_csa_refusal(host, "SSH login rule", "PermitRootLogin yes", path)
                    self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
                    for sensitive in (criteria, "fictitious-admin", "198.51.100.7"):
                        self.assertNotIn(sensitive, reading.detail + reading.fix)

    def test_unverifiable_include_refuses_before_drift(self) -> None:
        host = self.csa_host(root="prohibit-password", files={
            self.CONFIG: "Match User fictitious-admin Address 198.51.100.7\n" + self.INCLUDE,
        })
        reading = self.assert_csa_refusal(host, "SSH login rule", "first Include or Match", self.CONFIG)
        self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
        self.assertNotIn("fictitious-admin", reading.detail + reading.fix)
        self.assertNotIn("198.51.100.7", reading.detail + reading.fix)

    def test_unreadable_configuration_refuses_before_drift(self) -> None:
        path = str(SSHD_RANGE_POLICY.parent / "50-example.conf")
        host = self.csa_host(root="prohibit-password", files={path: "# fictitious config\n"})
        fake_read = host.read_text

        def read(path_to_read: PathLike) -> str:
            if str(path_to_read) == path:
                raise PermissionError("fictitious-admin 198.51.100.7")
            return fake_read(path_to_read)

        with patch.object(host, "read_text", side_effect=read):
            reading = self.assert_csa_refusal(host, "SSH login rule", "cannot read SSH configuration", path)
        self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
        self.assertNotIn("fictitious-admin", reading.detail + reading.fix)
        self.assertNotIn("198.51.100.7", reading.detail + reading.fix)

    def test_failed_ssh_validation_or_reload_restores_previous_policy(self) -> None:
        cases = (
            (self.SSHD_TEST, 255, SSHD_READ_FIX),
            (self.SSH_ACTIVE, 1, SSH_RELOAD_FIX),
            (self.SSH_RELOAD, 1, SSH_RELOAD_FIX),
        )
        commands = (self.SSHD_TEST, self.SSH_ACTIVE, self.SSH_RELOAD)
        for previous, (command, status, fix) in product((None, self.EARLIER_TEXT), cases):
            with self.subTest(previous=previous, command=command):
                files = {self.RETIRED: self.EARLIER_TEXT}
                if previous is not None:
                    files[self.POLICY] = previous
                host = self.csa_host(root="prohibit-password", files=files)
                host.commands[command] = subprocess.CompletedProcess(command, status, "", "fictitious error 198.51.100.7")
                before = dict(host.files)
                with self.assertRaises(StepFailure) as raised:
                    CsaAccountsStep().apply(context(host))
                self.assertEqual(raised.exception.fix, fix)
                self.assertIn(" ".join(command), raised.exception.detail)
                self.assertIn(f"exit status {status}", raised.exception.detail)
                if command != self.SSH_ACTIVE:
                    self.assertIn(self.POLICY, raised.exception.detail)
                self.assertNotIn("fictitious error", raised.exception.detail + raised.exception.fix)
                self.assertNotIn("198.51.100.7", raised.exception.detail + raised.exception.fix)
                self.assertEqual(host.files, before)
                rollback = ("unlink", self.POLICY) if previous is None else ("write_text", (self.POLICY, previous))
                actions = [
                    call for call in host.calls if call[0] in {"write_text", "unlink"}
                    or (call[0] == "run" and isinstance(call[1], tuple) and call[1][0] in commands)
                ]
                self.assertEqual(actions, [
                    ("write_text", (self.POLICY, self.POLICY_TEXT)),
                    *(("run", (argv, False)) for argv in commands[:commands.index(command) + 1]),
                    rollback,
                ])

    def test_inactive_ssh_converges_without_reload(self) -> None:
        host = self.csa_host(root="prohibit-password", files={self.RETIRED: self.EARLIER_TEXT})
        host.commands[self.SSH_ACTIVE] = subprocess.CompletedProcess(self.SSH_ACTIVE, 3, "inactive\n", "")
        step = CsaAccountsStep()
        step.apply(context(host))
        self.assertEqual(host.files[self.POLICY], self.POLICY_TEXT)
        self.assertNotIn(self.RETIRED, host.files)
        write = host.calls.index(("write_text", (self.POLICY, self.POLICY_TEXT)))
        test = host.calls.index(("run", (self.SSHD_TEST, False)))
        active = host.calls.index(("run", (self.SSH_ACTIVE, False)))
        unlink = host.calls.index(("unlink", self.RETIRED))
        self.assertEqual([write, test, active, unlink], sorted([write, test, active, unlink]))
        self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)
        host.commands[self.SSHD] = completed(
            self.SSHD, "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no\n"
        )
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_policy_write_failure_names_drop_in(self) -> None:
        host = self.csa_host(root="prohibit-password", files={self.RETIRED: self.EARLIER_TEXT})
        before = dict(host.files)
        with (
            patch.object(host, "write_text", side_effect=PermissionError("fictitious error")) as write,
            self.assertRaises(StepFailure) as raised,
        ):
            CsaAccountsStep().apply(context(host))
        write.assert_called_once_with(Path(self.POLICY), self.POLICY_TEXT)
        self.assertIn(self.POLICY, raised.exception.detail)
        self.assertIn(self.POLICY, raised.exception.fix)
        self.assertEqual(host.files, before)
        self.assert_csa_reads(host)

    def test_policy_restore_failure_names_drop_in(self) -> None:
        for previous in (None, self.EARLIER_TEXT):
            with self.subTest(previous=previous):
                files = {self.RETIRED: self.EARLIER_TEXT}
                if previous is not None:
                    files[self.POLICY] = previous
                host = self.csa_host(root="prohibit-password", files=files)
                host.commands[self.SSHD_TEST] = subprocess.CompletedProcess(self.SSHD_TEST, 255, "", "fictitious config error")

                def write(path: PathLike, text: str, host: FakeHost = host, previous: str | None = previous) -> None:
                    if text == previous:
                        raise PermissionError("fictitious restore error")
                    FakeHost.write_text(host, path, text)

                with (
                    patch.object(host, "write_text", side_effect=write),
                    patch.object(host, "unlink", side_effect=PermissionError("fictitious unlink error")),
                    self.assertRaises(StepFailure) as raised,
                ):
                    CsaAccountsStep().apply(context(host))
                self.assertIn(self.POLICY, raised.exception.detail)
                self.assertIn(self.POLICY, raised.exception.fix)
                self.assertIn("restore", raised.exception.detail)
                self.assertEqual(host.files[self.RETIRED], self.EARLIER_TEXT)
                self.assertEqual(host.files[self.POLICY], self.POLICY_TEXT)
                self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)

    def test_sshd_reader_failure_refuses_before_mutation(self) -> None:
        host = self.csa_host(password="yes", keyboard="no")
        host.commands[self.SSHD] = subprocess.CompletedProcess(
            list(self.SSHD), 1, "", "fictitious sshd error\n"
        )
        self.assert_csa_refusal(host, "sshd -T", "exit status 1")
        reading = CsaAccountsStep().check(context(host))
        self.assertNotIn("fictitious sshd error", reading.detail + reading.fix)
        self.assertIn("sshd -t names the error", reading.fix)
        self.assertIn("sudo systemctl start ssh", reading.fix)


class SshRangeLimitsTests(unittest.TestCase):
    CONFIG = "/etc/ssh/sshd_config"
    INCLUDE = "Include /etc/ssh/sshd_config.d/*.conf\n"
    RANGES = ["198.51.100.0/25", "203.0.113.0/25"]
    EFFECTIVE = {
        "permitrootlogin": ["no"],
        "allowgroups": ["sudo"],
        "passwordauthentication": ["no"],
        "kbdinteractiveauthentication": ["no"],
        "authenticationmethods": ["publickey"],
        "pubkeyauthentication": ["yes"],
    }

    def test_range_policy_text(self) -> None:
        self.assertEqual(SSHD_RANGE_POLICY, Path("/etc/ssh/sshd_config.d/00-gideon-ssh-only.conf"))
        self.assertIsNone(ssh_range_policy_text([]))
        self.assertEqual(
            ssh_range_policy_text(self.RANGES),
            "Match Address 198.51.100.0/25,203.0.113.0/25\n"
            "    PermitRootLogin no\n"
            "    AllowGroups sudo\n"
            "    PasswordAuthentication no\n"
            "    KbdInteractiveAuthentication no\n"
            "    AuthenticationMethods publickey\n",
        )

    def test_effective_settings_keep_all_values_in_printed_order(self) -> None:
        raw = (
            "PermitRootLogin no\nallowgroups sudo\n"
            "authenticationmethods publickey,password publickey\n"
            "allowgroups example-group\n\nallowgroups sudo\n"
            "persourcepenalties crash:123 authfail:17\n"
        )
        expected = {
            "permitrootlogin": ["no"],
            "allowgroups": ["sudo", "example-group", "sudo"],
            "authenticationmethods": ["publickey,password publickey"],
            "persourcepenalties": ["crash:123 authfail:17"],
        }
        for address, argv in (
            (None, ("sshd", "-T")),
            ("198.51.100.7", ("sshd", "-T", "-C", "addr=198.51.100.7,lport=22")),
        ):
            with self.subTest(address=address):
                host = FakeHost(commands={argv: completed(argv, raw)})
                self.assertEqual(sshd_effective(host, address=address), expected)
                self.assertEqual(host.calls, [("run", (argv, False))])

    def test_effective_read_failure_reports_status_and_fix_only(self) -> None:
        diagnostic = "bad exempt list: 198.51.100.7"
        for address, argv in (
            (None, ("sshd", "-T")),
            ("198.51.100.7", ("sshd", "-T", "-C", "addr=198.51.100.7,lport=22")),
        ):
            with self.subTest(address=address):
                host = FakeHost(commands={argv: subprocess.CompletedProcess(argv, 255, "", diagnostic)})
                result = sshd_effective(host, address=address)
                self.assertIsInstance(result, CheckResult)
                assert isinstance(result, CheckResult)
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn("exit status 255", result.detail)
                self.assertNotIn(diagnostic, result.detail)
                self.assertNotIn("198.51.100.7", result.detail)
                self.assertIn("sshd -t names the error", result.fix)
                self.assertEqual(host.calls, [("run", (argv, False))])
                with patch.object(host, "run", side_effect=OSError(diagnostic)) as run:
                    result = sshd_effective(host, address=address)
                    self.assertIsInstance(result, CheckResult)
                    assert isinstance(result, CheckResult)
                    self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                    self.assertIn("exit status 126", result.detail)
                    self.assertNotIn(diagnostic, result.detail)
                    self.assertIn("sshd -t names the error", result.fix)
                    run.assert_called_once_with(argv)

    def test_range_limits_truth_table(self) -> None:
        self.assertEqual(ssh_range_shortfalls(self.EFFECTIVE), [])
        for keyword, values in (
            ("permitrootlogin", ["prohibit-password"]),
            ("allowgroups", ["example-group"]),
            ("allowgroups", ["sudo", "example-group"]),
            ("allowgroups", ["sudo", "sudo"]),
            ("allowgroups", ["sudo example-group"]),
            ("passwordauthentication", ["yes"]),
            ("kbdinteractiveauthentication", ["yes"]),
            ("authenticationmethods", ["any"]),
            ("authenticationmethods", ["publickey,password"]),
            ("pubkeyauthentication", ["no"]),
        ):
            with self.subTest(keyword=keyword, values=values):
                settings = {**self.EFFECTIVE, keyword: values}
                self.assertEqual(
                    ssh_range_shortfalls(settings),
                    [(keyword, " ".join(values), self.EFFECTIVE[keyword][0])],
                )
        for keyword, values in self.EFFECTIVE.items():
            with self.subTest(absent=keyword):
                settings = dict(self.EFFECTIVE)
                del settings[keyword]
                self.assertEqual(ssh_range_shortfalls(settings), [(keyword, "not set", values[0])])
        self.assertEqual(
            ssh_range_shortfalls({}),
            [(keyword, "not set", values[0]) for keyword, values in self.EFFECTIVE.items()],
        )

    def config_host(self, *, main: str | None = None, drop_ins: Mapping[str, str] | None = None) -> FakeHost:
        return FakeHost(files={
            self.CONFIG: self.INCLUDE if main is None else main,
            **{str(SSHD_RANGE_POLICY.parent / name): value for name, value in (drop_ins or {}).items()},
        })

    def test_precedence_truth_table(self) -> None:
        for main in (
            self.INCLUDE,
            "  # Match User root\n# Include /etc/ssh/other.conf\n" + self.INCLUDE,
            '\t"iNcLuDe" = "/etc/ssh/sshd_config.d/*.conf"   # drop-ins\n',
            "include\t/etc/ssh/sshd_config.d/*.conf\nMatch User root\n",
            "Include=/etc/ssh/sshd_config.d/*.conf\n",
        ):
            with self.subTest(main=main):
                host = self.config_host(main=main, drop_ins={
                    "00-gideon-key-only.conf": "PasswordAuthentication no\n",
                    SSHD_RANGE_POLICY.name: "Match Address 198.51.100.0/25\nAllowGroups sudo\n",
                    "50-example.conf": "Match User root\nPermitRootLogin yes\n",
                    ".00-example.conf": "Match User root\nInclude /etc/ssh/other.conf\n",
                    "00-example.conf.old": "Match User root\nInclude /etc/ssh/other.conf\n",
                })
                self.assertIsNone(ssh_range_precedence(host))
                self.assertIsNone(ssh_range_allowgroups(host))
                for name in (SSHD_RANGE_POLICY.name, ".00-example.conf", "00-example.conf.old"):
                    self.assertNotIn(("read_text", str(SSHD_RANGE_POLICY.parent / name)), host.calls)

        for main, reason in (
            ("PasswordAuthentication no\n", "first Include or Match"),
            ("Include /etc/ssh/other.conf\n" + self.INCLUDE, "first Include or Match"),
            ('"mAtCh"\tUser root\n' + self.INCLUDE, "first Include or Match"),
            ("Include /etc/ssh/sshd_config.d/*.conf /etc/ssh/other.conf\n", "alone"),
            ("Include /etc/ssh/sshd_config.d/*.conf#suffix\n", "alone"),
            (self.INCLUDE + '"INCLUDE"=/etc/ssh/other.conf\n', "additional Include"),
        ):
            for reader in (ssh_range_precedence, ssh_root_login_problem):
                with self.subTest(main=main, reader=reader.__name__):
                    problem = reader(self.config_host(main=main))
                    self.assertIsInstance(problem, SshdConfigProblem)
                    assert problem is not None
                    self.assertEqual(problem.path, Path(self.CONFIG))
                    self.assertIn(reason, problem.reason)
                    self.assertNotIn("User root", problem.reason)

        for name, text, reason in (
            ("00-example.conf", "Match Address 198.51.100.32/27\nPermitRootLogin yes\n", "Match block"),
            ("00-example.conf", '\t"mAtCh"=User root\nPermitRootLogin yes\n', "Match block"),
            ("00-example.conf", "MATCH\tUser root\n", "Match block"),
            ("50-example.conf", "Include\t/etc/ssh/other.conf\n", "Include"),
            ("50-example.conf", '\t"InClUdE" = /etc/ssh/other.conf\n', "Include"),
        ):
            with self.subTest(name=name, text=text):
                problem = ssh_range_precedence(self.config_host(drop_ins={name: text}))
                self.assertIsInstance(problem, SshdConfigProblem)
                assert problem is not None
                self.assertEqual(problem.path, SSHD_RANGE_POLICY.parent / name)
                self.assertIn(reason, problem.reason)
                self.assertNotIn("198.51.100.32", problem.reason)

    def test_allowgroups_truth_table(self) -> None:
        for main, drop_ins, expected_path in (
            (
                self.INCLUDE + "AllowGroups example-group\nMatch User root\nDenyGroups example-group\n",
                {}, None,
            ),
            (
                self.INCLUDE + 'Match User root\n  "aLlOwGrOuPs"=example-group\n',
                {}, Path(self.CONFIG),
            ),
            (
                self.INCLUDE,
                {"50-example.conf": "AllowGroups example-group\nMatch User root\nAllowUsers alice\n"},
                None,
            ),
            (
                self.INCLUDE,
                {"50-example.conf": "Match User root\nAllowGroups\texample-group\n"},
                SSHD_RANGE_POLICY.parent / "50-example.conf",
            ),
            (
                self.INCLUDE,
                {"50-example.conf": '"Match" = User root\n"AllowGroups"\texample-group\n'},
                SSHD_RANGE_POLICY.parent / "50-example.conf",
            ),
            (
                self.INCLUDE,
                {
                    "50-example.conf": "Match User root\n# AllowGroups example-group\n",
                    "60-example.conf": "AllowGroups example-group\n",
                },
                None,
            ),
            (
                self.INCLUDE,
                {
                    "50-example.conf": "Match User root\n",
                    ".00-example.conf": "Match User root\nAllowGroups example-group\n",
                    "00-example.txt": "Match User root\nAllowGroups example-group\n",
                },
                None,
            ),
        ):
            with self.subTest(main=main, drop_ins=drop_ins):
                host = self.config_host(main=main, drop_ins=drop_ins)
                problem = ssh_range_allowgroups(host)
                if expected_path is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIsInstance(problem, SshdConfigProblem)
                    assert problem is not None
                    self.assertEqual(problem.path, expected_path)
                    self.assertIn("AllowGroups", problem.reason)

    def test_root_login_match_values(self) -> None:
        criteria = "User fictitious-admin Address 198.51.100.7"
        for directive, value, path in product(
            ('PermitRootLogin {}', '  "pErMiTrOoTlOgIn" = "{}" # fictitious comment', 'PermitRootLogin={}'),
            ("no", "yes", "forced-commands-only", "prohibit-password", "without-password"),
            (Path(self.CONFIG), SSHD_RANGE_POLICY.parent / "00-example.conf", SSHD_RANGE_POLICY.parent / "50-example.conf"),
        ):
            with self.subTest(directive=directive, value=value, path=path):
                block = f"Match {criteria}\n{directive.format(value)}\n"
                host = self.config_host(
                    main=self.INCLUDE + block if path == Path(self.CONFIG) else self.INCLUDE,
                    drop_ins={} if path == Path(self.CONFIG) else {path.name: block},
                )
                problem = ssh_root_login_problem(host)
                if value == "no":
                    self.assertIsNone(problem)
                else:
                    assert problem is not None
                    self.assertEqual(problem.path, path)
                    self.assertIn(f"PermitRootLogin {value}", problem.reason)
                    self.assertIn("Match block", problem.reason)
                    for sensitive in (criteria, "fictitious-admin", "198.51.100.7", "fictitious comment"):
                        self.assertNotIn(sensitive, problem.reason)

    def test_root_login_reader_accepts_global_values_and_stock_include(self) -> None:
        for include in (self.INCLUDE, ' "Include" = "/etc/ssh/sshd_config.d/*.conf" # drop-ins\n',
                        "Include=/etc/ssh/sshd_config.d/*.conf\n"):
            with self.subTest(include=include):
                host = self.config_host(main=include + "PermitRootLogin yes\nMatch User fictitious-admin\n", drop_ins={
                    "00-example.conf": "PermitRootLogin forced-commands-only\nMatch User fictitious-admin\n",
                    "50-example.conf": "PermitRootLogin prohibit-password\n",
                    ".00-example.conf": "Match all\nPermitRootLogin yes\n",
                    "00-example.conf.old": "Match all\nPermitRootLogin yes\n",
                })
                self.assertIsNone(ssh_root_login_problem(host))

    def test_root_login_reader_includes_ssh_only_drop_in(self) -> None:
        policy = ssh_range_policy_text(self.RANGES)
        assert policy is not None
        host = self.config_host(drop_ins={SSHD_RANGE_POLICY.name: policy})
        self.assertIsNone(ssh_root_login_problem(host))
        self.assertIn(("read_text", str(SSHD_RANGE_POLICY)), host.calls)
        host.files[str(SSHD_RANGE_POLICY)] = policy.replace("PermitRootLogin no", "PermitRootLogin yes")
        problem = ssh_root_login_problem(host)
        assert problem is not None
        self.assertEqual(problem.path, SSHD_RANGE_POLICY)
        self.assertIn("PermitRootLogin yes", problem.reason)
        self.assertNotIn("Match Address", problem.reason)
        for network in self.RANGES:
            self.assertNotIn(network.split("/")[0], problem.reason)

    def test_root_login_reader_refuses_include_in_drop_in(self) -> None:
        for name, text in product(
            ("00-example.conf", "50-example.conf", SSHD_RANGE_POLICY.name),
            ("Include /etc/ssh/other.conf\n", 'Match User fictitious-admin Address 198.51.100.7\n"Include"=/etc/ssh/other.conf\n'),
        ):
            with self.subTest(name=name, text=text):
                problem = ssh_root_login_problem(self.config_host(drop_ins={name: text}))
                assert problem is not None
                self.assertEqual(problem.path, SSHD_RANGE_POLICY.parent / name)
                self.assertIn("Include", problem.reason)
                self.assertNotIn("fictitious-admin", problem.reason)
                self.assertNotIn("198.51.100.7", problem.reason)

    def test_file_readers_use_first_refusal_in_name_order(self) -> None:
        for reader, text in (
            (ssh_range_precedence, "Match User root\n"),
            (ssh_range_allowgroups, "Match User root\nAllowGroups example-group\n"),
            (ssh_root_login_problem, "Match User root\nPermitRootLogin yes\n"),
        ):
            with self.subTest(reader=reader.__name__):
                host = self.config_host(drop_ins={"00-b.conf": text, "00-A.conf": text})
                problem = reader(host)
                assert problem is not None
                self.assertEqual(problem.path, SSHD_RANGE_POLICY.parent / "00-A.conf")

    def test_file_readers_refuse_unreadable_configuration(self) -> None:
        for reader in (ssh_range_precedence, ssh_range_allowgroups, ssh_root_login_problem):
            with self.subTest(reader=reader.__name__, path=self.CONFIG):
                problem = reader(FakeHost())
                assert problem is not None
                self.assertEqual(problem.path, Path(self.CONFIG))
                self.assertIn("cannot read", problem.reason)
            with self.subTest(reader=reader.__name__, path=SSHD_RANGE_POLICY.parent):
                host: FakeHost = PermissionErrorHost(SSHD_RANGE_POLICY.parent, files={self.CONFIG: self.INCLUDE})
                problem = reader(host)
                assert problem is not None
                self.assertEqual(problem.path, SSHD_RANGE_POLICY.parent)
                self.assertIn("cannot read", problem.reason)
            for error in (PermissionError("fictitious read error"), UnicodeError("fictitious decoding error")):
                with self.subTest(reader=reader.__name__, error=error):
                    host = self.config_host()
                    path = SSHD_RANGE_POLICY.parent / "50-example.conf"
                    with patch.object(host, "listdir", return_value=[path.name]), patch.object(
                        host, "read_text", side_effect=[self.INCLUDE, error]
                    ):
                        problem = reader(host)
                    assert problem is not None
                    self.assertEqual(problem.path, path)
                    self.assertIn("cannot read", problem.reason)
                    self.assertNotIn(str(error), problem.reason)

    def test_rate_limit_truth_table(self) -> None:
        for values in (
            [], ["no"], ["authfail:0 noauth:1"], ["crash:123"], ["authfail:bad noauth:1"],
            ["authfail:5"], ["authfail:5 noauth:0"], ["authfail:5 noauth:bad"],
        ):
            with self.subTest(penalties=values):
                settings = {"persourcepenalties": values} if values else {}
                self.assertEqual(ssh_range_rate_limit(settings, self.RANGES), "persourcepenalties")
        penalties = {
            "persourcepenalties": ["crash:123 authfail:17 noauth:19"], "persourcenetblocksize": ["32:128"],
        }
        for blocks in ([], ["24:128"], ["0:128"], ["bad"], ["32:128", "24:128"]):
            with self.subTest(netblocks=blocks):
                settings = {**penalties, "persourcenetblocksize": blocks}
                self.assertEqual(ssh_range_rate_limit(settings, self.RANGES), "persourcenetblocksize")
        for exemptions, expected in (
            ([], None),
            (["none"], None),
            (["192.0.2.7,198.51.100.128/25,2001:db8::/32"], None),
            (["198.51.100.7"], "persourcepenaltyexemptlist"),
            (["203.0.113.0/24"], "persourcepenaltyexemptlist"),
            (["192.0.2.0/24,203.0.113.32/27"], "persourcepenaltyexemptlist"),
            (["198.51.100.7/32"], "persourcepenaltyexemptlist"),
            (["not-an-address"], "persourcepenaltyexemptlist"),
            (["192.0.2.*"], "persourcepenaltyexemptlist"),
            (["2001:db8::1%*"], "persourcepenaltyexemptlist"),
            (["!192.0.2.7"], "persourcepenaltyexemptlist"),
            (["192.0.2.7,not-an-address"], "persourcepenaltyexemptlist"),
        ):
            with self.subTest(exemptions=exemptions):
                settings = {**penalties, "persourcepenaltyexemptlist": exemptions} if exemptions else penalties
                self.assertEqual(ssh_range_rate_limit(settings, self.RANGES), expected)

    def test_configuration_test_returns_status_only(self) -> None:
        argv = ("sshd", "-t")
        for status in (0, 255):
            with self.subTest(status=status):
                host = FakeHost(commands={argv: subprocess.CompletedProcess(argv, status, "", "bad line: 198.51.100.7")})
                self.assertEqual(sshd_config_test(host), status)
                self.assertEqual(host.calls, [("run", (argv, False))])
        with patch.object(host, "run", side_effect=OSError("198.51.100.7")) as run:
            self.assertEqual(sshd_config_test(host), 126)
            run.assert_called_once_with(argv)


def disk_devices(*, data_children: list[dict[str, object]] | None = None) -> list[dict[str, object]]:
    return [
        {
            "name": "sda",
            "type": "disk",
            "size": 1600000000000,
            "wwn": "os-wwn",
            "fstype": None,
            "mountpoint": None,
            "pkname": None,
            "children": [
                {
                    "name": "vg-root",
                    "type": "lvm",
                    "size": 50000000000,
                    "wwn": None,
                    "fstype": "ext4",
                    "mountpoint": "/",
                    "pkname": "sda",
                },
                {
                    "name": "vg-docker",
                    "type": "lvm",
                    "size": 50000000000,
                    "wwn": None,
                    "fstype": "ext4",
                    "mountpoint": "/var/lib/docker",
                    "pkname": "sda",
                },
                {
                    "name": "vg-swap",
                    "type": "lvm",
                    "size": 16000000000,
                    "wwn": None,
                    "fstype": "swap",
                    "mountpoint": "[SWAP]",
                    "pkname": "sda",
                },
            ],
        },
        {
            "name": "sdb",
            "type": "disk",
            "size": 8730000000000,
            "wwn": "data-wwn",
            "fstype": None,
            "mountpoint": None,
            "pkname": None,
            "children": data_children or [],
        },
    ]


def disk_host(
    devices: list[dict[str, object]],
    *,
    commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
    files: Mapping[str, str] | None = None,
    stats: Mapping[str, os.stat_result] | None = None,
) -> FakeHost:
    all_commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
        ("lsblk", "-J", "-b", "-o", "NAME,TYPE,SIZE,WWN,FSTYPE,MOUNTPOINT,PKNAME"): completed(
            ("lsblk", "-J", "-b", "-o", "NAME,TYPE,SIZE,WWN,FSTYPE,MOUNTPOINT,PKNAME"),
            json.dumps({"blockdevices": devices}),
        ),
        ("wipefs", "-n", "/dev/sdb"): completed(("wipefs", "-n", "/dev/sdb")),
    }
    all_commands.update(commands or {})
    return FakeHost(commands=all_commands, files=files, stats=stats)


def disk_command_output(
    command: Sequence[str], output: str
) -> tuple[tuple[str, ...], subprocess.CompletedProcess[str]]:
    return tuple(command), completed(command, output)


def add_data_directory(host: FakeHost, names: Sequence[str] = ()) -> None:
    host.stats["/data"] = directory_stat(0o755)
    host.files.update({f"/data/{name}": "" for name in names})


_GIDEON_UID = 998
_GIDEON_GID = 998
_DIRECTORY_OWNERS = {
    "root": (0, 0),
    "gideon": (_GIDEON_UID, _GIDEON_GID),
    "opensearch": (OPENSEARCH_UID, OPENSEARCH_GID),
    "prometheus": (PROMETHEUS_UID, PROMETHEUS_GID),
    "grafana": (GRAFANA_UID, GRAFANA_GID),
    "loki": (10001, 10001),
    parse.PARSE_IMAGE_NAME: (parse.PARSE_UID, parse.PARSE_GID),
}


def data_volume_floor_bytes() -> int:
    selected = context(FakeHost())
    assert selected.site is not None and selected.models is not None
    profile = select_profile(selected.models, selected.site.hardware_profile)
    assert not isinstance(profile, Problem)
    return profile.requires.data_volume_gb * GIGABYTE


def mounted_reply(
    source: str, fstype: str, size_bytes: int
) -> tuple[tuple[str, ...], subprocess.CompletedProcess[str]]:
    findmnt = (
        "findmnt", "-rn", "-b", "-o", "TARGET,SOURCE,FSTYPE,SIZE", "--mountpoint", "/data"
    )
    return findmnt, completed(findmnt, f"/data {source} {fstype} {size_bytes}\n")


def mounted_disk_host(
    source: str,
    fstype: str,
    size_bytes: int,
) -> FakeHost:
    passwd = ("getent", "passwd", "gideon")
    findmnt, reply = mounted_reply(source, fstype, size_bytes)
    host = disk_host(
        disk_devices(),
        commands={
            findmnt: reply,
            passwd: completed(
                passwd,
                f"gideon:x:{_GIDEON_UID}:{_GIDEON_GID}::/nonexistent:/usr/sbin/nologin\n",
            ),
        },
    )
    add_data_directory(host)
    return host


def populate_data_directories(host: FakeHost) -> None:
    for directory in _DATA_DIRS:
        uid, gid = _DIRECTORY_OWNERS[directory.owner]
        host.stats[str(Path("/data") / directory.relative_path)] = directory_stat(
            directory.mode, uid, gid
        )


def image_user_ids(image: str) -> tuple[int, int]:
    """Read the user and group created and selected by the image's Dockerfile."""

    dockerfile = (ROOT / "images" / image / "Dockerfile").read_text()
    group = re.search(r"\bgroupadd --gid (\d+) gideon\b", dockerfile)
    user = re.search(r"\buseradd --uid (\d+) --gid (\d+) [^\n]*\bgideon\b", dockerfile)
    assert group is not None and user is not None
    assert group[1] == user[2]
    assert re.search(r"^USER gideon$", dockerfile, re.MULTILINE)
    return int(user[1]), int(user[2])


class DiskLayoutStepTests(unittest.TestCase):
    def test_import_home_is_created_private_to_root_and_drift_is_repaired(self) -> None:
        home = str(importwalk.IMPORT_HOME)
        self.assertEqual(data_directory_permissions(home), (0, 0, 0o700))
        step = DiskLayoutStep()
        for state, detail in (
            (None, "is missing"),
            (directory_stat(0o750), "mode is not 0700"),
            (directory_stat(0o700, _GIDEON_UID, _GIDEON_GID), "is not owned by root"),
        ):
            with self.subTest(detail=detail):
                host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
                populate_data_directories(host)
                if state is None:
                    del host.stats[home]
                else:
                    host.stats[home] = state
                ctx = context(host)
                drift = step.check(ctx)
                self.assertEqual(drift.disposition, Disposition.DRIFT)
                self.assertEqual(drift.detail, f"directory {home} {detail}")
                step.apply(ctx)
                self.assertIn(("mkdir", (home, 0o700, False, True)), host.calls)
                self.assertIn(("chmod", (home, 0o700)), host.calls)
                self.assertIn(("chown", (home, 0, 0)), host.calls)

    def test_opensearch_data_root_permissions_match_the_layout(self) -> None:
        row = next(directory for directory in _DATA_DIRS
                   if DATA_MOUNT / directory.relative_path == Path(OPENSEARCH_DATA_ROOT))
        uid, gid = _owner_ids(_GIDEON_UID, _GIDEON_GID)[row.owner]
        self.assertEqual(opensearch_data_root_permissions(), (uid, gid, row.mode))

    def test_loki_layout_matches_the_image_user(self) -> None:
        row = next(directory for directory in _DATA_DIRS
                   if directory.relative_path == "observability/loki")
        self.assertEqual((row.owner, row.mode), ("loki", 0o700))
        self.assertEqual(_owner_ids(_GIDEON_UID, _GIDEON_GID)[row.owner], (10001, 10001))

    def test_parse_spool_layout_matches_the_image_user(self) -> None:
        uid, gid = image_user_ids(parse.PARSE_IMAGE_NAME)
        self.assertEqual((uid, gid), image_user_ids("gideon"))
        layout = {
            DATA_MOUNT / row.relative_path: (row.owner, row.mode)
            for row in _DATA_DIRS
        }
        self.assertEqual(
            {path: row for path, row in layout.items() if path.is_relative_to(parse.PARSE_SPOOL_ROOT)},
            {
                parse.PARSE_SPOOL_ROOT: ("root", 0o755),
                **dict.fromkeys(
                    (*parse.parse_spool_paths(), parse.PARSE_CLIENT_DIRECTORY),
                    (parse.PARSE_IMAGE_NAME, 0o700),
                ),
            },
        )
        self.assertEqual(data_directory_permissions(parse.PARSE_SPOOL_ROOT), (0, 0, 0o755))
        for path in (*parse.parse_spool_paths(), parse.PARSE_CLIENT_DIRECTORY):
            with self.subTest(path=path):
                self.assertEqual(data_directory_permissions(path), (uid, gid, 0o700))

    def test_sibling_project_directories_are_root_owned(self) -> None:
        layout = {
            str(DATA_MOUNT / directory.relative_path): (directory.owner, directory.mode)
            for directory in _DATA_DIRS
        }
        self.assertEqual(layout[DRILL_ROOT], ("root", 0o700))
        self.assertEqual(layout[CI_ROOT], ("root", 0o755))
        self.assertEqual(_owner_ids(_GIDEON_UID, _GIDEON_GID)["root"], (0, 0))

    def test_frontend_is_root_owned_and_staging_keeps_its_owner(self) -> None:
        self.assertEqual(data_directory_permissions(OWUI_DATA_DIR), (0, 0, 0o700))
        ids = (_GIDEON_UID, _GIDEON_GID)
        self.assertEqual(data_directory_permissions(backupset.STAGING, gideon_ids=ids), (*ids, 0o750))

    def test_existing_root_owned_frontend_is_closed_without_announcing_an_owner_change(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        populate_data_directories(host)
        host.stats[OWUI_DATA_DIR] = directory_stat(0o755)
        step = DiskLayoutStep()
        ctx = context(host)
        drift = step.check(ctx)
        self.assertEqual(drift.disposition, Disposition.DRIFT)
        self.assertEqual(drift.detail, f"directory {OWUI_DATA_DIR} mode is not 0700")
        self.assertIsNone(step.apply(ctx))
        self.assertIn(("chmod", (OWUI_DATA_DIR, 0o700)), host.calls)

    def test_data_directories_are_top_level_in_layout_order(self) -> None:
        names = data_directories()
        self.assertEqual(
            names,
            ("fast", "bulk", "work", parse.PARSE_SPOOL_ROOT.name, "models", "registry",
             importwalk.IMPORT_HOME.name, "drill", "ci", "backup-staging", "acceptance", "observability"),
        )
        self.assertEqual(len(names), len(set(names)))
        managed = tuple(directory.relative_path for directory in _DATA_DIRS)
        self.assertEqual(
            managed[1:5],
            (
                "fast/qdrant",
                "fast/qdrant-snapshots",
                "fast/opensearch",
                "fast/opensearch-snapshots",
            ),
        )

    def test_occupied_unmounted_data_refuses_with_sorted_top_level_names(self) -> None:
        names = ("omega", ".local", "alpha")
        host = disk_host(disk_devices())
        add_data_directory(host, names)

        result = DiskLayoutStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            result.detail,
            f"/data is not a mount point and holds 3 entries: {', '.join(sorted(names))}",
        )
        self.assertIn("docs/runbooks/install-upgrade.md §8", result.fix)
        self.assertIn("re-run provision", result.fix)

    def test_occupied_data_caps_reported_names_but_keeps_total(self) -> None:
        names = tuple(f"entry-{index:02d}" for index in reversed(range(12)))
        host = disk_host(disk_devices())
        add_data_directory(host, names)

        result = DiskLayoutStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            result.detail,
            "/data is not a mount point and holds 12 entries: "
            f"{', '.join(sorted(names)[:10])}, and 2 more",
        )
        self.assertNotIn(sorted(names)[10], result.detail)
        self.assertNotIn(sorted(names)[11], result.detail)

    def test_one_occupied_data_entry_uses_singular(self) -> None:
        host = disk_host(disk_devices())
        add_data_directory(host, ("only-entry",))

        result = DiskLayoutStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            result.detail,
            "/data is not a mount point and holds 1 entry: only-entry",
        )

    def test_occupied_data_apply_refuses_before_any_disk_mutation(self) -> None:
        host = disk_host(disk_devices())
        add_data_directory(host, ("client-data",))
        step = DiskLayoutStep()
        check = step.check(context(host))

        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))

        self.assertEqual(raised.exception.detail, check.detail)
        self.assertEqual(raised.exception.fix, check.fix)
        self.assertEqual(
            [
                call
                for call in host.calls
                if call[0] == "run"
                and isinstance(call[1], tuple)
                and isinstance(call[1][0], tuple)
                and call[1][0][0]
                in {"pvcreate", "vgcreate", "lvcreate", "mkfs.xfs", "mount"}
            ],
            [],
        )
        self.assertEqual(
            [call for call in host.calls if call[0] in {"write_text", "mkdir"}],
            [],
        )

    def test_absent_and_empty_data_keep_pv_missing_drift(self) -> None:
        for present in (False, True):
            with self.subTest(data_directory_present=present):
                host = disk_host(disk_devices())
                if present:
                    add_data_directory(host)

                result = DiskLayoutStep().check(context(host))

                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertEqual(result.detail, "the data disk PV is missing")

    def test_complete_unmounted_volume_with_occupied_data_refuses(self) -> None:
        devices = disk_devices(
            data_children=[
                {
                    "name": "sdb1",
                    "type": "part",
                    "size": 8730000000000,
                    "wwn": None,
                    "fstype": "LVM2_member",
                    "mountpoint": None,
                    "pkname": "sdb",
                }
            ]
        )
        uuid = "fictitious-data-uuid"
        commands = dict(
            [
                disk_command_output(
                    ("pvs", "--reportformat", "json", "-o", "pv_name,vg_name"),
                    '{"report":[{"pv":[{"pv_name":"/dev/sdb","vg_name":"vg_data"}]}]}',
                ),
                disk_command_output(
                    ("vgs", "--reportformat", "json", "--units", "b", "-o", "vg_name,vg_size"),
                    '{"report":[{"vg":[{"vg_name":"vg_data","vg_size":"8730000000000B"}]}]}',
                ),
                disk_command_output(
                    ("lvs", "--reportformat", "json", "-o", "lv_name,vg_name,lv_path"),
                    '{"report":[{"lv":[{"lv_name":"data","vg_name":"vg_data","lv_path":"/dev/vg_data/data"}]}]}',
                ),
                disk_command_output(
                    ("blkid", "-o", "value", "-s", "TYPE", "/dev/vg_data/data"),
                    "xfs\n",
                ),
                disk_command_output(
                    ("blkid", "-o", "value", "-s", "UUID", "/dev/vg_data/data"),
                    f"{uuid}\n",
                ),
            ]
        )
        host = disk_host(
            devices,
            commands=commands,
            files={
                "/etc/fstab": (
                    "# GIDEON BEGIN provision:disk-layout\n"
                    f"UUID={uuid} /data xfs defaults,nofail 0 2\n"
                    "# GIDEON END provision:disk-layout\n"
                )
            },
        )
        step = DiskLayoutStep()
        unoccupied = step.check(context(host))
        self.assertEqual(unoccupied.disposition, Disposition.DRIFT)
        self.assertEqual(unoccupied.detail, "/data is not mounted")

        add_data_directory(host, ("client-data",))
        occupied = step.check(context(host))
        self.assertEqual(occupied.disposition, Disposition.UNFIXABLE)
        self.assertIn("client-data", occupied.detail)

    def test_unlistable_data_refuses_in_check_and_apply(self) -> None:
        permitted_commands = disk_host(disk_devices()).commands
        permission_denied = PermissionErrorHost("/data", commands=permitted_commands)
        add_data_directory(permission_denied, ("client-data",))
        data_file = disk_host(disk_devices(), files={"/data": "regular file"})

        for host in (permission_denied, data_file):
            with self.subTest(host=type(host).__name__):
                step = DiskLayoutStep()
                result = step.check(context(host))
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn("cannot list /data", result.detail)
                self.assertIn("Make /data a directory", result.fix)

                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, result.detail)
                self.assertEqual(raised.exception.fix, result.fix)
                self.assertNotIn("pvcreate", [run[0][0] for run in host.runs])

    def test_mounted_data_does_not_list_its_entries(self) -> None:
        findmnt = (
            "findmnt", "-rn", "-b", "-o", "TARGET,SOURCE,FSTYPE,SIZE", "--mountpoint", "/data"
        )
        host = disk_host(
            disk_devices(),
            commands={findmnt: completed(findmnt, "/data /dev/mapper/vg_data-data xfs 8464103374848\n")},
        )
        add_data_directory(host, ("client-data",))

        result = DiskLayoutStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertEqual(result.detail, "the data disk PV is missing")
        self.assertNotIn(("listdir", "/data"), host.calls)
        self.assertEqual([run[0] for run in host.runs].count(findmnt), 1)

    def test_foreign_xfs_and_ext4_mounts_converge_directories_at_floor(self) -> None:
        floor_bytes = data_volume_floor_bytes()
        source = "/dev/office-data"
        step = DiskLayoutStep()
        for fstype in ("xfs", "ext4"):
            with self.subTest(fstype=fstype):
                host = mounted_disk_host(source, fstype, floor_bytes)
                missing = step.check(context(host))
                self.assertEqual(missing.disposition, Disposition.DRIFT)
                self.assertIn("directory /data/fast is missing", missing.detail)

                populate_data_directories(host)
                current = step.check(context(host))
                self.assertEqual(current.disposition, Disposition.CONVERGED)
                self.assertIn("data layout is current; accepted /data mount", current.detail)
                self.assertIn(source, current.detail)
                self.assertIn(fstype, current.detail)
                self.assertIn(format_gb(floor_bytes), current.detail)
                self.assertNotIn(("listdir", "/data"), host.calls)

    def test_foreign_mount_apply_makes_only_data_directories(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        step = DiskLayoutStep()
        self.assertIsNone(step.apply(context(host)))

        expected: list[tuple[str, object]] = []
        for directory in _DATA_DIRS:
            path = str(Path("/data") / directory.relative_path)
            uid, gid = _DIRECTORY_OWNERS[directory.owner]
            expected.extend(
                [
                    ("mkdir", (path, directory.mode, False, True)),
                    ("chmod", (path, directory.mode)),
                    ("chown", (path, uid, gid)),
                ]
            )
        mutations = [
            call for call in host.calls
            if call[0] in {"mkdir", "chmod", "chown", "write_text", "unlink"}
        ]
        self.assertEqual(mutations, expected)
        self.assertNotIn(("mkdir", ("/data", 0o755, False, True)), host.calls)
        self.assertTrue({run[0][0] for run in host.runs} <= {"lsblk", "findmnt", "getent"})
        self.assertNotIn(("read_text", "/etc/fstab"), host.calls)
        self.assertFalse(any(call[0] == "write_text" for call in host.calls))

    def test_foreign_mount_apply_reowns_and_announces_existing_sibling_directories(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        populate_data_directories(host)
        for path in (DRILL_ROOT, CI_ROOT):
            _, _, mode = data_directory_permissions(path)
            host.stats[path] = directory_stat(mode, _GIDEON_UID, _GIDEON_GID)
        step = DiskLayoutStep()
        ctx = context(host)

        drift = step.check(ctx)
        self.assertEqual(drift.disposition, Disposition.DRIFT)
        self.assertEqual(drift.detail, f"directory {DRILL_ROOT} is not owned by root")
        self.assertIn("Re-run provision", drift.fix)
        self.assertNotIn("gideon", drift.fix)

        announcement = step.apply(ctx)

        self.assertIn(("chown", (DRILL_ROOT, 0, 0)), host.calls)
        self.assertIn(("chown", (CI_ROOT, 0, 0)), host.calls)
        previous_ids = f"{_GIDEON_UID}:{_GIDEON_GID}"
        self.assertEqual(
            announcement,
            f"Re-owned {DRILL_ROOT} to root (previously {previous_ids}), "
            f"{CI_ROOT} to root (previously {previous_ids})",
        )

    def test_foreign_mount_apply_does_not_announce_current_owners(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        populate_data_directories(host)
        self.assertIsNone(DiskLayoutStep().apply(context(host)))

    def test_foreign_mount_apply_refuses_unreadable_directory_before_mutation(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        populate_data_directories(host)
        del host.stats[CI_ROOT]
        self.assertFalse(host.exists(CI_ROOT))
        read_stat = host.stat

        def unreadable_ci_stat(path: PathLike) -> os.stat_result:
            if os.fspath(path) == CI_ROOT:
                raise PermissionError("access denied")
            return read_stat(path)

        with (
            patch.object(host, "stat", side_effect=unreadable_ci_stat),
            self.assertRaises(StepFailure) as raised,
        ):
            DiskLayoutStep().apply(context(host))

        self.assertEqual(raised.exception.detail, f"cannot inspect {CI_ROOT}: access denied")
        self.assertEqual(raised.exception.fix, f"Restore access to {CI_ROOT}, then re-run provision.")
        self.assertFalse(any(call[0] in {"mkdir", "chmod", "chown"} for call in host.calls))

    def test_foreign_mount_size_and_type_shortfalls_refuse_without_mutation(self) -> None:
        floor_bytes = data_volume_floor_bytes()
        source = "/dev/office-data"
        for fstype, size_bytes in (("xfs", floor_bytes - 1), ("btrfs", floor_bytes)):
            with self.subTest(fstype=fstype):
                host = mounted_disk_host(source, fstype, size_bytes)
                step = DiskLayoutStep()
                result = step.check(context(host))
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                for value in (
                    "/data mount", source, fstype,
                    f"{size_bytes} bytes ({format_gb(size_bytes)})",
                    f"{floor_bytes // GIGABYTE} GB",
                ):
                    self.assertIn(value, result.detail)
                self.assertIn("docs/runbooks/install-upgrade.md §10", result.fix)

                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(
                    (raised.exception.detail, raised.exception.fix),
                    (result.detail, result.fix),
                )
                self.assertEqual(
                    [call for call in host.calls
                     if call[0] in {"mkdir", "chmod", "chown", "write_text", "unlink"}],
                    [],
                )
                self.assertTrue({run[0][0] for run in host.runs} <= {"lsblk", "findmnt", "getent"})

    def test_foreign_mount_without_site_waits_for_profile(self) -> None:
        source = "/dev/office-data"
        host = mounted_disk_host(source, "ext4", data_volume_floor_bytes())
        step = DiskLayoutStep()
        result = step.check(context(host, no_site=True))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn(source, result.detail)
        self.assertIn("ext4", result.detail)
        self.assertIn(format_gb(data_volume_floor_bytes()), result.detail)
        self.assertIn("site file names the profile", result.detail)
        self.assertEqual(result.fix, SITE_MISSING_FIX)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host, no_site=True))
        self.assertEqual(
            (raised.exception.detail, raised.exception.fix),
            (result.detail, result.fix),
        )
        self.assertFalse(any(call[0] in {"mkdir", "chmod", "chown", "write_text"}
                             for call in host.calls))

    def test_no_gpu_context_skips_mount_floor_but_still_checks_type(self) -> None:
        below_floor = data_volume_floor_bytes() - 1
        step = DiskLayoutStep()
        host = mounted_disk_host("/dev/office-data", "xfs", below_floor)
        self.assertNotIn("/etc/gideon/no-gpu", host.files)
        self.assertEqual(step.check(context(host, no_gpu=True)).disposition, Disposition.DRIFT)
        populate_data_directories(host)
        self.assertEqual(step.check(context(host, no_gpu=True)).disposition, Disposition.CONVERGED)

        wrong_type = mounted_disk_host("/dev/office-data", "btrfs", below_floor)
        self.assertEqual(
            step.check(context(wrong_type, no_gpu=True)).disposition,
            Disposition.UNFIXABLE,
        )

    def test_owned_mount_spellings_keep_the_gideon_disk_path(self) -> None:
        floor_bytes = data_volume_floor_bytes()
        for source in ("/dev/mapper/vg_data-data", "/dev/vg_data/data"):
            with self.subTest(source=source):
                blank = mounted_disk_host(source, "xfs", floor_bytes)
                result = DiskLayoutStep().check(context(blank))
                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertEqual(result.detail, "the data disk PV is missing")

                converged = baseline_host()
                findmnt, reply = mounted_reply(source, "xfs", floor_bytes)
                converged.commands[findmnt] = reply
                passwd = ("getent", "passwd", "gideon")
                converged.commands[passwd] = completed(
                    passwd,
                    f"gideon:x:{_GIDEON_UID}:{_GIDEON_GID}::/nonexistent:/usr/sbin/nologin\n",
                )
                add_data_directory(converged)
                populate_data_directories(converged)
                current = DiskLayoutStep().check(context(converged))
                self.assertEqual(current.disposition, Disposition.CONVERGED)
                self.assertEqual(current.detail, "data layout is current")

    def test_foreign_mount_bypasses_lvm_on_blank_second_disk(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        self.assertEqual(
            DiskLayoutStep().check(context(host)).disposition, Disposition.DRIFT
        )
        self.assertTrue({run[0][0] for run in host.runs} <= {"lsblk", "findmnt", "getent"})
        self.assertNotIn(("read_text", "/etc/fstab"), host.calls)

    def test_unreadable_mount_reply_refuses_check_and_apply(self) -> None:
        floor_bytes = data_volume_floor_bytes()
        for reply_text in (
            "/data /dev/office-data xfs\n",
            "/data /dev/office-data xfs not-a-size\n",
        ):
            with self.subTest(reply=reply_text):
                host = mounted_disk_host("/dev/office-data", "xfs", floor_bytes)
                findmnt, _ = mounted_reply("/dev/office-data", "xfs", floor_bytes)
                host.commands[findmnt] = completed(findmnt, reply_text)
                step = DiskLayoutStep()
                result = step.check(context(host))
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn("unreadable /data mount", result.detail)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(
                    (raised.exception.detail, raised.exception.fix),
                    (result.detail, result.fix),
                )
                self.assertFalse(any(call[0] in {"mkdir", "chmod", "chown", "write_text"}
                                     for call in host.calls))

    def test_foreign_mount_unknown_profile_uses_selector_refusal(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        selected = context(host)
        assert selected.site is not None and selected.models is not None
        site = replace(selected.site, hardware_profile="fictional-profile")
        problem = select_profile(selected.models, site.hardware_profile)
        assert isinstance(problem, Problem)
        step = DiskLayoutStep()
        result = step.check(context(host, site=site))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual((result.detail, result.fix), (problem.problem, problem.fix))
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host, site=site))
        self.assertEqual(
            (raised.exception.detail, raised.exception.fix),
            (result.detail, result.fix),
        )

    def test_foreign_mount_with_no_models_lock_refuses(self) -> None:
        host = mounted_disk_host("/dev/office-data", "xfs", data_volume_floor_bytes())
        step = DiskLayoutStep()
        result = step.check(context(host, models=None))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("models.lock was not loaded", result.detail)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host, models=None))
        self.assertEqual(
            (raised.exception.detail, raised.exception.fix),
            (result.detail, result.fix),
        )

    def test_blank_and_partial_gideon_disks_report_first_missing_state(self) -> None:
        blank = disk_host(disk_devices())
        blank_result = DiskLayoutStep().check(context(blank))
        self.assertEqual(blank_result.disposition, Disposition.DRIFT)
        self.assertIn("PV", blank_result.detail)

        partial_children = [
            {
                "name": "sdb1",
                "type": "part",
                "size": 8730000000000,
                "wwn": None,
                "fstype": "LVM2_member",
                "mountpoint": None,
                "pkname": "sdb",
            }
        ]
        pvs = '{"report":[{"pv":[{"pv_name":"/dev/sdb","vg_name":"vg_data"}]}]}'
        vgs = '{"report":[{"vg":[{"vg_name":"vg_data","vg_size":"8730000000000B"}]}]}'
        partial = disk_host(
            disk_devices(data_children=partial_children),
            commands=dict(
                [
                    disk_command_output(("pvs", "--reportformat", "json", "-o", "pv_name,vg_name"), pvs),
                    disk_command_output(
                        ("vgs", "--reportformat", "json", "--units", "b", "-o", "vg_name,vg_size"),
                        vgs,
                    ),
                ]
            ),
        )
        partial_result = DiskLayoutStep().check(context(partial))
        self.assertEqual(partial_result.disposition, Disposition.DRIFT)
        self.assertIn("LV", partial_result.detail)

    def test_foreign_disk_and_ambiguous_identification_never_mutate(self) -> None:
        foreign = disk_host(
            disk_devices(
                data_children=[
                    {
                        "name": "sdb1",
                        "type": "part",
                        "size": 8730000000000,
                        "wwn": None,
                        "fstype": "ext4",
                        "mountpoint": "/foreign",
                        "pkname": "sdb",
                    }
                ]
            )
        )
        result = DiskLayoutStep().check(context(foreign))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            [call for call in foreign.calls if call[0] in {"write_text", "unlink", "mkdir", "chmod", "chown"}],
            [],
        )

        zero = disk_host(disk_devices()[:1])
        zero_result = DiskLayoutStep().check(context(zero))
        self.assertEqual(zero_result.disposition, Disposition.UNFIXABLE)
        self.assertIn("(none)", zero_result.detail)

        devices = disk_devices()
        devices.append({
            "name": "sdc",
            "type": "disk",
            "size": 9000000000000,
            "wwn": "other-wwn",
            "fstype": None,
            "mountpoint": None,
            "pkname": None,
        })
        multiple = disk_host(devices)
        multiple_result = DiskLayoutStep().check(context(multiple))
        self.assertEqual(multiple_result.disposition, Disposition.UNFIXABLE)
        self.assertIn("sdb", multiple_result.detail)
        self.assertIn("sdc", multiple_result.detail)
        self.assertIn("other-wwn", multiple_result.detail)

        devices = disk_devices()
        devices[1]["size"] = devices[0]["size"]
        small = disk_host(devices)
        small_result = DiskLayoutStep().check(context(small))
        self.assertEqual(small_result.disposition, Disposition.UNFIXABLE)
        self.assertIn("wrong size class for the data-disk layout", small_result.detail)

    def test_wipefs_signature_and_missing_wwn_refuse_mutation(self) -> None:
        signed = disk_host(
            disk_devices(),
            commands={
                ("wipefs", "-n", "/dev/sdb"): completed(
                    ("wipefs", "-n", "/dev/sdb"),
                    "/dev/sdb: 8 bytes were erased at offset 0x218 (zfs_member)\n",
                )
            },
        )
        result = DiskLayoutStep().check(context(signed))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            [call for call in signed.calls if call[0] in {"write_text", "unlink", "mkdir", "chmod", "chown"}],
            [],
        )

        devices = disk_devices()
        devices[1]["wwn"] = None
        anonymous = disk_host(devices)
        result = DiskLayoutStep().check(context(anonymous))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("stable identity", result.detail)

    def test_vg_data_on_another_device_refuses(self) -> None:
        host = disk_host(
            disk_devices(),
            commands=dict(
                [
                    disk_command_output(
                        ("vgs", "--reportformat", "json", "--units", "b", "-o", "vg_name,vg_size"),
                        '{"report":[{"vg":[{"vg_name":"vg_data","vg_size":"8730000000000B"}]}]}',
                    ),
                ]
            ),
        )
        result = DiskLayoutStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("wrong device", result.detail)
        self.assertEqual(
            [call for call in host.calls if call[0] in {"write_text", "unlink", "mkdir", "chmod", "chown"}],
            [],
        )

    def test_fstab_rewrite_preserves_foreign_lines_and_recheck_converges(self) -> None:
        children = [
            {
                "name": "sdb1",
                "type": "part",
                "size": 8730000000000,
                "wwn": None,
                "fstype": "LVM2_member",
                "mountpoint": None,
                "pkname": "sdb",
            }
        ]
        commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = dict(
            [
                disk_command_output(
                    ("pvs", "--reportformat", "json", "-o", "pv_name,vg_name"),
                    '{"report":[{"pv":[{"pv_name":"/dev/sdb","vg_name":"vg_data"}]}]}',
                ),
                disk_command_output(
                    ("vgs", "--reportformat", "json", "--units", "b", "-o", "vg_name,vg_size"),
                    '{"report":[{"vg":[{"vg_name":"vg_data","vg_size":"8730000000000B"}]}]}',
                ),
                disk_command_output(
                    ("lvs", "--reportformat", "json", "-o", "lv_name,vg_name,lv_path"),
                    '{"report":[{"lv":[{"lv_name":"data","vg_name":"vg_data","lv_path":"/dev/vg_data/data"}]}]}',
                ),
                disk_command_output(
                    ("blkid", "-o", "value", "-s", "TYPE", "/dev/vg_data/data"),
                    "xfs\n",
                ),
                disk_command_output(
                    ("blkid", "-o", "value", "-s", "UUID", "/dev/vg_data/data"),
                    "uuid-data\n",
                ),
                disk_command_output(
                    ("findmnt", "-rn", "-b", "-o", "TARGET,SOURCE,FSTYPE,SIZE", "--mountpoint", "/data"),
                    "/data /dev/mapper/vg_data-data xfs 8464103374848\n",
                ),
                disk_command_output(
                    ("getent", "passwd", "gideon"),
                    "gideon:x:998:998::/nonexistent:/usr/sbin/nologin\n",
                ),
            ]
        )
        stale = (
            "# foreign line\n"
            "# /data was on /dev/vg_data/data during curtin installation\n"
            "/dev/foreign /foreign ext4 defaults 0 2\n"
            "/dev/vg_data/data /data xfs defaults 0 0\n"
            "# GIDEON BEGIN provision:disk-layout\n"
            "UUID=old /data xfs defaults 0 2\n"
            "# GIDEON END provision:disk-layout\n"
        )
        stats = {
            f"/data/{name}": os.stat_result((0o40755, 0, 0, 0, 998, 998, 0, 0, 0, 0, 0))
            for name in (
                "fast",
                "bulk",
                "work",
                "models",
                "registry",
                "acceptance",
                "observability",
            )
        }
        stats[OWUI_DATA_DIR] = directory_stat(0o700)
        stats[backupset.STAGING] = directory_stat(0o750, _GIDEON_UID, _GIDEON_GID)
        stats[DRILL_ROOT] = directory_stat(0o700)
        stats[str(importwalk.IMPORT_HOME)] = directory_stat(0o700)
        stats[CI_ROOT] = directory_stat(0o755)
        stats["/data/bulk/cas"] = os.stat_result(
            (0o42770, 0, 0, 0, 998, 998, 0, 0, 0, 0, 0)
        )
        stats[str(worker.SNAPSHOTS_ROOT)] = directory_stat(worker.DIR_MODE, 998, 998)
        stats[str(worker.WORK_ROOT)] = directory_stat(worker.DIR_MODE, 998, 998)
        stats[str(parse.PARSE_SPOOL_ROOT)] = directory_stat(parse.PARSE_SPOOL_ROOT_MODE)
        for directory in (*parse.parse_spool_paths(), parse.PARSE_CLIENT_DIRECTORY):
            stats[str(directory)] = directory_stat(parse.PARSE_PRIVATE_DIR_MODE, parse.PARSE_UID, parse.PARSE_GID)
        stats[QDRANT_DATA_ROOT] = os.stat_result(
            (0o40750, 0, 0, 0, 998, 998, 0, 0, 0, 0, 0)
        )
        stats[QDRANT_SNAPSHOTS_ROOT] = directory_stat(0o750, 998, 998)
        stats[OPENSEARCH_DATA_ROOT] = directory_stat(
            0o700, OPENSEARCH_UID, OPENSEARCH_GID
        )
        stats[OPENSEARCH_SNAPSHOTS_ROOT] = directory_stat(
            0o700, OPENSEARCH_UID, OPENSEARCH_GID
        )
        stats["/data/observability/prometheus"] = os.stat_result(
            (0o40750, 0, 0, 0, 65534, 65534, 0, 0, 0, 0)
        )
        stats["/data/observability/grafana"] = os.stat_result(
            (0o40750, 0, 0, 0, 472, 472, 0, 0, 0, 0)
        )
        stats[LOKI_DATA_ROOT] = directory_stat(0o700, 10001, 10001)
        host = disk_host(
            disk_devices(data_children=children),
            commands=commands,
            files={
                "/etc/fstab": stale,
                "/dev/disk/by-id/wwn-data-wwn": "",
            },
            stats=stats,
        )
        step = DiskLayoutStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        self.assertIsNone(step.apply(context(host)))
        self.assertEqual(
            host.files["/etc/fstab"],
            "# foreign line\n"
            "# /data was on /dev/vg_data/data during curtin installation\n"
            "/dev/foreign /foreign ext4 defaults 0 2\n"
            "# GIDEON BEGIN provision:disk-layout\n"
            "UUID=uuid-data /data xfs defaults,nofail 0 2\n"
            "# GIDEON END provision:disk-layout\n",
        )
        data_entries = [
            line
            for line in host.files["/etc/fstab"].splitlines()
            if not line.startswith("#") and line.split()[1:2] == ["/data"]
        ]
        self.assertEqual(len(data_entries), 1)
        recheck = step.check(context(host))
        self.assertEqual(recheck.disposition, Disposition.CONVERGED, recheck)
        self.assertIn(
            ("mkdir", (QDRANT_DATA_ROOT, 0o750, False, True)), host.calls
        )
        self.assertIn(("chmod", (QDRANT_DATA_ROOT, 0o750)), host.calls)
        self.assertIn(("chown", (QDRANT_DATA_ROOT, 998, 998)), host.calls)
        self.assertIn(("mkdir", (QDRANT_SNAPSHOTS_ROOT, 0o750, False, True)), host.calls)
        self.assertIn(("chmod", (QDRANT_SNAPSHOTS_ROOT, 0o750)), host.calls)
        self.assertIn(("chown", (QDRANT_SNAPSHOTS_ROOT, 998, 998)), host.calls)
        self.assertIn(("mkdir", (OPENSEARCH_DATA_ROOT, 0o700, False, True)), host.calls)
        self.assertIn(("chmod", (OPENSEARCH_DATA_ROOT, 0o700)), host.calls)
        self.assertIn(
            ("chown", (OPENSEARCH_DATA_ROOT, OPENSEARCH_UID, OPENSEARCH_GID)),
            host.calls,
        )
        self.assertIn(("mkdir", (OPENSEARCH_SNAPSHOTS_ROOT, 0o700, False, True)), host.calls)
        self.assertIn(("chmod", (OPENSEARCH_SNAPSHOTS_ROOT, 0o700)), host.calls)
        self.assertIn(
            ("chown", (OPENSEARCH_SNAPSHOTS_ROOT, OPENSEARCH_UID, OPENSEARCH_GID)),
            host.calls,
        )
        self.assertIn(("mkdir", (LOKI_DATA_ROOT, 0o700, False, True)), host.calls)
        self.assertIn(("chmod", (LOKI_DATA_ROOT, 0o700)), host.calls)
        self.assertIn(("chown", (LOKI_DATA_ROOT, 10001, 10001)), host.calls)
        correct_qdrant = host.stats.pop(QDRANT_DATA_ROOT)
        missing_qdrant = step.check(context(host))
        self.assertEqual(missing_qdrant.disposition, Disposition.DRIFT)
        self.assertIn(QDRANT_DATA_ROOT, missing_qdrant.detail)
        host.stats[QDRANT_DATA_ROOT] = directory_stat(0o755, 998, 998)
        wrong_qdrant_mode = step.check(context(host))
        self.assertEqual(wrong_qdrant_mode.disposition, Disposition.DRIFT)
        self.assertIn("0750", wrong_qdrant_mode.detail)
        host.stats[QDRANT_DATA_ROOT] = correct_qdrant
        correct_qdrant_snapshots = host.stats.pop(QDRANT_SNAPSHOTS_ROOT)
        missing_qdrant_snapshots = step.check(context(host))
        self.assertEqual(missing_qdrant_snapshots.disposition, Disposition.DRIFT)
        self.assertIn(QDRANT_SNAPSHOTS_ROOT, missing_qdrant_snapshots.detail)
        host.stats[QDRANT_SNAPSHOTS_ROOT] = directory_stat(0o755, 998, 998)
        wrong_qdrant_snapshots_mode = step.check(context(host))
        self.assertEqual(wrong_qdrant_snapshots_mode.disposition, Disposition.DRIFT)
        self.assertIn("0750", wrong_qdrant_snapshots_mode.detail)
        host.stats[QDRANT_SNAPSHOTS_ROOT] = correct_qdrant_snapshots
        correct_opensearch = host.stats.pop(OPENSEARCH_DATA_ROOT)
        missing_opensearch = step.check(context(host))
        self.assertEqual(missing_opensearch.disposition, Disposition.DRIFT)
        self.assertIn(OPENSEARCH_DATA_ROOT, missing_opensearch.detail)
        host.stats[OPENSEARCH_DATA_ROOT] = directory_stat(
            0o755, OPENSEARCH_UID, OPENSEARCH_GID
        )
        wrong_opensearch_mode = step.check(context(host))
        self.assertEqual(wrong_opensearch_mode.disposition, Disposition.DRIFT)
        self.assertIn("0700", wrong_opensearch_mode.detail)
        host.stats[OPENSEARCH_DATA_ROOT] = directory_stat(0o700, 998, 998)
        wrong_opensearch_owner = step.check(context(host))
        self.assertEqual(wrong_opensearch_owner.disposition, Disposition.DRIFT)
        self.assertIn(OPENSEARCH_DATA_ROOT, wrong_opensearch_owner.detail)
        host.stats[OPENSEARCH_DATA_ROOT] = correct_opensearch
        correct_opensearch_snapshots = host.stats.pop(OPENSEARCH_SNAPSHOTS_ROOT)
        missing_opensearch_snapshots = step.check(context(host))
        self.assertEqual(missing_opensearch_snapshots.disposition, Disposition.DRIFT)
        self.assertIn(OPENSEARCH_SNAPSHOTS_ROOT, missing_opensearch_snapshots.detail)
        host.stats[OPENSEARCH_SNAPSHOTS_ROOT] = directory_stat(
            0o755, OPENSEARCH_UID, OPENSEARCH_GID
        )
        wrong_opensearch_snapshots_mode = step.check(context(host))
        self.assertEqual(wrong_opensearch_snapshots_mode.disposition, Disposition.DRIFT)
        self.assertIn("0700", wrong_opensearch_snapshots_mode.detail)
        host.stats[OPENSEARCH_SNAPSHOTS_ROOT] = directory_stat(0o700, 998, 998)
        wrong_opensearch_snapshots_owner = step.check(context(host))
        self.assertEqual(wrong_opensearch_snapshots_owner.disposition, Disposition.DRIFT)
        self.assertIn(OPENSEARCH_SNAPSHOTS_ROOT, wrong_opensearch_snapshots_owner.detail)
        host.stats[OPENSEARCH_SNAPSHOTS_ROOT] = correct_opensearch_snapshots
        cas_path = "/data/bulk/cas"
        bulk_chown = host.calls.index(("chown", ("/data/bulk", 998, 998)))
        snapshots_path = str(worker.SNAPSHOTS_ROOT)
        self.assertEqual(
            host.calls[bulk_chown + 1 : bulk_chown + 7],
            [
                ("mkdir", (OWUI_DATA_DIR, 0o700, False, True)),
                ("chmod", (OWUI_DATA_DIR, 0o700)),
                ("chown", (OWUI_DATA_DIR, 0, 0)),
                ("mkdir", (cas_path, 0o2770, False, True)),
                ("chmod", (cas_path, 0o2770)),
                ("chown", (cas_path, 998, 998)),
            ],
        )
        self.assertEqual(
            host.calls[bulk_chown + 7 : bulk_chown + 10],
            [
                ("mkdir", (snapshots_path, worker.DIR_MODE, False, True)),
                ("chmod", (snapshots_path, worker.DIR_MODE)),
                ("chown", (snapshots_path, 998, 998)),
            ],
        )
        work_path = str(worker.WORK_ROOT)
        self.assertIn(
            ("mkdir", (work_path, worker.DIR_MODE, False, True)), host.calls,
        )
        self.assertIn(("chmod", (work_path, worker.DIR_MODE)), host.calls)
        correct_cas = host.stats.pop(cas_path)
        missing_cas = step.check(context(host))
        self.assertEqual(missing_cas.disposition, Disposition.DRIFT)
        self.assertIn(cas_path, missing_cas.detail)
        host.stats[cas_path] = directory_stat(0o770, 998, 998)
        wrong_mode = step.check(context(host))
        self.assertEqual(wrong_mode.disposition, Disposition.DRIFT)
        self.assertIn(cas_path, wrong_mode.detail)
        self.assertIn("2770", wrong_mode.detail)
        host.stats[cas_path] = correct_cas
        correct_snapshots = host.stats.pop(snapshots_path)
        missing_snapshots = step.check(context(host))
        self.assertEqual(missing_snapshots.disposition, Disposition.DRIFT)
        self.assertIn(snapshots_path, missing_snapshots.detail)
        host.stats[snapshots_path] = directory_stat(0o770, 998, 998)
        wrong_snapshots_mode = step.check(context(host))
        self.assertEqual(wrong_snapshots_mode.disposition, Disposition.DRIFT)
        self.assertIn("2770", wrong_snapshots_mode.detail)
        host.stats[snapshots_path] = correct_snapshots
        correct_work = host.stats.pop(work_path)
        missing_work = step.check(context(host))
        self.assertEqual(missing_work.disposition, Disposition.DRIFT)
        self.assertIn(work_path, missing_work.detail)
        host.stats[work_path] = directory_stat(0o770, 998, 998)
        wrong_work_mode = step.check(context(host))
        self.assertEqual(wrong_work_mode.disposition, Disposition.DRIFT)
        self.assertIn("2770", wrong_work_mode.detail)
        host.stats[work_path] = correct_work
        self.assertIn(
            ("chown", ("/data/observability", 998, 998)),
            host.calls,
        )
        self.assertIn(
            ("chmod", ("/data/observability/prometheus", 0o750)),
            host.calls,
        )
        self.assertIn(
            ("chown", ("/data/observability/prometheus", 65534, 65534)),
            host.calls,
        )
        self.assertIn(
            ("chown", ("/data/observability/grafana", 472, 472)),
            host.calls,
        )

        with patch.dict(host.stats, {DRILL_ROOT: directory_stat(0o700, 0, _GIDEON_GID)}):
            self.assertEqual(
                step.apply(context(host)),
                f"Re-owned {DRILL_ROOT} to root (previously 0:{_GIDEON_GID})",
            )

        host.files["/etc/fstab"] += "/dev/vg_data/data /data xfs defaults 0 0\n"
        stray = step.check(context(host))
        self.assertEqual(stray.disposition, Disposition.DRIFT)
        self.assertIn("unmanaged /data fstab entry", stray.detail)


def package_result(
    package: str, version: str, *, status: str = "install ok"
) -> tuple[tuple[str, ...], subprocess.CompletedProcess[str]]:
    command = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", package)
    return command, completed(command, f"{status} installed {version}\n")


def apt_command_results(
    packages: Sequence[str],
) -> tuple[tuple[tuple[str, ...], subprocess.CompletedProcess[str]], ...]:
    """Record a successful absent-package install and its apt rehearsal."""

    update = ("apt-get", "update")
    rehearsal = ("apt-get", "-s", "install", "-y", *packages)
    install = ("apt-get", "install", "-y", *packages)
    stdout = "".join(f"Inst {package} (99.0-fictitious local)\n" for package in packages)
    return (
        (update, completed(update)),
        (rehearsal, completed(rehearsal, stdout)),
        (install, completed(install)),
    )


class PackageVersionTests(unittest.TestCase):
    def test_held_installed_and_removed_states(self) -> None:
        version = "1000.0.0-1ubuntu1"
        held, held_output = package_result("nvidia-open", version, status="hold ok")
        host = FakeHost(commands={held: held_output})
        self.assertEqual(
            package_version(context(host), "nvidia-open"), version
        )

        gone, gone_output = package_result("nvidia-open", version)
        gone_output.stdout = f"deinstall ok config-files {version}\n"
        host = FakeHost(commands={gone: gone_output})
        self.assertIsNone(package_version(context(host), "nvidia-open"))

        self.assertIsNone(package_version(context(FakeHost()), "nvidia-open"))


class AptInstallTests(unittest.TestCase):
    def test_all_present_runs_no_apt_command(self) -> None:
        packages = ("installed-package", "held-package")
        installed, installed_result = package_result(packages[0], "1.0")
        held, held_result = package_result(packages[1], "2.0", status="hold ok")
        host = FakeHost(commands={installed: installed_result, held: held_result})

        apt_install(context(host), packages)

        self.assertEqual([argv for argv, _, _ in host.runs], [installed, held])

    def test_mixed_set_installs_absent_alone_after_rehearsal(self) -> None:
        present, present_result = package_result("present-package", "1.0")
        packages = ("present-package", "absent-package")
        apt_commands = apt_command_results([packages[1]])
        host = FakeHost(commands={present: present_result, **dict(apt_commands)})

        apt_install(context(host), packages)

        absent_probe = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", packages[1])
        self.assertEqual(
            [argv for argv, _, _ in host.runs],
            [present, absent_probe, *(argv for argv, _ in apt_commands)],
        )
        for argv, _ in apt_commands:
            self.assertIn(("run", (argv, True)), host.calls)

    def test_bracketed_inst_refuses_listed_or_unlisted_package(self) -> None:
        absent = "absent-package"
        for moved in (absent, "other-package"):
            with self.subTest(moved=moved):
                commands = dict(apt_command_results([absent]))
                rehearsal = ("apt-get", "-s", "install", "-y", absent)
                commands[rehearsal] = completed(
                    rehearsal,
                    f"Inst {moved} [1.0-fictitious] (2.0-fictitious local)\n",
                )
                host = FakeHost(commands=commands)

                with self.assertRaises(StepFailure) as raised:
                    apt_install(context(host), [absent])

                self.assertIn(moved, raised.exception.detail)
                self.assertIn("1.0-fictitious", raised.exception.detail)
                self.assertIn("2.0-fictitious", raised.exception.detail)
                self.assertIn("docs/runbooks/install-upgrade.md §9", raised.exception.fix)
                self.assertNotIn(("run", (("apt-get", "install", "-y", absent), True)), host.calls)

    def test_removal_refuses_and_names_each_package(self) -> None:
        absent = "absent-package"
        commands = dict(apt_command_results([absent]))
        rehearsal = ("apt-get", "-s", "install", "-y", absent)
        commands[rehearsal] = completed(
            rehearsal,
            "Remv first-package [1.0-fictitious]\nRemv second-package [2.0-fictitious]\n",
        )
        host = FakeHost(commands=commands)

        with self.assertRaises(StepFailure) as raised:
            apt_install(context(host), [absent])

        self.assertIn("first-package", raised.exception.detail)
        self.assertIn("second-package", raised.exception.detail)
        self.assertNotIn(("run", (("apt-get", "install", "-y", absent), True)), host.calls)

    def test_new_install_lines_pass(self) -> None:
        absent = "absent-package"
        commands = dict(apt_command_results([absent]))
        rehearsal = ("apt-get", "-s", "install", "-y", absent)
        commands[rehearsal] = completed(
            rehearsal,
            "Inst absent-package (99.0-fictitious local)\n"
            "Inst new-dependency (99.0-fictitious local)\n"
            "Conf absent-package (99.0-fictitious local)\n",
        )
        host = FakeHost(commands=commands)

        apt_install(context(host), [absent])

        self.assertIn(("run", (("apt-get", "install", "-y", absent), True)), host.calls)


def armored_packet(packet: bytes) -> str:
    return (
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n"
        + base64.b64encode(packet).decode("ascii")
        + "\n-----END PGP PUBLIC KEY BLOCK-----\n"
    )


def release_key_packets() -> bytes:
    body = DOCKER_RELEASE_KEY.split("\n\n", 1)[1].split("\n=", 1)[0]
    return base64.b64decode("".join(body.split()))


FICTITIOUS_KEY_BODY = b"\x04fictitious public key"
FICTITIOUS_KEY = armored_packet(
    b"\xc6" + bytes([len(FICTITIOUS_KEY_BODY)]) + FICTITIOUS_KEY_BODY
)


class OpenPgpFingerprintTests(unittest.TestCase):
    def test_release_key_matches_published_fingerprint(self) -> None:
        self.assertEqual(openpgp_fingerprint(DOCKER_RELEASE_KEY), _KEY_FINGERPRINT)

    def test_changed_base64_body_fails_armor_checksum(self) -> None:
        start = DOCKER_RELEASE_KEY.index("\n\n") + 2
        index = start + 30
        changed = "A" if DOCKER_RELEASE_KEY[index] != "A" else "B"
        text = DOCKER_RELEASE_KEY[:index] + changed + DOCKER_RELEASE_KEY[index + 1:]
        with self.assertRaisesRegex(ValueError, "armor checksum mismatch"):
            openpgp_fingerprint(text)

    def test_non_key_and_empty_text_refuse(self) -> None:
        for text in ("fictitious non-key text", ""):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "no armored public key block"):
                openpgp_fingerprint(text)

    def test_old_and_new_packet_lengths_and_armor_headers(self) -> None:
        expected = hashlib.sha1(
            b"\x99" + len(FICTITIOUS_KEY_BODY).to_bytes(2, "big") + FICTITIOUS_KEY_BODY
        ).hexdigest().upper()
        headers = [
            b"\x98" + bytes([len(FICTITIOUS_KEY_BODY)]),
            b"\x99" + len(FICTITIOUS_KEY_BODY).to_bytes(2, "big"),
            b"\x9a" + len(FICTITIOUS_KEY_BODY).to_bytes(4, "big"),
            b"\xc6" + bytes([len(FICTITIOUS_KEY_BODY)]),
            b"\xc6\xff" + len(FICTITIOUS_KEY_BODY).to_bytes(4, "big"),
        ]
        for header in headers:
            with self.subTest(header=header):
                text = armored_packet(header + FICTITIOUS_KEY_BODY)
                text = text.replace("BLOCK-----\n\n", "BLOCK-----\nComment: fictitious\n\n", 1)
                self.assertEqual(openpgp_fingerprint(text), expected)
        body = FICTITIOUS_KEY_BODY + b"x" * 200
        packet = b"\xc6" + bytes([192, len(body) - 192]) + body
        self.assertEqual(
            openpgp_fingerprint(armored_packet(packet)),
            hashlib.sha1(b"\x99" + len(body).to_bytes(2, "big") + body).hexdigest().upper(),
        )

    def test_invalid_packets_refuse_with_lowercase_reasons(self) -> None:
        for packet, reason in (
            (b"", "no openpgp packets"),
            (b"\x00", "invalid packet header"),
            (b"\xc6", "truncated packet length"),
            (b"\xc6\xc0", "truncated packet length"),
            (b"\xc6\xff\x00", "truncated packet length"),
            (b"\x99\x00", "truncated packet length"),
            (b"\xc6\xe0", "partial packet length"),
            (b"\x9b", "indeterminate packet length"),
            (b"\xcd\x01\x04", "first packet is not a public key"),
            (b"\xc6\x00", "empty public key packet"),
            (b"\xc6\x02\x04", "truncated packet body"),
            (b"\xc6\x01\x05", "key version 5 is not v4"),
        ):
            with self.subTest(packet=packet), self.assertRaisesRegex(ValueError, reason):
                openpgp_fingerprint(armored_packet(packet))

    def test_release_key_with_anything_appended_refuses(self) -> None:
        released = release_key_packets()
        extra_key = b"\xc6" + bytes([len(FICTITIOUS_KEY_BODY)]) + FICTITIOUS_KEY_BODY
        for text, reason in (
            (armored_packet(released + extra_key), "more than one primary key"),
            (armored_packet(released + b"\xc5\x01\x04"), "unexpected packet tag 5"),
            (DOCKER_RELEASE_KEY + FICTITIOUS_KEY, "text after the armor block"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                openpgp_fingerprint(text)
        self.assertEqual(openpgp_fingerprint(armored_packet(released)), _KEY_FINGERPRINT)

    def test_invalid_armor_refuses(self) -> None:
        for text, reason in (
            (FICTITIOUS_KEY.replace("\n\n", "\n"), "invalid armor header"),
            (FICTITIOUS_KEY.replace("-----END PGP PUBLIC KEY BLOCK-----", ""), "missing armor end"),
            (FICTITIOUS_KEY.replace("\n\n", "\n\n!"), "invalid armor base64"),
            (FICTITIOUS_KEY.replace("-----END", "=!!!!\n-----END"), "invalid armor base64"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, reason):
                openpgp_fingerprint(text)


class DockerKeyringVerificationTests(unittest.TestCase):
    def test_downloaded_wrong_key_is_removed_before_source_or_apt(self) -> None:
        partial = f"{_KEYRING}.partial"
        host = FakeHost(files={partial: FICTITIOUS_KEY}, commands=docker_absent_commands())

        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))

        self.assertIn(partial, raised.exception.detail)
        self.assertIn(_KEY_FINGERPRINT, raised.exception.detail)
        self.assertIn(openpgp_fingerprint(FICTITIOUS_KEY), raised.exception.detail)
        self.assertIn(str(_KEYRING), raised.exception.fix)
        self.assertIn(_KEY_URL, raised.exception.fix)
        self.assertNotIn(partial, host.files)
        self.assertIn(("unlink", partial), host.calls)
        self.assertNotIn(str(_KEYRING), host.files)
        self.assertNotIn(str(_SOURCE), host.files)
        self.assertFalse(any(argv[0] in {"mv", "apt-get"} for argv, _, _ in host.runs))

    def test_downloaded_release_key_with_an_appended_key_is_never_moved(self) -> None:
        partial = f"{_KEYRING}.partial"
        host = FakeHost(
            files={partial: DOCKER_RELEASE_KEY + FICTITIOUS_KEY}, commands=docker_absent_commands()
        )

        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))

        self.assertIn("text after the armor block", raised.exception.detail)
        self.assertNotIn(partial, host.files)
        self.assertFalse(any(argv[0] in {"mv", "apt-get"} for argv, _, _ in host.runs))

    def test_present_wrong_keyring_refuses_before_source_or_apt(self) -> None:
        host = FakeHost(files={str(_KEYRING): FICTITIOUS_KEY}, commands=docker_absent_commands())

        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))

        self.assertIn(str(_KEYRING), raised.exception.detail)
        self.assertIn(_KEY_FINGERPRINT, raised.exception.detail)
        self.assertIn(openpgp_fingerprint(FICTITIOUS_KEY), raised.exception.detail)
        self.assertNotIn(str(_SOURCE), host.files)
        self.assertFalse(any(argv[0] in {"wget", "mv", "apt-get"} for argv, _, _ in host.runs))

    def test_present_right_keyring_proceeds_before_source_and_apt(self) -> None:
        files = docker_recipe_files(docker_policy())
        del files[str(_SOURCE)]
        host = FakeHost(files=files, commands=docker_absent_commands())

        DockerEngineStep().apply(context(host))

        self.assertEqual(host.files[str(_SOURCE)], _REPO)
        self.assertIn(("run", (("apt-get", "update"), True)), host.calls)
        self.assertFalse(any(argv[0] in {"wget", "mv"} for argv, _, _ in host.runs))

    def test_keyring_read_and_parse_failures_name_expected_fingerprint_and_fix(self) -> None:
        for files, reason in (({}, str(_KEYRING)), ({str(_KEYRING): "non-key text"}, "no armored public key block")):
            with self.subTest(files=files), self.assertRaises(StepFailure) as raised:
                _verify_keyring(context(FakeHost(files=files)), str(_KEYRING))
            self.assertIn(str(_KEYRING), raised.exception.detail)
            self.assertIn(_KEY_FINGERPRINT, raised.exception.detail)
            self.assertIn(reason, raised.exception.detail)
            self.assertIn(str(_KEYRING), raised.exception.fix)
            self.assertIn(_KEY_URL, raised.exception.fix)

    def test_present_sufficient_docker_skips_wrong_keyring(self) -> None:
        files = docker_recipe_files(docker_policy())
        files[str(_KEYRING)] = FICTITIOUS_KEY
        host = FakeHost(files=files, commands={**docker_commands(), **docker_package_commands()})

        DockerEngineStep().apply(context(host))

        self.assertNotIn(("read_text", str(_KEYRING)), host.calls)


class DockerKeyringOrderTests(unittest.TestCase):
    def test_apply_fetches_keyring_before_writing_the_source_entry(self) -> None:
        gpg = os.fspath(_KEYRING)
        wget = ("wget", "-qO", f"{gpg}.partial", _KEY_URL)
        move = ("mv", "-f", f"{gpg}.partial", gpg)
        commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
            wget: completed(wget),
            move: completed(move),
        }
        docker_probe = ("docker", "--version")
        commands[docker_probe] = subprocess.CompletedProcess(
            list(docker_probe), 1, "", "not found"
        )
        commands[_JOURNALD_CAT] = docker_commands()[_JOURNALD_CAT]
        commands[_CONTAINERD_DUMP] = containerd_dump(_CONTAINERD_DEFAULT_ROOT)
        commands.update(dict(apt_command_results(_PACKAGES)))
        for argv in (
            ("systemctl", "restart", "systemd-journald"),
            ("systemctl", "enable", "--now", "containerd"),
            ("systemctl", "restart", "containerd"),
            ("systemctl", "enable", "--now", "docker"),
            ("systemctl", "restart", "docker"),
        ):
            commands[argv] = completed(argv)
        host = FakeHost(commands=commands, files={f"{gpg}.partial": DOCKER_RELEASE_KEY})
        DockerEngineStep().apply(context(host))
        fetch_index = host.calls.index(("run", (wget, True)))
        write_index = next(
            index
            for index, call in enumerate(host.calls)
            if call[0] == "write_text"
            and isinstance(call[1], tuple)
            and call[1][0] == os.fspath(_SOURCE)
        )
        self.assertLess(fetch_index, write_index)


class NvidiaStepTests(unittest.TestCase):
    """Driver and toolkit outcomes over package, module, apt-source, and CDI readings."""

    def test_absent_driver_refuses_before_legacy_unlinks(self) -> None:
        pinning = f"nvidia-driver-pinning-{HOST_LOCK.driver.branch}"
        driver = HOST_LOCK.driver.package
        legacy_entry = f"deb [signed-by={_LEGACY_KEYRING}] {CUDA_REPOSITORY}/ /\n"
        commands = nvidia_install_commands(pinning, driver)
        commands[DOCKER_PS_ARGV] = completed(DOCKER_PS_ARGV, "other-box\tother-project\n")
        host = nvidia_driver_host(
            files={str(_LEGACY_SOURCE): legacy_entry}, commands=commands
        )

        with self.assertRaises(StepFailure) as raised:
            NvidiaDriverStep().apply(context(host))

        self.assertIn(
            "installing the NVIDIA driver, which needs a reboot reaches every container",
            raised.exception.detail,
        )
        self.assertIn("project other-project (other-box)", raised.exception.detail)
        self.assertIn("--acknowledge-disruption", raised.exception.fix)
        self.assertIn(str(_LEGACY_SOURCE), host.files)
        assert_nvidia_read_only(self, host)

    def test_acknowledged_driver_install_skips_container_listing(self) -> None:
        pinning = f"nvidia-driver-pinning-{HOST_LOCK.driver.branch}"
        driver = HOST_LOCK.driver.package
        legacy_entry = f"deb [signed-by={_LEGACY_KEYRING}] {CUDA_REPOSITORY}/ /\n"
        host = nvidia_driver_host(
            files={str(_LEGACY_SOURCE): legacy_entry},
            commands=nvidia_install_commands(pinning, driver),
        )

        NvidiaDriverStep().apply(
            replace(context(host), disruption_acknowledged=True)
        )

        runs = [argv for argv, _, _ in host.runs]
        self.assertNotIn(DOCKER_VERSION_ARGV, runs)
        self.assertNotIn(DOCKER_ACTIVE_ARGV, runs)
        self.assertNotIn(DOCKER_PS_ARGV, runs)
        self.assertNotIn(str(_LEGACY_SOURCE), host.files)
        self.assertIn(("apt-get", "install", "-y", driver), runs)

    def test_open_driver_from_other_packaging_at_or_above_floor_is_accepted(self) -> None:
        branch = HOST_LOCK.driver.branch
        package = "nvidia-driver-fictitious-open"
        for version in (f"{branch}.0.0-fictitious", f"{int(branch) + 1}.0.0-fictitious"):
            with self.subTest(version=version):
                host = nvidia_driver_host(
                    loaded_version=version,
                    disk_version=version,
                    packages={package: version},
                )
                result = NvidiaDriverStep().check(context(host))
                self.assertEqual(result.disposition, Disposition.CONVERGED, result.detail)
                self.assertIn(version, result.detail)
                self.assertIn(package, result.detail)
                self.assertIn("not the recipe's", result.detail)
                assert_nvidia_read_only(self, host)

    def test_loaded_module_without_modinfo_is_accepted_and_reported(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        host = nvidia_driver_host(loaded_version=version)
        result = NvidiaDriverStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED, result.detail)
        self.assertIn("no package", result.detail)
        self.assertIn("installed module's version could not be read", result.detail)
        assert_nvidia_read_only(self, host)

    def test_short_driver_refuses_before_any_write_in_check_and_apply(self) -> None:
        branch = HOST_LOCK.driver.branch
        version = f"{int(branch) - 1}.0.0-fictitious"
        package = "nvidia-driver-fictitious-open"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={package: version},
            files={str(_LEGACY_SOURCE): f"deb [signed-by={_LEGACY_KEYRING}] {CUDA_REPOSITORY}/ /\n"},
        )
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(version, checked.detail)
        self.assertIn(branch, checked.detail)
        self.assertIn(package, checked.detail)
        self.assertIn("announced maintenance window", checked.fix)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (checked.detail, checked.fix))
        assert_nvidia_read_only(self, host)
        self.assertIn(str(_LEGACY_SOURCE), host.files)

    def test_closed_loaded_or_installed_module_refuses(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        package = "nvidia-driver-fictitious-open"
        for loaded, disk, loaded_closed, disk_open in (
            (version, None, True, True),
            (None, version, False, False),
        ):
            with self.subTest(loaded=loaded, disk=disk):
                host = nvidia_driver_host(
                    loaded_version=loaded,
                    disk_version=disk,
                    loaded_closed=loaded_closed,
                    disk_open=disk_open,
                    packages={package: version},
                )
                step = NvidiaDriverStep()
                checked = step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn("closed kernel modules", checked.detail)
                self.assertIn(package, checked.detail)
                self.assertIn("open kernel modules", checked.fix)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                assert_nvidia_read_only(self, host)

    def test_loaded_installed_module_mismatch_requires_window_reboot(self) -> None:
        branch = HOST_LOCK.driver.branch
        floor = f"{branch}.0.0-fictitious"
        older = f"{int(branch) - 1}.0.0-fictitious"
        newer = f"{int(branch) + 1}.0.0-fictitious"
        for loaded, disk, loaded_closed in (
            (floor, newer, False),
            (older, floor, False),
            (floor, floor, True),
        ):
            with self.subTest(loaded=loaded, disk=disk, loaded_closed=loaded_closed):
                host = nvidia_driver_host(
                    loaded_version=loaded,
                    disk_version=disk,
                    loaded_closed=loaded_closed,
                    packages={"nvidia-driver-fictitious-open": disk},
                )
                result = NvidiaDriverStep().check(context(host))
                self.assertEqual(result.disposition, Disposition.REBOOT_REQUIRED, result.detail)
                self.assertIn(loaded, result.detail)
                self.assertIn(disk, result.detail)
                self.assertIn("announced maintenance window", result.fix)
                if loaded_closed:
                    self.assertIn("loaded module is closed", result.detail)
                    self.assertIn("installed module is open", result.detail)
                assert_nvidia_read_only(self, host)

    def test_installed_short_module_refuses_despite_sufficient_loaded_one(self) -> None:
        branch = HOST_LOCK.driver.branch
        loaded = f"{branch}.0.0-fictitious"
        disk = f"{int(branch) - 1}.0.0-fictitious"
        host = nvidia_driver_host(loaded_version=loaded, disk_version=disk)
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(disk, checked.detail)
        self.assertIn(branch, checked.detail)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(raised.exception.detail, checked.detail)
        assert_nvidia_read_only(self, host)

    def test_driver_package_without_module_refuses_and_names_kernel(self) -> None:
        package = "nvidia-driver-fictitious-open"
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        host = nvidia_driver_host(packages={package: version})
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(package, checked.detail)
        self.assertIn("0.0.0-fictitious", checked.detail)
        self.assertIn("dkms autoinstall", checked.fix)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(raised.exception.detail, checked.detail)
        assert_nvidia_read_only(self, host)

    def test_pinning_package_alone_resumes_driver_install(self) -> None:
        branch = HOST_LOCK.driver.branch
        pinning = f"nvidia-driver-pinning-{branch}"
        driver = HOST_LOCK.driver.package
        host = nvidia_driver_host(
            packages={pinning: "1.0-fictitious"},
            commands=nvidia_install_commands(driver),
        )
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("driver is not installed", checked.detail)
        step.apply(context(host))
        runs = [argv for argv, _, _ in host.runs]
        self.assertNotIn(("apt-get", "install", "-y", pinning), runs)
        self.assertIn(("apt-get", "install", "-y", driver), runs)
        self.assertIn(("apt-mark", "hold", driver), runs)

    def test_absent_driver_installs_keyring_before_packages_and_heals_legacy(self) -> None:
        branch = HOST_LOCK.driver.branch
        pinning = f"nvidia-driver-pinning-{branch}"
        driver = HOST_LOCK.driver.package
        version = f"{branch}.0.0-fictitious"
        legacy_entry = f"deb [signed-by={_LEGACY_KEYRING}] {CUDA_REPOSITORY}/ /\n"
        host = nvidia_driver_host(
            files={str(_LEGACY_SOURCE): legacy_entry},
            commands=nvidia_install_commands(pinning, driver),
        )
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("legacy", checked.detail)
        step.apply(context(host))
        runs = [argv for argv, _, _ in host.runs]
        deb_install = ("dpkg", "-i", "--force-confmiss", str(_DEB_TMP))
        pinning_install = ("apt-get", "install", "-y", pinning)
        driver_install = ("apt-get", "install", "-y", driver)
        self.assertNotIn(str(_LEGACY_SOURCE), host.files)
        self.assertLess(host.calls.index(("unlink", str(_LEGACY_SOURCE))), host.calls.index(("run", (deb_install, True))))
        self.assertLess(runs.index(deb_install), runs.index(pinning_install))
        self.assertLess(runs.index(pinning_install), runs.index(driver_install))
        self.assertIn(("apt-mark", "hold", driver), runs)
        self.assertEqual([call for call in host.calls if call[0] == "write_text"], [])

        converged = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={pinning: "1.0-fictitious", driver: version, "cuda-keyring": "1.0-fictitious"},
            held=True,
            files={CUDA_SOURCE: CUDA_ENTRY, str(_KEYRING_FILE): "keyring"},
        )
        host.files.update(converged.files)
        host.commands.update(converged.commands)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        prior = len(host.runs)
        step.apply(context(host))
        self.assertFalse(any(argv[0] in {"apt-get", "dpkg", "wget", "mv"} for argv, _, _ in host.runs[prior:]))

    def test_installed_keyring_without_its_source_is_reinstalled_with_the_source(self) -> None:
        driver = HOST_LOCK.driver.package
        pinning = f"nvidia-driver-pinning-{HOST_LOCK.driver.branch}"
        host = nvidia_driver_host(
            packages={"cuda-keyring": "1.0-fictitious"},
            files={str(_KEYRING_FILE): "keyring"},
            commands=nvidia_install_commands(pinning, driver),
        )
        NvidiaDriverStep().apply(context(host))
        runs = [argv for argv, _, _ in host.runs]
        deb_install = ("dpkg", "-i", "--force-confmiss", str(_DEB_TMP))
        self.assertLess(runs.index(deb_install), runs.index(("apt-get", "install", "-y", driver)))

    def test_recipe_driver_repairs_hold_only_and_then_converges(self) -> None:
        driver = HOST_LOCK.driver.package
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        hold = ("apt-mark", "hold", driver)
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={driver: version},
            commands={hold: completed(hold)},
        )
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("not held", checked.detail)
        self.assertIn("apt-mark", checked.fix)
        step.apply(context(host))
        self.assertIn(("run", (hold, True)), host.calls)
        self.assertFalse(any(argv[0] in {"apt-get", "dpkg", "wget"} for argv, _, _ in host.runs))
        self.assertNotIn(DOCKER_VERSION_ARGV, [argv for argv, _, _ in host.runs])
        self.assertNotIn(DOCKER_PS_ARGV, [argv for argv, _, _ in host.runs])
        host.commands[("apt-mark", "showhold")] = completed(("apt-mark", "showhold"), f"{driver}\n")
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        prior = len(host.runs)
        step.apply(context(host))
        self.assertNotIn(hold, [argv for argv, _, _ in host.runs[prior:]])

    def test_two_cuda_entries_refuse_both_steps_before_any_write(self) -> None:
        branch = HOST_LOCK.driver.branch
        version = f"{branch}.0.0-fictitious"
        other_path = "/etc/apt/sources.list.d/fictitious-second-cuda.list"
        sources = {
            CUDA_SOURCE: CUDA_ENTRY,
            other_path: f"deb [signed-by=/keys/fictitious.gpg] {CUDA_REPOSITORY}/ /\n",
        }
        for loaded in (None, version):
            for step in (NvidiaDriverStep(), NvidiaToolkitStep()):
                with self.subTest(loaded=loaded, step=step.name):
                    host = nvidia_driver_host(
                        loaded_version=loaded,
                        disk_version=loaded,
                        files=sources,
                    )
                    checked = step.check(context(host))
                    self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                    self.assertIn("2 apt sources", checked.detail)
                    self.assertIn(CUDA_SOURCE, checked.detail)
                    self.assertIn(other_path, checked.detail)
                    self.assertIn("Keep one apt source", checked.fix)
                    with self.assertRaises(StepFailure) as raised:
                        step.apply(context(host))
                    self.assertEqual(raised.exception.detail, checked.detail)
                    assert_nvidia_read_only(self, host)

    def test_unreadable_cuda_sources_refuse_both_steps_before_drift(self) -> None:
        source_dir = "/etc/apt/sources.list.d"
        for step in (NvidiaDriverStep(), NvidiaToolkitStep()):
            with self.subTest(step=step.name):
                host = PermissionErrorHost(source_dir)
                checked = step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn(source_dir, checked.detail)
                self.assertIn("Repair", checked.fix)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                assert_nvidia_read_only(self, host)

    def test_foreign_source_refuses_only_when_recipe_must_install(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        foreign_path = "/etc/apt/sources.list.d/fictitious-cuda.list"
        sources = {foreign_path: f"deb [signed-by=/keys/fictitious.gpg] {CUDA_REPOSITORY}/ /\n"}
        for step, loaded, packages, named_package in (
            (NvidiaDriverStep(), None, {}, HOST_LOCK.driver.package),
            (NvidiaToolkitStep(), version, {}, TOOLKIT_PACKAGE),
        ):
            with self.subTest(absent=step.name):
                host = nvidia_driver_host(loaded_version=loaded, disk_version=loaded, packages=packages, files=sources)
                checked = step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn(foreign_path, checked.detail)
                self.assertIn(named_package, checked.fix)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                assert_nvidia_read_only(self, host)

        driver = nvidia_driver_host(loaded_version=version, disk_version=version, files=sources)
        driver_result = NvidiaDriverStep().check(context(driver))
        self.assertEqual(driver_result.disposition, Disposition.CONVERGED)
        self.assertIn(foreign_path, driver_result.detail)
        assert_nvidia_read_only(self, driver)

        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        policy = _TOOLKIT_POLICY
        toolkit = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={**sources, CDI_PATH: "fictitious spec"},
            commands={
                enabled: completed(enabled, "enabled\n"),
                policy: completed(policy),
                **nvidia_generate_commands("fictitious spec"),
            },
        )
        toolkit_result = NvidiaToolkitStep().check(context(toolkit))
        self.assertEqual(toolkit_result.disposition, Disposition.CONVERGED)
        self.assertIn(foreign_path, toolkit_result.detail)
        assert_nvidia_read_only(self, toolkit)

    def test_recipe_path_with_foreign_entry_is_reported_or_refused(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        foreign = f"deb [signed-by=/keys/fictitious.gpg] {CUDA_REPOSITORY}/ /\n"
        present = nvidia_driver_host(loaded_version=version, disk_version=version, files={CUDA_SOURCE: foreign})
        result = NvidiaDriverStep().check(context(present))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(f"source {CUDA_SOURCE} is not the recipe's entry", result.detail)
        absent = nvidia_driver_host(files={CUDA_SOURCE: foreign})
        checked = NvidiaDriverStep().check(context(absent))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(CUDA_SOURCE, checked.detail)
        with self.assertRaises(StepFailure):
            NvidiaDriverStep().apply(context(absent))
        assert_nvidia_read_only(self, absent)

    def test_legacy_entry_beside_recipe_is_healed_without_install(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        legacy = f"deb [signed-by={_LEGACY_KEYRING}] {CUDA_REPOSITORY}/ /\n"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={HOST_LOCK.driver.package: version},
            held=True,
            files={CUDA_SOURCE: CUDA_ENTRY, str(_LEGACY_SOURCE): legacy},
        )
        step = NvidiaDriverStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("legacy", checked.detail)
        step.apply(context(host))
        self.assertNotIn(str(_LEGACY_SOURCE), host.files)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        self.assertFalse(any(argv[0] in {"apt-get", "dpkg", "wget"} for argv, _, _ in host.runs))

    def test_occupied_recipe_path_refuses_only_an_install(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        occupied = {CUDA_SOURCE: "deb https://other.example.test/ubuntu stable main\n"}
        for step, loaded in ((NvidiaDriverStep(), None), (NvidiaToolkitStep(), version)):
            with self.subTest(step=step.name):
                host = nvidia_driver_host(loaded_version=loaded, disk_version=loaded, files=occupied)
                checked = step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn(CUDA_SOURCE, checked.detail)
                self.assertIn("no enabled entry", checked.detail)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                assert_nvidia_read_only(self, host)
        present = nvidia_driver_host(loaded_version=version, disk_version=version, files=occupied)
        self.assertEqual(NvidiaDriverStep().check(context(present)).disposition, Disposition.CONVERGED)

    def test_toolkit_waits_for_a_loaded_driver(self) -> None:
        host = nvidia_driver_host()
        result = NvidiaToolkitStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn("driver must be loaded", result.detail)
        self.assertIn("docs/runbooks/install-upgrade.md §1", result.fix)
        assert_nvidia_read_only(self, host)

    def test_absent_toolkit_installs_keyring_before_package(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        commands = nvidia_install_commands(TOOLKIT_PACKAGE)
        commands.update({enable: completed(enable), **nvidia_generate_commands("fictitious spec")})
        host = nvidia_driver_host(loaded_version=version, disk_version=version, commands=commands)
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn(TOOLKIT_PACKAGE, checked.detail)
        step.apply(context(host))
        runs = [argv for argv, _, _ in host.runs]
        deb_install = ("dpkg", "-i", "--force-confmiss", str(_DEB_TMP))
        toolkit_install = ("apt-get", "install", "-y", TOOLKIT_PACKAGE)
        self.assertLess(runs.index(deb_install), runs.index(("apt-get", "update")))
        self.assertLess(runs.index(("apt-get", "-s", "install", "-y", TOOLKIT_PACKAGE)), runs.index(toolkit_install))
        self.assertLess(runs.index(deb_install), runs.index(toolkit_install))
        self.assertNotIn(CDI_PATH, host.files)
        self.assertNotIn(CDI_READ, runs[:runs.index(toolkit_install)])
        self.assertLess(runs.index(toolkit_install), runs.index(CDI_WRITE))
        self.assertIn(("run", (CDI_READ, False)), host.calls)
        self.assertIn(("run", (CDI_WRITE, True)), host.calls)

    def test_short_toolkit_refuses_before_any_write(self) -> None:
        floor = HOST_LOCK.minimums.toolkit
        version = f"{int(floor.split('.')[0]) - 1}.0.0-fictitious"
        loaded = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        host = nvidia_driver_host(
            loaded_version=loaded,
            disk_version=loaded,
            packages={TOOLKIT_PACKAGE: version},
        )
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(version, checked.detail)
        self.assertIn(floor, checked.detail)
        self.assertIn(f"Upgrade {TOOLKIT_PACKAGE} to at least {floor}", checked.fix)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (checked.detail, checked.fix))
        assert_nvidia_read_only(self, host)

    def test_toolkit_service_and_cdi_drift_then_converge(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        fresh = "kind: fictitious CDI\nname: GPU-00000000-0000-0000-0000-000000000001\n"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            commands={enable: completed(enable), **nvidia_generate_commands(fresh)},
        )
        step = NvidiaToolkitStep()
        service = step.check(context(host))
        self.assertEqual(service.disposition, Disposition.DRIFT)
        self.assertIn("not enabled", service.detail)
        step.apply(context(host))
        self.assertIn(("run", (enable, True)), host.calls)
        self.assertEqual(host.runs[-1][0], CDI_WRITE)
        host.commands[enabled] = completed(enabled, "enabled\n")
        cdi = step.check(context(host))
        self.assertEqual(cdi.disposition, Disposition.DRIFT)
        self.assertIn("CDI specification is missing", cdi.detail)
        step.apply(context(host))
        self.assertEqual(host.runs[-1][0], CDI_WRITE)
        host.files[CDI_PATH] = fresh.replace("fictitious CDI", "old fictitious CDI")
        stale = step.check(context(host))
        self.assertEqual(stale.disposition, Disposition.DRIFT)
        self.assertEqual(
            stale.detail,
            "the NVIDIA CDI specification differs from a fresh generate "
            "(a driver, toolkit, or device change)",
        )
        step.apply(context(host))
        self.assertEqual(host.runs[-1][0], CDI_WRITE)
        host.files[CDI_PATH] = fresh
        host.commands[_TOOLKIT_POLICY] = completed(_TOOLKIT_POLICY)
        converged = step.check(context(host))
        self.assertEqual(converged.disposition, Disposition.CONVERGED)
        self.assertIn("toolkit and CDI are current", converged.detail)
        self.assertEqual([argv for argv, _, _ in host.runs].count(CDI_WRITE), 3)

    def test_toolkit_regenerates_spec_naming_other_cards(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        disk_cards = (
            "GPU-00000000-0000-0000-0000-000000000001",
            "GPU-00000000-0000-0000-0000-000000000002",
        )
        fresh_cards = (
            "GPU-00000000-0000-0000-0000-000000000003",
            "GPU-00000000-0000-0000-0000-000000000004",
        )
        disk = f"name: '{disk_cards[1]}'\nname: {disk_cards[0]}\n"
        fresh = f'name: "{fresh_cards[1]}"\nname: {fresh_cards[0]}\n'
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: disk},
            commands={
                enabled: completed(enabled, "enabled\n"),
                enable: completed(enable),
                **nvidia_generate_commands(fresh),
            },
        )
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertEqual(
            checked.detail,
            "the NVIDIA CDI specification names different cards "
            f"(on disk: {', '.join(disk_cards)}; fresh: {', '.join(fresh_cards)})",
        )
        self.assertIn("Generate the NVIDIA CDI specification", checked.fix)
        self.assertNotIn(CDI_WRITE, [argv for argv, _, _ in host.runs])
        step.apply(context(host))
        self.assertEqual([argv for argv, _, _ in host.runs][-2:], [CDI_READ, CDI_WRITE])
        self.assertIn(("run", (CDI_WRITE, True)), host.calls)

    def test_current_spec_survives_service_enable_without_regeneration(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        fresh = "name: GPU-00000000-0000-0000-0000-000000000001\n"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: fresh},
            commands={enable: completed(enable), **nvidia_generate_commands(fresh)},
        )
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("not enabled", checked.detail)
        step.apply(context(host))
        self.assertIn(("run", (enable, True)), host.calls)
        self.assertIn(CDI_READ, [argv for argv, _, _ in host.runs])
        self.assertNotIn(CDI_WRITE, [argv for argv, _, _ in host.runs])
        self.assertEqual(host.files[CDI_PATH], fresh)
        host.commands[enabled] = completed(enabled, "enabled\n")
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_stale_spec_with_same_cards_names_content_change(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        card = "GPU-00000000-0000-0000-0000-000000000001"
        fresh = f"name: {card}\ncontainerEdits: fictitious-new\n"
        disk = f"name: {card}\ncontainerEdits: fictitious-old\n"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: disk},
            commands={
                enabled: completed(enabled, "enabled\n"),
                **nvidia_generate_commands(fresh),
            },
        )
        checked = NvidiaToolkitStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertEqual(
            checked.detail,
            "the NVIDIA CDI specification differs from a fresh generate "
            "(a driver, toolkit, or device change)",
        )
        self.assertNotIn(card, checked.detail)

    def test_failed_generate_refuses_with_last_diagnostic_before_cdi_write(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        diagnostic = "fictitious toolkit cannot inspect cards"
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: "fictitious prior spec"},
            commands={
                enabled: completed(enabled, "enabled\n"),
                enable: completed(enable),
                **nvidia_generate_commands("fictitious fresh spec", diagnostic=diagnostic),
            },
        )
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertEqual(checked.detail, f"nvidia-ctk cdi generate failed: {diagnostic}")
        self.assertNotIn("discovering", checked.detail)
        self.assertIn("Repair the NVIDIA container toolkit", checked.fix)
        assert_nvidia_read_only(self, host)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(
            (raised.exception.detail, raised.exception.fix),
            (checked.detail, checked.fix),
        )
        self.assertNotIn(CDI_WRITE, [argv for argv, _, _ in host.runs])
        self.assertEqual(host.files[CDI_PATH], "fictitious prior spec")

    def test_unreadable_cdi_spec_is_drift_and_regenerated(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        enable = ("systemctl", "enable", "--now", "nvidia-persistenced")
        fresh = "name: GPU-00000000-0000-0000-0000-000000000001\n"
        setup = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: "fictitious unreadable spec"},
            commands={
                enabled: completed(enabled, "enabled\n"),
                enable: completed(enable),
                **nvidia_generate_commands(fresh),
            },
        )
        host = UnreadableCdiHost(files=setup.files, commands=setup.commands)
        step = NvidiaToolkitStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("fictitious CDI read error", checked.detail)
        self.assertIn("Generate the NVIDIA CDI specification", checked.fix)
        assert_nvidia_read_only(self, host)
        step.apply(context(host))
        self.assertIn(("run", (CDI_WRITE, True)), host.calls)

    def test_real_toolkit_step_is_skipped_on_no_gpu_host_without_commands(self) -> None:
        host = baseline_host()
        host.files["/etc/gideon/no-gpu"] = ""
        args = type("Arguments", (), {"only": None, "dry_run": False, "list": False})()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = run_provision(args, host=host, lock_path=LOCK, steps=[NvidiaToolkitStep()])
        self.assertEqual(code, 0)
        self.assertIn("nvidia-toolkit: skipped — no-GPU host", stdout.getvalue())
        self.assertEqual(host.runs, [])

    def test_toolkit_reports_distinct_other_policy_repositories(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        floor = HOST_LOCK.minimums.toolkit
        first = "https://a.example.test/cuda"
        second = "https://b.example.test/cuda"
        policy_text = (
            f"{TOOLKIT_PACKAGE}:\n  Installed: {floor}\n  Candidate: {floor}\n"
            f"  Version table:\n *** {floor} 600\n"
            f"        600 {CUDA_REPOSITORY}/  Packages\n"
            "        100 /var/lib/dpkg/status\n"
            f"        500 {second} stable/main amd64 Packages\n"
            f"        500 {first} stable/main amd64 Packages\n"
            f"        500 {second} stable/main amd64 Packages\n"
        )
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: floor},
            files={CDI_PATH: "fictitious spec", CUDA_SOURCE: CUDA_ENTRY},
            commands={
                enabled: completed(enabled, "enabled\n"),
                _TOOLKIT_POLICY: completed(_TOOLKIT_POLICY, policy_text),
                **nvidia_generate_commands("fictitious spec"),
            },
        )
        result = NvidiaToolkitStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(f"2 other apt repositories: {first}, {second}", result.detail)
        self.assertNotIn("/var/lib/dpkg/status", result.detail)
        self.assertNotIn(CUDA_REPOSITORY, result.detail)
        assert_nvidia_read_only(self, host)

    def test_toolkit_policy_failure_is_reported_without_refusal(self) -> None:
        version = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        enabled = ("systemctl", "is-enabled", "nvidia-persistenced")
        failed = subprocess.CompletedProcess(list(_TOOLKIT_POLICY), 1, "", "fictitious policy failure\nsecond line\n")
        host = nvidia_driver_host(
            loaded_version=version,
            disk_version=version,
            packages={TOOLKIT_PACKAGE: HOST_LOCK.minimums.toolkit},
            files={CDI_PATH: "fictitious spec"},
            commands={
                enabled: completed(enabled, "enabled\n"),
                _TOOLKIT_POLICY: failed,
                **nvidia_generate_commands("fictitious spec"),
            },
        )
        result = NvidiaToolkitStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn("apt-cache policy could not be read: fictitious policy failure", result.detail)
        self.assertNotIn("second line", result.detail)
        assert_nvidia_read_only(self, host)

    def test_toolkit_rehearsal_refuses_upgrade_of_present_base(self) -> None:
        loaded = f"{HOST_LOCK.driver.branch}.0.0-fictitious"
        base = "nvidia-container-toolkit-base"
        base_version = "1.0-fictitious"
        base_query, base_result = package_result(base, base_version)
        rehearsal = ("apt-get", "-s", "install", "-y", TOOLKIT_PACKAGE)
        commands = nvidia_install_commands(TOOLKIT_PACKAGE)
        commands[base_query] = base_result
        commands[rehearsal] = completed(
            rehearsal,
            f"Inst {base} [{base_version}] (2.0-fictitious local)\n",
        )
        host = nvidia_driver_host(
            loaded_version=loaded,
            disk_version=loaded,
            packages={"cuda-keyring": "1.0-fictitious", base: base_version},
            files={CUDA_SOURCE: CUDA_ENTRY, str(_KEYRING_FILE): "keyring"},
            commands=commands,
        )
        with self.assertRaises(StepFailure) as raised:
            NvidiaToolkitStep().apply(context(host))
        self.assertIn(base, raised.exception.detail)
        self.assertIn(base_version, raised.exception.detail)
        self.assertIn("docs/runbooks/install-upgrade.md §9", raised.exception.fix)
        self.assertNotIn(("apt-get", "install", "-y", TOOLKIT_PACKAGE), [argv for argv, _, _ in host.runs])


def containerd_dump(root: object) -> subprocess.CompletedProcess[str]:
    """containerd's configuration dump, its first lines, reporting *root* in effect."""

    return completed(
        _CONTAINERD_DUMP,
        f"version = 4\nroot = '{root}'\nimports = ['/etc/containerd/conf.d/*.toml']\n",
    )


def docker_commands(
    *,
    docker_version: str | None = None,
    compose_version: str | None = None,
    containerd_enabled: bool = True,
    containerd_active: bool = True,
    containerd_verify_stdout: str | None = None,
    containerd_verify_returncode: int = 0,
    journald_cat_stdout: str | None = None,
    journald_cat_returncode: int = 0,
    containerd_root: object = _CONTAINERD_ROOT,
) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    if docker_version is None:
        docker_version = f"{HOST_LOCK.minimums.docker}.0.0"
    if compose_version is None:
        compose_version = f"{HOST_LOCK.minimums.compose}.0.0"
    if containerd_verify_stdout is None:
        containerd_verify_stdout = f"??5?????? c {_CONTAINERD_CONFIG}\n"
    if journald_cat_stdout is None:
        journald_cat_stdout = (
            "# /etc/systemd/journald.conf\n[Journal]\n"
            "# Storage=auto\n# SystemMaxUse=\n# MaxRetentionSec=\n"
            f"# {JOURNALD_DROP_IN}\n{_JOURNALD_TEXT}"
            "# /usr/lib/systemd/journald.conf.d/syslog.conf\n[Journal]\n"
            "ForwardToSyslog=no\n"
        )
    containerd_enabled_command = ("systemctl", "is-enabled", "containerd")
    containerd_active_command = ("systemctl", "is-active", "containerd")
    commands = {
        ("docker", "--version"): completed(("docker", "--version"), f"Docker version {docker_version}, build abc\n"),
        DOCKER_PS_ARGV: completed(DOCKER_PS_ARGV),
        ("docker", "compose", "version"): completed(("docker", "compose", "version"), f"Docker Compose version v{compose_version}\n"),
        containerd_enabled_command: subprocess.CompletedProcess(
            list(containerd_enabled_command),
            0 if containerd_enabled else 1,
            "enabled\n" if containerd_enabled else "disabled\n",
            "",
        ),
        containerd_active_command: subprocess.CompletedProcess(
            list(containerd_active_command),
            0 if containerd_active else 1,
            "active\n" if containerd_active else "inactive\n",
            "",
        ),
        ("systemctl", "is-enabled", "docker"): completed(("systemctl", "is-enabled", "docker"), "enabled\n"),
        ("systemctl", "is-active", "docker"): completed(("systemctl", "is-active", "docker"), "active\n"),
        ("systemctl", "enable", "--now", "containerd"): completed(("systemctl", "enable", "--now", "containerd")),
        ("systemctl", "restart", "containerd"): completed(("systemctl", "restart", "containerd")),
        ("systemctl", "enable", "--now", "docker"): completed(("systemctl", "enable", "--now", "docker")),
        ("systemctl", "restart", "docker"): completed(("systemctl", "restart", "docker")),
        _CONTAINERD_VERIFY: subprocess.CompletedProcess(
            list(_CONTAINERD_VERIFY), containerd_verify_returncode,
            containerd_verify_stdout, "",
        ),
        _JOURNALD_CAT: subprocess.CompletedProcess(
            list(_JOURNALD_CAT), journald_cat_returncode, journald_cat_stdout, "",
        ),
        _CONTAINERD_DUMP: containerd_dump(containerd_root),
    }
    return commands


_OLD_DOCKER_KEYRING = "/etc/apt/keyrings/gideon-docker.asc"
_OLD_DOCKER_SOURCE = "/etc/apt/sources.list.d/gideon-docker.list"


def docker_policy() -> dict[str, object]:
    return {
        "data-root": "/var/lib/docker",
        "features": {"cdi": True},
        "log-driver": "journald",
    }


def docker_files(daemon: Mapping[str, object], *, journald: str = "[Journal]\nStorage=persistent\nSystemMaxUse=50G\nMaxRetentionSec=90day\n") -> dict[str, str]:
    return {
        _OLD_DOCKER_KEYRING: "key",
        _OLD_DOCKER_SOURCE: (
            f"deb [arch={_ARCHITECTURE} signed-by={_OLD_DOCKER_KEYRING}] "
            f"{_REPOSITORY} {_SUITE} {_COMPONENT}\n"
        ),
        "/etc/docker/daemon.json": json.dumps(daemon, indent=2),
        os.fspath(_CONTAINERD_CONFIG): _CONTAINERD_TEXT,
        "/etc/systemd/journald.conf.d/gideon.conf": journald,
    }


def docker_recipe_files(daemon: Mapping[str, object]) -> dict[str, str]:
    files = docker_files(daemon)
    del files[_OLD_DOCKER_KEYRING]
    del files[_OLD_DOCKER_SOURCE]
    files[os.fspath(_KEYRING)] = DOCKER_RELEASE_KEY
    files[os.fspath(_SOURCE)] = _REPO
    return files


def docker_package_commands(*, absent: Sequence[str] = ()) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}
    for package in _PACKAGES:
        if package not in absent:
            probe, result = package_result(package, "99.0-fictitious")
            commands[probe] = result
    return commands


def docker_absent_commands() -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    commands = docker_commands()
    probe = ("docker", "--version")
    commands[probe] = subprocess.CompletedProcess(list(probe), 1, "", "not found")
    commands.update(dict(apt_command_results(_PACKAGES)))
    gpg = os.fspath(_KEYRING)
    wget = ("wget", "-qO", f"{gpg}.partial", _KEY_URL)
    move = ("mv", "-f", f"{gpg}.partial", gpg)
    commands[wget] = completed(wget)
    commands[move] = completed(move)
    return commands


class DockerStepTests(unittest.TestCase):
    def setting_host(
        self,
        *,
        files: dict[str, str] | None = None,
        commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
    ) -> FakeHost:
        return FakeHost(
            files=docker_files(docker_policy()) if files is None else files,
            commands={
                **docker_commands(),
                **docker_package_commands(),
                ("systemctl", "restart", "systemd-journald"):
                    completed(("systemctl", "restart", "systemd-journald")),
                **(commands or {}),
            },
        )

    def assert_setting_refusal(self, host: FakeHost, *details: str) -> CheckResult:
        step = DockerEngineStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE, checked)
        for detail in details:
            self.assertIn(detail, checked.detail)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(
            (raised.exception.detail, raised.exception.fix),
            (checked.detail, checked.fix),
        )
        assert_no_host_mutation(
            self,
            host,
            {("docker", "--version"), ("docker", "compose", "version"),
             _CONTAINERD_VERIFY, _CONTAINERD_DUMP, _JOURNALD_CAT},
        )
        return checked

    def recorded_journald(self) -> str:
        return baseline_host().commands[_JOURNALD_CAT].stdout

    def test_disruptive_restart_phrases_refuse_before_any_write(self) -> None:
        docker_only = docker_files({
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "json-file",
        })
        containerd_only = docker_files(docker_policy())
        containerd_only[os.fspath(_CONTAINERD_CONFIG)] = "version = 4\n"
        journald_only = docker_files(docker_policy())
        del journald_only[os.fspath(JOURNALD_DROP_IN)]
        joined = dict(docker_only)
        joined[os.fspath(_CONTAINERD_CONFIG)] = "version = 4\n"
        del joined[os.fspath(JOURNALD_DROP_IN)]
        containerd_reads: dict[
            tuple[str, ...], subprocess.CompletedProcess[str]
        ] = {
            _CONTAINERD_VERIFY: completed(_CONTAINERD_VERIFY),
            _CONTAINERD_DUMP: containerd_dump(_CONTAINERD_DEFAULT_ROOT),
        }
        journald_reads: dict[
            tuple[str, ...], subprocess.CompletedProcess[str]
        ] = {
            _JOURNALD_CAT: completed(_JOURNALD_CAT, self.recorded_journald()),
        }
        cases: tuple[
            tuple[dict[str, str], dict[tuple[str, ...], subprocess.CompletedProcess[str]], str],
            ...,
        ] = (
            (docker_only, {}, "restarting Docker"),
            (containerd_only, containerd_reads, "restarting containerd and Docker"),
            (journald_only, journald_reads, "restarting journald"),
            (
                joined,
                {**containerd_reads, **journald_reads},
                "restarting containerd and Docker and restarting journald",
            ),
        )
        read_commands = {
            DOCKER_VERSION_ARGV,
            ("docker", "compose", "version"),
            DOCKER_ACTIVE_ARGV,
            DOCKER_PS_ARGV,
            _CONTAINERD_VERIFY,
            _CONTAINERD_DUMP,
            _JOURNALD_CAT,
        }
        for files, commands, mutation in cases:
            with self.subTest(mutation=mutation):
                host = self.setting_host(
                    files=files,
                    commands={
                        **commands,
                        DOCKER_PS_ARGV: completed(DOCKER_PS_ARGV, "other-box\tother-project\n"),
                    },
                )

                with self.assertRaises(StepFailure) as raised:
                    DockerEngineStep().apply(context(host))

                self.assertIn(f"{mutation} reaches every container on the box", raised.exception.detail)
                self.assertIn("project other-project (other-box)", raised.exception.detail)
                self.assertIn("--acknowledge-disruption", raised.exception.fix)
                assert_no_host_mutation(self, host, read_commands)

    def test_acknowledged_restart_proceeds_without_container_listing(self) -> None:
        files = docker_files({
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "json-file",
        })
        host = self.setting_host(files=files)

        DockerEngineStep().apply(
            replace(context(host), disruption_acknowledged=True)
        )

        self.assertIn(("run", (("systemctl", "restart", "docker"), True)), host.calls)
        self.assertNotIn(DOCKER_ACTIVE_ARGV, [argv for argv, _, _ in host.runs])
        self.assertNotIn(DOCKER_PS_ARGV, [argv for argv, _, _ in host.runs])

    def test_absent_docker_does_not_list_containers(self) -> None:
        host = FakeHost(
            files=docker_recipe_files(docker_policy()),
            commands=docker_absent_commands(),
        )

        DockerEngineStep().apply(context(host))

        runs = [argv for argv, _, _ in host.runs]
        self.assertIn(DOCKER_VERSION_ARGV, runs)
        self.assertNotIn(DOCKER_ACTIVE_ARGV, runs)
        self.assertNotIn(DOCKER_PS_ARGV, runs)

    def test_stopped_docker_refuses_before_any_write(self) -> None:
        files = docker_files({
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "json-file",
        })
        inactive = subprocess.CompletedProcess(list(DOCKER_ACTIVE_ARGV), 3, "inactive\n", "")
        host = self.setting_host(files=files, commands={DOCKER_ACTIVE_ARGV: inactive})

        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))

        self.assertIn("live-restore", raised.exception.detail)
        self.assertIn("Start Docker", raised.exception.fix)
        self.assertNotIn(DOCKER_PS_ARGV, [argv for argv, _, _ in host.runs])
        assert_no_host_mutation(
            self,
            host,
            {
                DOCKER_VERSION_ARGV,
                ("docker", "compose", "version"),
                DOCKER_ACTIVE_ARGV,
                _CONTAINERD_VERIFY,
                _CONTAINERD_DUMP,
                _JOURNALD_CAT,
            },
        )

    def test_insecure_registries_follows_the_plain_registry_rule(self) -> None:
        """A plain, non-loopback site registry at the VM bridge address is listed
        under insecure-registries; loopback is implicit in Docker and a hostname
        registry is TLS, so neither gets the key."""

        base_daemon: dict[str, object] = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        cases = (
            ("127.0.0.1:5000", base_daemon),
            ("192.168.122.1:5000", {**base_daemon, "insecure-registries": ["192.168.122.1:5000"]}),
            ("registry.example:5000", base_daemon),
        )
        for authority, desired in cases:
            with self.subTest(authority=authority):
                base_site = context(FakeHost()).site
                assert base_site is not None
                site = replace(base_site, registry=authority)
                host = FakeHost(files=docker_files(desired), commands=docker_commands())
                checked = DockerEngineStep().check(context(host, site=site))
                self.assertEqual(checked.disposition, Disposition.CONVERGED)
                self.assertIn(
                    f"Docker's apt source is {_OLD_DOCKER_SOURCE}, not the recipe's {_SOURCE}",
                    checked.detail,
                )
                if desired is not base_daemon:
                    without = FakeHost(files=docker_files(base_daemon), commands=docker_commands())
                    result = DockerEngineStep().check(context(without, site=site))
                    self.assertEqual(result.disposition, Disposition.DRIFT)
                    self.assertEqual(
                        result.detail,
                        f"{_DAEMON} lacks GIDEON's keys: insecure-registries",
                    )

    def test_present_packages_and_daemon_drift_run_no_apt_command(self) -> None:
        packages = (
            "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
            "docker-compose-plugin",
        )
        commands = docker_commands(
            docker_version=f"{HOST_LOCK.minimums.docker}.0.0",
            compose_version=f"{HOST_LOCK.minimums.compose}.0.0",
        )
        probes = []
        for package in packages:
            probe, result = package_result(package, "99.0-fictitious")
            commands[probe] = result
            probes.append(probe)
        host = FakeHost(
            files=docker_files({
                "data-root": "/var/lib/docker",
                "features": {"cdi": True},
                "log-driver": "json-file",
            }),
            commands=commands,
        )
        step = DockerEngineStep()

        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertEqual(
            checked.detail,
            f"{_DAEMON} lacks GIDEON's keys: log-driver",
        )
        step.apply(context(host))

        runs = [argv for argv, _, _ in host.runs]
        self.assertEqual([argv for argv in runs if argv[0] == "dpkg-query"], probes)
        self.assertFalse(any(argv[0] == "apt-get" for argv in runs))

    def test_below_floor_docker_and_compose_refuse_before_any_write(self) -> None:
        for package, short_version in (
            ("docker-ce", f"{HOST_LOCK.minimums.docker - 1}.0.0"),
            ("docker-compose-plugin", f"{HOST_LOCK.minimums.compose - 1}.0.0"),
        ):
            with self.subTest(package=package):
                floor = (
                    HOST_LOCK.minimums.docker if package == "docker-ce"
                    else HOST_LOCK.minimums.compose
                )
                commands = docker_commands(
                    docker_version=(
                        short_version if package == "docker-ce"
                        else f"{HOST_LOCK.minimums.docker}.0.0"
                    ),
                    compose_version=(
                        short_version if package == "docker-compose-plugin"
                        else f"{HOST_LOCK.minimums.compose}.0.0"
                    ),
                )
                files = docker_files({"data-root": "/var/lib/docker"})
                step = DockerEngineStep()
                present_source = step.check(context(FakeHost(files=files, commands=commands)))
                self.assertEqual(present_source.disposition, Disposition.UNFIXABLE)
                del files[_OLD_DOCKER_SOURCE]
                host = FakeHost(files=files, commands=commands)
                expected = f"{package} is at {floor - 1}.0, below the floor {floor}"

                checked = step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertEqual(checked.detail, expected)
                self.assertEqual(present_source.detail, expected)
                self.assertIn(f"Upgrade {package} to at least {floor}", checked.fix)
                self.assertIn("docs/runbooks/install-upgrade.md §9", checked.fix)

                before_apply = len(host.calls)
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                self.assertEqual(raised.exception.fix, checked.fix)
                apply_calls = host.calls[before_apply:]
                self.assertFalse(any(
                    method in {"write_text", "mkdir", "unlink"}
                    for method, _ in apply_calls
                ))
                for method, arguments in apply_calls:
                    if method == "run":
                        assert isinstance(arguments, tuple)
                        self.assertIn(arguments[0], {
                            ("docker", "--version"), ("docker", "compose", "version"),
                        })

    def test_absent_or_unparsed_docker_or_compose_version_is_drift(self) -> None:
        for probe, detail, fix_text in (
            (("docker", "--version"), "Docker is not installed", "Docker engine"),
            (
                ("docker", "compose", "version"),
                "the Docker Compose plugin is not installed",
                "Docker Compose plugin",
            ),
        ):
            for output in (
                subprocess.CompletedProcess(list(probe), 1, "", "not found"),
                completed(probe, "version unavailable\n"),
            ):
                with self.subTest(probe=probe, output=output):
                    commands = docker_commands(
                        docker_version=f"{HOST_LOCK.minimums.docker}.0.0",
                        compose_version=f"{HOST_LOCK.minimums.compose}.0.0",
                    )
                    commands[probe] = output
                    daemon = {
                        "data-root": "/var/lib/docker",
                        "features": {"cdi": True},
                        "log-driver": "journald",
                    }
                    files = (
                        docker_recipe_files(daemon)
                        if probe == ("docker", "--version")
                        else docker_files(daemon)
                    )
                    host = FakeHost(files=files, commands=commands)

                    checked = DockerEngineStep().check(context(host))

                    self.assertEqual(checked.disposition, Disposition.DRIFT)
                    self.assertEqual(checked.detail, detail)
                    self.assertIn(f"Install the locked {fix_text}", checked.fix)
                    self.assertEqual(host.runs[0][0], ("docker", "--version"))

    def test_containerd_config_text_is_exact(self) -> None:
        self.assertEqual(
            _CONTAINERD_TEXT,
            "version = 4\n"
            "root = '/var/lib/docker/containerd'\n"
            "disabled_plugins = ['io.containerd.grpc.v1.cri']\n",
        )

    def test_containerd_config_missing_and_different_are_drift(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        missing_files = docker_files(daemon)
        del missing_files[os.fspath(_CONTAINERD_CONFIG)]
        missing = DockerEngineStep().check(
            context(FakeHost(
                files=missing_files,
                commands=docker_commands(containerd_root=_CONTAINERD_DEFAULT_ROOT),
            ))
        )
        self.assertEqual(missing.disposition, Disposition.DRIFT)
        self.assertIn("config.toml is at the package default", missing.detail)
        self.assertIn("Run provision", missing.fix)

        different_files = docker_files(daemon)
        different_files[os.fspath(_CONTAINERD_CONFIG)] = "wrong\n"
        different = DockerEngineStep().check(
            context(FakeHost(
                files=different_files,
                commands=docker_commands(
                    containerd_verify_stdout="", containerd_root=_CONTAINERD_DEFAULT_ROOT
                ),
            ))
        )
        self.assertEqual(different.disposition, Disposition.DRIFT)
        self.assertIn("config.toml is at the package default", different.detail)
        self.assertIn("Run provision", different.fix)

    def test_populated_default_store_with_empty_desired_store_is_unfixable(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        snapshot = _CONTAINERD_DEFAULT_ROOT / _CONTAINERD_STORE_PATHS[0] / "snapshot-1"
        host = FakeHost(
            files={**docker_files(daemon), os.fspath(snapshot): ""},
            commands=docker_commands(),
        )
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn(os.fspath(_CONTAINERD_DEFAULT_ROOT), result.detail)
        self.assertIn(os.fspath(_CONTAINERD_ROOT), result.detail)
        self.assertIn("docs/runbooks/install-upgrade.md §7", result.fix)

    def test_store_is_converged_when_both_roots_are_populated(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        default_snapshot = _CONTAINERD_DEFAULT_ROOT / _CONTAINERD_STORE_PATHS[0] / "snapshot-1"
        desired_blob = _CONTAINERD_ROOT / _CONTAINERD_STORE_PATHS[1] / "blob-1"
        host = FakeHost(
            files={
                **docker_files(daemon),
                os.fspath(default_snapshot): "",
                os.fspath(desired_blob): "",
            },
            commands=docker_commands(),
        )
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(
            f"Docker's apt source is {_OLD_DOCKER_SOURCE}, not the recipe's {_SOURCE}",
            result.detail,
        )

    def test_empty_store_is_converged_on_a_fresh_host(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        host = FakeHost(files=docker_files(daemon), commands=docker_commands())
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(
            f"Docker's apt source is {_OLD_DOCKER_SOURCE}, not the recipe's {_SOURCE}",
            result.detail,
        )

    def test_unlistable_store_directory_is_unfixable_and_names_path(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        blocked = _CONTAINERD_DEFAULT_ROOT / _CONTAINERD_STORE_PATHS[0]
        host = PermissionErrorHost(
            blocked,
            files=docker_files(daemon),
            commands=docker_commands(),
        )
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn(os.fspath(blocked), result.detail)

        call_count = len(host.calls)
        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))
        self.assertIn(os.fspath(blocked), raised.exception.detail)
        self.assertEqual(
            [call for call in host.calls[call_count:] if call[0] in {"write_text", "run"}],
            [],
        )

    def test_populated_store_apply_refuses_before_mutating(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        snapshot = _CONTAINERD_DEFAULT_ROOT / _CONTAINERD_STORE_PATHS[0] / "snapshot-1"
        host = FakeHost(
            files={**docker_files(daemon), os.fspath(snapshot): ""},
            commands=docker_commands(),
        )
        with self.assertRaises(StepFailure) as raised:
            DockerEngineStep().apply(context(host))
        self.assertIn(os.fspath(_CONTAINERD_DEFAULT_ROOT), raised.exception.detail)
        self.assertEqual(
            [call for call in host.calls if call[0] in {"write_text", "run"}],
            [],
        )

    def test_containerd_change_restarts_containerd_before_enabling_docker(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        commands = docker_commands(
            containerd_verify_stdout="", containerd_root=_CONTAINERD_DEFAULT_ROOT
        )
        commands.update(dict(apt_command_results((
            "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
            "docker-compose-plugin",
        ))))
        files = docker_files(daemon)
        files[os.fspath(_CONTAINERD_CONFIG)] = "wrong\n"
        host = FakeHost(files=files, commands=commands)
        DockerEngineStep().apply(context(host))

        systemctl_calls: list[tuple[str, ...]] = []
        for method, arguments in host.calls:
            if method != "run" or not isinstance(arguments, tuple):
                continue
            command = arguments[0]
            if (
                isinstance(command, tuple)
                and command[0] == "systemctl"
                and command[1] in {"enable", "restart"}
            ):
                systemctl_calls.append(command)
        self.assertEqual(
            systemctl_calls,
            [
                ("systemctl", "enable", "--now", "containerd"),
                ("systemctl", "restart", "containerd"),
                ("systemctl", "enable", "--now", "docker"),
                ("systemctl", "restart", "docker"),
            ],
        )

    def test_disabled_containerd_drifts_and_apply_enables_without_restart(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        commands = docker_commands(containerd_enabled=False)
        host = FakeHost(files=docker_files(daemon), commands=commands)
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("containerd", result.detail)

        enable = ("systemctl", "enable", "--now", "containerd")
        host.commands[enable] = completed(enable)
        host.commands.update(dict(apt_command_results((
            "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
            "docker-compose-plugin",
        ))))
        DockerEngineStep().apply(context(host))
        self.assertIn(("run", (enable, True)), host.calls)
        self.assertNotIn(
            ("run", (("systemctl", "restart", "containerd"), True)),
            host.calls,
        )

    def test_daemon_json_is_compared_semantically_and_proxy_is_site_driven(self) -> None:
        daemon = {
            "log-driver": "journald",
            "features": {"cdi": True},
            "data-root": "/var/lib/docker",
        }
        host = FakeHost(files=docker_files(daemon), commands=docker_commands())
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertIn(
            f"Docker's apt source is {_OLD_DOCKER_SOURCE}, not the recipe's {_SOURCE}",
            checked.detail,
        )

        site = context(host).site
        assert site is not None
        proxied = replace(site, egress_proxy="http://proxy.example:3128")
        result = DockerEngineStep().check(context(host, site=proxied))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertEqual(
            result.detail,
            f"{_DAEMON} lacks GIDEON's keys: proxies.http-proxy, proxies.https-proxy",
        )

    def test_journald_change_restarts_journald(self) -> None:
        daemon = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        restart = ("systemctl", "restart", "systemd-journald")
        enable = ("systemctl", "enable", "--now", "docker")
        commands = docker_commands(
            journald_cat_stdout=(
                "# /etc/systemd/journald.conf\n[Journal]\n# Storage=auto\n"
                f"# {JOURNALD_DROP_IN}\n[Journal]\nStorage=volatile\n"
            )
        )
        commands.update(dict(apt_command_results((
            "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
            "docker-compose-plugin",
        ))))
        commands.update({
            restart: completed(restart),
            enable: completed(enable),
        })
        host = FakeHost(
            files=docker_files(daemon, journald="[Journal]\nStorage=volatile\n"),
            commands=commands,
        )
        DockerEngineStep().apply(context(host))
        self.assertIn(("run", (restart, True)), host.calls)

    def test_journald_later_volatile_storage_refuses_before_mutation(self) -> None:
        later = "/etc/systemd/journald.conf.d/90-other.conf"
        output = docker_commands()[_JOURNALD_CAT].stdout
        output += f"# {later}\n[Journal]\nStorage=volatile\n"
        host = self.setting_host(commands={_JOURNALD_CAT: completed(_JOURNALD_CAT, output)})
        self.assert_setting_refusal(
            host, "journald storage", "Storage=volatile", "persistent storage", later
        )

    def test_journald_outside_auto_depends_on_journal_directory(self) -> None:
        later = "/etc/systemd/journald.conf.d/90-other.conf"
        output = docker_commands()[_JOURNALD_CAT].stdout
        output += f"# {later}\n[Journal]\nStorage=auto\n"
        commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
            _JOURNALD_CAT: completed(_JOURNALD_CAT, output)
        }
        self.assert_setting_refusal(
            self.setting_host(commands=commands),
            "journald storage", "Storage=auto without /var/log/journal", later,
        )

        files = docker_files(docker_policy())
        files["/var/log/journal"] = ""
        host = self.setting_host(files=files, commands=commands)
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
        self.assertIn(f"journald's Storage is set by {later}", checked.detail)
        host.calls.clear()
        DockerEngineStep().apply(context(host))
        self.assertNotIn(("run", (("systemctl", "restart", "systemd-journald"), True)), host.calls)
        self.assertFalse(any(call[0] == "write_text" for call in host.calls))

    def test_journald_all_unset_without_directory_writes_own_default(self) -> None:
        files = docker_files(docker_policy())
        del files[os.fspath(JOURNALD_DROP_IN)]
        output = self.recorded_journald()
        host = self.setting_host(
            files=files,
            commands={_JOURNALD_CAT: completed(_JOURNALD_CAT, output)},
        )
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT, checked)
        self.assertIn(f"{JOURNALD_DROP_IN} is missing", checked.detail)
        host.calls.clear()
        DockerEngineStep().apply(context(host))
        drop_in = host.files[os.fspath(JOURNALD_DROP_IN)]
        self.assertIn(f"MaxRetentionSec={JOURNAL_RETENTION_DAYS}day", drop_in.splitlines())
        self.assertEqual(
            drop_in.encode(),
            b"[Journal]\nStorage=persistent\nSystemMaxUse=50G\nMaxRetentionSec=90day\n",
        )
        self.assertEqual(
            [call for call in host.calls if call[0] == "write_text"],
            [("write_text", (os.fspath(JOURNALD_DROP_IN), _JOURNALD_TEXT))],
        )
        self.assertIn(("run", (("systemctl", "restart", "systemd-journald"), True)), host.calls)

    def test_journald_outside_cap_keeps_absent_or_different_drop_in(self) -> None:
        later = "/etc/systemd/journald.conf.d/90-other.conf"
        for own in (None, "[Journal]\nSystemMaxUse=9G\n"):
            with self.subTest(own=own):
                files = docker_files(docker_policy())
                if own is None:
                    del files[os.fspath(JOURNALD_DROP_IN)]
                else:
                    files[os.fspath(JOURNALD_DROP_IN)] = own
                files["/var/log/journal"] = ""
                output = self.recorded_journald()
                if own is not None:
                    output += f"# {JOURNALD_DROP_IN}\n{own}"
                output += f"# {later}\n[Journal]\nSystemMaxUse=7G\n"
                host = self.setting_host(
                    files=files, commands={_JOURNALD_CAT: completed(_JOURNALD_CAT, output)}
                )
                checked = DockerEngineStep().check(context(host))
                self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
                self.assertIn(f"journald's SystemMaxUse is set by {later}", checked.detail)
                host.calls.clear()
                DockerEngineStep().apply(context(host))
                self.assertEqual(host.files.get(os.fspath(JOURNALD_DROP_IN)), own)
                self.assertFalse(any(call[0] == "write_text" for call in host.calls))
                self.assertNotIn(
                    ("run", (("systemctl", "restart", "systemd-journald"), True)), host.calls
                )

    def test_recorded_journald_comments_do_not_open_a_file(self) -> None:
        files = docker_files(docker_policy())
        del files[os.fspath(JOURNALD_DROP_IN)]
        output = self.recorded_journald()
        self.assertIn("# /etc/ if the original file is shipped in /usr/)", output)
        output = output.replace("[Journal]\n", "[Journal]\nStorage=persistent\n", 1)
        host = self.setting_host(
            files=files, commands={_JOURNALD_CAT: completed(_JOURNALD_CAT, output)}
        )
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
        self.assertIn("journald's Storage is set by /etc/systemd/journald.conf", checked.detail)

    def test_failing_journald_reader_refuses_before_mutation(self) -> None:
        host = self.setting_host(commands={
            _JOURNALD_CAT: subprocess.CompletedProcess(
                list(_JOURNALD_CAT), 2, "", "fictitious journald error\nsecond line\n"
            )
        })
        self.assert_setting_refusal(host, "systemd-analyze", "fictitious journald error")

    def test_package_default_containerd_writes_and_restarts_both(self) -> None:
        files = docker_files(docker_policy())
        files[os.fspath(_CONTAINERD_CONFIG)] = "version = 4\n"
        host = self.setting_host(
            files=files,
            commands={
                _CONTAINERD_VERIFY: completed(_CONTAINERD_VERIFY, ""),
                _CONTAINERD_DUMP: containerd_dump(_CONTAINERD_DEFAULT_ROOT),
            },
        )
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT, checked)
        self.assertIn("config.toml is at the package default", checked.detail)
        host.calls.clear()
        DockerEngineStep().apply(context(host))
        self.assertEqual(host.files[os.fspath(_CONTAINERD_CONFIG)], _CONTAINERD_TEXT)
        self.assertEqual(
            [call for call in host.calls if call[0] == "write_text"],
            [("write_text", (os.fspath(_CONTAINERD_CONFIG), _CONTAINERD_TEXT))],
        )
        restarts = [
            call[1][0] for call in host.calls
            if call[0] == "run" and isinstance(call[1], tuple)
            and call[1][0] in {
                ("systemctl", "restart", "containerd"),
                ("systemctl", "restart", "docker"),
            }
        ]
        self.assertEqual(restarts, [
            ("systemctl", "restart", "containerd"),
            ("systemctl", "restart", "docker"),
        ])

    def test_moved_containerd_root_is_met_without_writing_or_restarting(self) -> None:
        files = docker_files(docker_policy())
        moved = f"version = 3\nroot = '{_CONTAINERD_ROOT}'\n"
        files[os.fspath(_CONTAINERD_CONFIG)] = moved
        host = self.setting_host(files=files)
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
        self.assertIn(
            f"{_CONTAINERD_CONFIG} is not provision's text, its root is {_CONTAINERD_ROOT}",
            checked.detail,
        )
        host.calls.clear()
        DockerEngineStep().apply(context(host))
        self.assertEqual(host.files[os.fspath(_CONTAINERD_CONFIG)], moved)
        self.assertFalse(any(call[0] == "write_text" for call in host.calls))
        self.assertNotIn(("run", (("systemctl", "restart", "containerd"), True)), host.calls)
        self.assertNotIn(("run", (("systemctl", "restart", "docker"), True)), host.calls)

    def test_modified_containerd_root_shortfalls_refuse_before_mutation(self) -> None:
        # A modified file without root runs on the package's root.
        for config, root in (
            ("version = 4\n", _CONTAINERD_DEFAULT_ROOT),
            ("root = '/srv/other-containerd'\n", "/srv/other-containerd"),
        ):
            with self.subTest(config=config):
                files = docker_files(docker_policy())
                files[os.fspath(_CONTAINERD_CONFIG)] = config
                self.assert_setting_refusal(
                    self.setting_host(
                        files=files, commands={_CONTAINERD_DUMP: containerd_dump(root)}
                    ),
                    "containerd root", os.fspath(root), os.fspath(_CONTAINERD_ROOT),
                    f"set by {_CONTAINERD_CONFIG}",
                )

    def test_an_import_moving_the_root_is_judged_by_the_root_in_effect(self) -> None:
        own = docker_files(docker_policy())
        package_default = docker_files(docker_policy())
        package_default[os.fspath(_CONTAINERD_CONFIG)] = "version = 4\n"
        absent = docker_files(docker_policy())
        del absent[os.fspath(_CONTAINERD_CONFIG)]
        for name, files in (("own", own), ("package default", package_default), ("absent", absent)):
            with self.subTest(name=name, root="short"):
                self.assert_setting_refusal(
                    self.setting_host(files=files, commands={
                        _CONTAINERD_VERIFY: completed(_CONTAINERD_VERIFY, ""),
                        _CONTAINERD_DUMP: containerd_dump("/srv/shared-containerd"),
                    }),
                    "containerd root", "/srv/shared-containerd",
                    f"set by a file {_CONTAINERD_CONFIG} imports",
                )
        with self.subTest(name="package default", root="met"):
            host = self.setting_host(files=package_default, commands={
                _CONTAINERD_VERIFY: completed(_CONTAINERD_VERIFY, ""),
            })
            checked = DockerEngineStep().check(context(host))
            self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
            self.assertIn("is not provision's text", checked.detail)
            host.calls.clear()
            DockerEngineStep().apply(context(host))
            self.assertFalse(any(call[0] == "write_text" for call in host.calls))

    def test_containerd_configuration_dump_failure_refuses_before_mutation(self) -> None:
        files = docker_files(docker_policy())
        files[os.fspath(_CONTAINERD_CONFIG)] = "root = [\n"
        host = self.setting_host(files=files, commands={
            _CONTAINERD_DUMP: subprocess.CompletedProcess(
                list(_CONTAINERD_DUMP), 1, "",
                'time="fictitious" level=error msg="Failure unmarshaling TOML"\n'
                "containerd: failed to unmarshal TOML at row 1 column 8\n",
            )
        })
        self.assert_setting_refusal(
            host, "containerd could not report its configuration",
            "failed to unmarshal TOML at row 1 column 8",
        )

    def test_failing_containerd_verification_refuses_before_mutation(self) -> None:
        files = docker_files(docker_policy())
        files[os.fspath(_CONTAINERD_CONFIG)] = "version = 4\n"
        host = self.setting_host(files=files, commands={
            _CONTAINERD_VERIFY: subprocess.CompletedProcess(
                list(_CONTAINERD_VERIFY), 2, "", "fictitious dpkg error\nsecond line\n"
            ),
            _CONTAINERD_DUMP: containerd_dump(_CONTAINERD_DEFAULT_ROOT),
        })
        self.assert_setting_refusal(host, "dpkg could not verify", "fictitious dpkg error")

    def test_populated_store_refuses_before_containerd_and_journald_readings(self) -> None:
        snapshot = _CONTAINERD_DEFAULT_ROOT / _CONTAINERD_STORE_PATHS[0] / "snapshot-1"
        files = docker_files(docker_policy())
        files[os.fspath(snapshot)] = ""
        host = self.setting_host(files=files)
        DockerEngineStep().check(context(host))
        self.assertNotIn(("run", (_CONTAINERD_VERIFY, False)), host.calls)
        self.assertNotIn(("run", (_JOURNALD_CAT, False)), host.calls)
        self.assert_setting_refusal(
            host, os.fspath(_CONTAINERD_DEFAULT_ROOT), os.fspath(_CONTAINERD_ROOT)
        )
        self.assertNotIn(("run", (_CONTAINERD_VERIFY, False)), host.calls)
        self.assertNotIn(("run", (_JOURNALD_CAT, False)), host.calls)


class DockerSourceTests(unittest.TestCase):
    def _assert_refusal(self, host: FakeHost, named: str) -> CheckResult:
        step = DockerEngineStep()
        checked = step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertIn(named, checked.detail)
        before_apply = len(host.calls)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(raised.exception.detail, checked.detail)
        self.assertEqual(raised.exception.fix, checked.fix)
        for method, arguments in host.calls[before_apply:]:
            self.assertNotIn(method, {"write_text", "mkdir", "unlink"})
            if method == "run":
                assert isinstance(arguments, tuple)
                argv = arguments[0]
                assert isinstance(argv, tuple)
                self.assertNotIn(argv[0], {"apt-get", "wget", "mv", "systemctl", "dpkg"})
        return checked

    def test_two_sources_refuse_before_any_mutation(self) -> None:
        files = docker_files(docker_policy())
        files[os.fspath(_SOURCE)] = _REPO
        host = FakeHost(files=files, commands=docker_absent_commands())
        checked = self._assert_refusal(host, _OLD_DOCKER_SOURCE)
        self.assertIn(os.fspath(_SOURCE), checked.detail)
        self.assertIn("2 apt sources", checked.detail)

    def test_foreign_source_refuses_when_docker_is_absent(self) -> None:
        foreign_files = docker_files(docker_policy())
        recipe_path_files = docker_recipe_files(docker_policy())
        recipe_path_files[os.fspath(_SOURCE)] = _REPO.replace(
            os.fspath(_KEYRING), "/etc/apt/keyrings/other.asc"
        )
        for files, path in (
            (foreign_files, _OLD_DOCKER_SOURCE),
            (recipe_path_files, os.fspath(_SOURCE)),
        ):
            with self.subTest(path=path):
                checked = self._assert_refusal(
                    FakeHost(files=files, commands=docker_absent_commands()), path
                )
                self.assertIn("not the recipe's source", checked.detail)

    def test_disabled_recipe_path_refuses_without_changing_its_bytes(self) -> None:
        files = docker_recipe_files(docker_policy())
        files[os.fspath(_SOURCE)] = _REPO + "Enabled: false\n"
        host = FakeHost(files=files, commands=docker_absent_commands())
        before = host.files[os.fspath(_SOURCE)]
        checked = self._assert_refusal(host, os.fspath(_SOURCE))
        self.assertIn("holds no enabled entry", checked.detail)
        self.assertEqual(host.files[os.fspath(_SOURCE)], before)

    def test_recipe_entry_drift_keeps_source_and_fetches_only_empty_keyring(self) -> None:
        for key in (None, "", DOCKER_RELEASE_KEY):
            with self.subTest(key=key):
                files = docker_recipe_files(docker_policy())
                if key is None:
                    del files[os.fspath(_KEYRING)]
                else:
                    files[os.fspath(_KEYRING)] = key
                files[f"{_KEYRING}.partial"] = DOCKER_RELEASE_KEY
                host = FakeHost(files=files, commands=docker_absent_commands())
                checked = DockerEngineStep().check(context(host))
                self.assertEqual(checked.disposition, Disposition.DRIFT)
                self.assertEqual(checked.detail, "Docker is not installed")

                DockerEngineStep().apply(context(host))

                self.assertEqual(host.files[os.fspath(_SOURCE)], _REPO)
                self.assertFalse(
                    any(method == "write_text" and arguments[0] == os.fspath(_SOURCE)
                        for method, arguments in host.calls if isinstance(arguments, tuple))
                )
                wget = ("wget", "-qO", f"{_KEYRING}.partial", _KEY_URL)
                self.assertEqual(("run", (wget, True)) in host.calls, key is None or key == "")

    def test_recipe_entry_with_folded_or_padded_signed_by_is_the_recipe(self) -> None:
        for text in (
            _REPO.replace(f"Signed-By: {_KEYRING}\n", f"Signed-By: {_KEYRING}  \n"),
            _REPO.replace(f"Signed-By: {_KEYRING}\n", f"Signed-By:\n {_KEYRING}\n"),
        ):
            with self.subTest(text=text):
                files = docker_recipe_files(docker_policy())
                files[os.fspath(_SOURCE)] = text
                host = FakeHost(files=files, commands=docker_absent_commands())
                checked = DockerEngineStep().check(context(host))
                self.assertEqual(checked.disposition, Disposition.DRIFT)
                self.assertEqual(checked.detail, "Docker is not installed")

    def test_absent_docker_without_source_writes_recipe_before_install(self) -> None:
        files = docker_recipe_files(docker_policy())
        del files[os.fspath(_KEYRING)]
        del files[os.fspath(_SOURCE)]
        files["/etc/apt/sources.list.d/ubuntu.sources.curtin.orig"] = _REPO
        files[f"{_KEYRING}.partial"] = DOCKER_RELEASE_KEY
        host = FakeHost(files=files, commands=docker_absent_commands())
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertEqual(checked.detail, "Docker is not installed")

        DockerEngineStep().apply(context(host))

        move = ("mv", "-f", f"{_KEYRING}.partial", os.fspath(_KEYRING))
        moved = host.calls.index(("run", (move, True)))
        written = next(
            index for index, call in enumerate(host.calls)
            if call[0] == "write_text"
            and isinstance(call[1], tuple)
            and call[1][0] == os.fspath(_SOURCE)
        )
        installed = host.calls.index(("run", (("apt-get", "update"), True)))
        self.assertLess(moved, written)
        self.assertLess(written, installed)
        self.assertIn(
            ("run", (("apt-get", "install", "-y", *_PACKAGES), True)), host.calls
        )
        self.assertEqual(host.files[os.fspath(_SOURCE)], _REPO)

    def test_present_docker_without_source_converges_when_packages_are_installed(self) -> None:
        files = docker_files(docker_policy())
        del files[_OLD_DOCKER_SOURCE]
        commands = docker_commands()
        commands.update(docker_package_commands())
        host = FakeHost(files=files, commands=commands)

        checked = DockerEngineStep().check(context(host))

        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertNotIn("apt source is", checked.detail)
        probes = [argv for argv, _, _ in host.runs if argv[0] == "dpkg-query"]
        self.assertEqual(len(probes), len(_PACKAGES))

    def test_old_source_text_is_accepted_and_reported(self) -> None:
        files = docker_files(docker_policy())
        host = FakeHost(files=files, commands=docker_commands())
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertIn(
            f"Docker's apt source is {_OLD_DOCKER_SOURCE}, not the recipe's {_SOURCE}",
            checked.detail,
        )

    def test_foreign_source_at_recipe_path_is_reported_with_its_entry(self) -> None:
        files = docker_recipe_files(docker_policy())
        files[os.fspath(_SOURCE)] = _REPO.replace(
            os.fspath(_KEYRING), "/etc/apt/keyrings/other.asc"
        )
        host = FakeHost(files=files, commands=docker_commands())
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertIn(
            f"Docker's apt source {_SOURCE} is not the recipe's entry",
            checked.detail,
        )

    def test_present_docker_with_foreign_entry_writes_no_apt_source(self) -> None:
        files = docker_files(docker_policy())
        commands = docker_commands()
        commands.update(docker_package_commands())
        host = FakeHost(files=files, commands=commands)
        before = dict(host.files)
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertIn(_OLD_DOCKER_SOURCE, checked.detail)

        DockerEngineStep().apply(context(host))

        self.assertEqual(host.files[_OLD_DOCKER_SOURCE], before[_OLD_DOCKER_SOURCE])
        self.assertEqual(host.files[_OLD_DOCKER_KEYRING], before[_OLD_DOCKER_KEYRING])
        self.assertNotIn(os.fspath(_SOURCE), host.files)
        self.assertFalse(any(argv[0] in {"wget", "mv"} for argv, _, _ in host.runs))

    def test_missing_compose_with_an_entry_installs_without_writing_a_source(self) -> None:
        files = docker_files(docker_policy())
        commands = docker_commands()
        compose = ("docker", "compose", "version")
        commands[compose] = subprocess.CompletedProcess(list(compose), 1, "", "not found")
        commands.update(docker_package_commands(absent=("docker-compose-plugin",)))
        commands.update(dict(apt_command_results(("docker-compose-plugin",))))
        host = FakeHost(files=files, commands=commands)
        checked = DockerEngineStep().check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("Compose plugin", checked.detail)

        DockerEngineStep().apply(context(host))

        self.assertIn(
            ("run", (("apt-get", "install", "-y", "docker-compose-plugin"), True)),
            host.calls,
        )
        self.assertFalse(any(argv[0] in {"wget", "mv"} for argv, _, _ in host.runs))
        self.assertNotIn(os.fspath(_SOURCE), host.files)

    def test_present_docker_without_source_refuses_missing_buildx(self) -> None:
        files = docker_files(docker_policy())
        del files[_OLD_DOCKER_SOURCE]
        commands = docker_commands()
        commands.update(docker_package_commands(absent=("docker-buildx-plugin",)))
        checked = self._assert_refusal(
            FakeHost(files=files, commands=commands), "docker-buildx-plugin"
        )
        self.assertIn("no apt source serves", checked.detail)
        self.assertIn(os.fspath(_SOURCE), checked.fix)

    def test_unreadable_source_refuses_with_its_path(self) -> None:
        class UnreadableSourceHost(FakeHost):
            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                if os.fspath(path) == os.fspath(_SOURCE):
                    raise PermissionError("access denied")
                return super().read_text(path, encoding=encoding)

        host = UnreadableSourceHost(
            files=docker_recipe_files(docker_policy()), commands=docker_commands()
        )
        checked = self._assert_refusal(host, os.fspath(_SOURCE))
        self.assertIn("access denied", checked.detail)

    def test_apply_write_set_follows_source_and_engine_state(self) -> None:
        no_source = docker_recipe_files(docker_policy())
        del no_source[os.fspath(_SOURCE)]
        del no_source[os.fspath(_KEYRING)]
        no_source_with_key = docker_recipe_files(docker_policy())
        del no_source_with_key[os.fspath(_SOURCE)]
        ignored_source = dict(no_source)
        ignored_source["/etc/apt/sources.list.d/ubuntu.sources.curtin.orig"] = _REPO
        recipe_without_key = docker_recipe_files(docker_policy())
        del recipe_without_key[os.fspath(_KEYRING)]
        empty_keyring = docker_recipe_files(docker_policy())
        empty_keyring[os.fspath(_KEYRING)] = ""
        foreign_recipe = docker_recipe_files(docker_policy())
        foreign_recipe[os.fspath(_SOURCE)] = _REPO.replace(
            os.fspath(_KEYRING), "/etc/apt/keyrings/other.asc"
        )
        disabled = docker_recipe_files(docker_policy())
        disabled[os.fspath(_SOURCE)] += "Enabled: no\n"
        two_sources = docker_files(docker_policy())
        two_sources[os.fspath(_SOURCE)] = _REPO
        present_no_source = docker_files(docker_policy())
        del present_no_source[_OLD_DOCKER_SOURCE]
        installed = docker_commands()
        installed.update(docker_package_commands())
        missing_buildx = docker_commands()
        missing_buildx.update(docker_package_commands(absent=("docker-buildx-plugin",)))
        missing_compose = docker_commands()
        compose_probe = ("docker", "compose", "version")
        missing_compose[compose_probe] = subprocess.CompletedProcess(
            list(compose_probe), 1, "", "not found"
        )
        missing_compose.update(docker_package_commands(absent=("docker-compose-plugin",)))
        missing_compose.update(dict(apt_command_results(("docker-compose-plugin",))))
        cases = (
            ("absent, no source", no_source, docker_absent_commands(), True, True, False),
            ("absent, no source, present key", no_source_with_key, docker_absent_commands(), True, False, False),
            ("absent, ignored extension", ignored_source, docker_absent_commands(), True, True, False),
            ("absent, recipe, no key", recipe_without_key, docker_absent_commands(), False, True, False),
            ("absent, recipe, empty key", empty_keyring, docker_absent_commands(), False, True, False),
            ("absent, recipe, present key", docker_recipe_files(docker_policy()), docker_absent_commands(), False, False, False),
            ("absent, foreign", docker_files(docker_policy()), docker_absent_commands(), False, False, True),
            ("absent, foreign at recipe path", foreign_recipe, docker_absent_commands(), False, False, True),
            ("absent, disabled", disabled, docker_absent_commands(), False, False, True),
            ("absent, two sources", two_sources, docker_absent_commands(), False, False, True),
            ("present, foreign", docker_files(docker_policy()), installed, False, False, False),
            ("present, foreign at recipe path", foreign_recipe, installed, False, False, False),
            ("present, recipe", docker_recipe_files(docker_policy()), installed, False, False, False),
            ("present, compose missing", docker_files(docker_policy()), missing_compose, False, False, False),
            ("present, no source", present_no_source, installed, False, False, False),
            ("present, missing buildx", present_no_source, missing_buildx, False, False, True),
        )
        allowed = {
            os.fspath(_KEYRING), os.fspath(_SOURCE), "/etc/docker/daemon.json",
            os.fspath(_CONTAINERD_CONFIG), "/etc/systemd/journald.conf.d/gideon.conf",
        }
        for name, files, commands, writes_source, fetches_key, refuses in cases:
            with self.subTest(name=name):
                if fetches_key:
                    files[f"{_KEYRING}.partial"] = DOCKER_RELEASE_KEY
                host = FakeHost(files=files, commands=commands)
                if refuses:
                    with self.assertRaises(StepFailure):
                        DockerEngineStep().apply(context(host))
                else:
                    DockerEngineStep().apply(context(host))
                writes = [arguments[0] for method, arguments in host.calls
                          if method == "write_text" and isinstance(arguments, tuple)]
                self.assertTrue(set(writes) <= allowed)
                self.assertEqual(os.fspath(_SOURCE) in writes, writes_source)
                if os.fspath(_KEYRING) in writes:
                    self.assertTrue(fetches_key)
                fetched = any(
                    argv == ("mv", "-f", f"{_KEYRING}.partial", os.fspath(_KEYRING))
                    for argv, _, _ in host.runs
                )
                self.assertEqual(fetched, fetches_key)


class DockerOwnedKeyTests(unittest.TestCase):
    """The shared daemon file through the provision step's Host seam: GIDEON's keys alone."""

    def setUp(self) -> None:
        self.step = DockerEngineStep()
        self.daemon: dict[str, object] = {
            "data-root": "/var/lib/docker",
            "features": {"cdi": True},
            "log-driver": "journald",
        }
        self.commands = docker_commands(
            docker_version=f"{HOST_LOCK.minimums.docker}.0.0",
            compose_version=f"{HOST_LOCK.minimums.compose}.0.0",
        )
        for package in (
            "docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
            "docker-compose-plugin",
        ):
            probe, result = package_result(package, "99.0-fictitious")
            self.commands[probe] = result
        site = context(FakeHost()).site
        if site is None:
            self.fail("the example site did not load")
        self.site = site

    def _host(self, daemon: Mapping[str, object]) -> FakeHost:
        return FakeHost(files=docker_recipe_files(daemon), commands=self.commands)

    def _daemon_writes(self, host: FakeHost) -> list[str]:
        return [
            arguments[1]
            for method, arguments in host.calls
            if method == "write_text"
            and isinstance(arguments, tuple)
            and arguments[0] == os.fspath(_DAEMON)
        ]

    def _docker_restarts(self, host: FakeHost) -> int:
        return host.calls.count(("run", (("systemctl", "restart", "docker"), True)))

    def test_foreign_runtime_is_reported_without_daemon_write_or_restart(self) -> None:
        """A foreign key on a converged file is kept, reported, and costs no restart."""

        daemon = {**self.daemon, "runtimes": {"custom": {"path": "/usr/bin/custom"}}}
        host = self._host(daemon)
        checked = self.step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertEqual(
            checked.detail,
            "Docker, containerd, and their host policies are current; "
            "daemon.json also holds keys GIDEON does not own: runtimes",
        )

        self.step.apply(context(host))
        self.assertEqual(self._daemon_writes(host), [])
        self.assertEqual(self._docker_restarts(host), 0)
        self.assertEqual(json.loads(host.files[os.fspath(_DAEMON)]), daemon)

    def test_absent_and_default_log_driver_set_once_and_keep_runtime(self) -> None:
        """An absent or package-default key is set, Docker restarts once, and the recheck converges."""

        for value in (None, "json-file"):
            with self.subTest(value=value):
                daemon = {**self.daemon, "runtimes": {"custom": {}}}
                if value is None:
                    del daemon["log-driver"]
                else:
                    daemon["log-driver"] = value
                host = self._host(daemon)
                checked = self.step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.DRIFT)
                self.assertEqual(checked.detail, f"{_DAEMON} lacks GIDEON's keys: log-driver")

                self.step.apply(context(host))
                self.assertEqual(len(self._daemon_writes(host)), 1)
                self.assertEqual(self._docker_restarts(host), 1)
                written = json.loads(host.files[os.fspath(_DAEMON)])
                self.assertEqual(written["runtimes"], daemon["runtimes"])
                self.assertEqual(written["log-driver"], self.daemon["log-driver"])
                self.assertEqual(written["data-root"], self.daemon["data-root"])
                self.assertEqual(written["features"], self.daemon["features"])
                self.assertEqual(
                    self.step.check(context(host)).disposition,
                    Disposition.CONVERGED,
                )

    def test_moved_data_root_refuses_before_any_mutation(self) -> None:
        """A moved owned key short of its need refuses before the host changes."""

        host = self._host({**self.daemon, "data-root": "/srv/docker"})
        checked = self.step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
        self.assertEqual(
            checked.detail,
            'data-root is "/srv/docker", GIDEON needs "/var/lib/docker"',
        )
        self.assertIn(os.fspath(_DAEMON), checked.fix)
        self.assertIn("restart Docker", checked.fix)

        before_calls = len(host.calls)
        before_runs = len(host.runs)
        with self.assertRaises(StepFailure) as raised:
            self.step.apply(context(host))
        self.assertEqual(raised.exception.detail, checked.detail)
        self.assertEqual(raised.exception.fix, checked.fix)
        self.assertEqual(
            [call for call in host.calls[before_calls:] if call[0] in {"write_text", "mkdir"}],
            [],
        )
        self.assertEqual(
            [argv for argv, _, _ in host.runs[before_runs:]],
            [("docker", "--version"), ("docker", "compose", "version")],
        )

    def test_registry_list_meets_by_membership_and_refuses_when_short(self) -> None:
        """The registry list is met by membership and short without GIDEON's authority."""

        authority = "192.168.122.1:5000"
        site = replace(self.site, registry=authority)
        with_authority = {**self.daemon, "insecure-registries": ["other.example:5000", authority]}
        met = self.step.check(context(self._host(with_authority), site=site))
        self.assertEqual(met.disposition, Disposition.CONVERGED)
        short = self.step.check(context(
            self._host({**self.daemon, "insecure-registries": ["other.example:5000"]}),
            site=site,
        ))
        self.assertEqual(short.disposition, Disposition.UNFIXABLE)
        self.assertIn("insecure-registries is", short.detail)
        self.assertIn('"other.example:5000"', short.detail)
        self.assertIn(f'GIDEON needs "{authority}"', short.detail)

    def test_feature_sibling_survives_a_write_and_false_cdi_refuses(self) -> None:
        """features.cdi is owned while its sibling is kept through a write."""

        features = {"cdi": True, "containerd-snapshotter": True}
        daemon = {**self.daemon, "features": features}
        met = self.step.check(context(self._host(daemon)))
        self.assertEqual(met.disposition, Disposition.CONVERGED)
        self.assertIn("features.containerd-snapshotter", met.detail)

        drifting = dict(daemon)
        del drifting["log-driver"]
        host = self._host(drifting)
        self.step.apply(context(host))
        written = json.loads(host.files[os.fspath(_DAEMON)])
        self.assertEqual(written["features"], features)
        self.assertEqual(len(self._daemon_writes(host)), 1)

        short = self.step.check(context(self._host({**self.daemon, "features": {"cdi": False}})))
        self.assertEqual(short.disposition, Disposition.UNFIXABLE)
        self.assertEqual(short.detail, "features.cdi is false, GIDEON needs true")

    def test_proxy_sibling_is_foreign_and_userinfo_is_redacted(self) -> None:
        """A proxy sibling is kept and a refusal never prints URL userinfo."""

        proxy = "http://proxy.example:3128"
        site = replace(self.site, egress_proxy=proxy)
        proxies = {"http-proxy": proxy, "https-proxy": proxy, "no-proxy": "localhost"}
        met = self.step.check(context(self._host({**self.daemon, "proxies": proxies}), site=site))
        self.assertEqual(met.disposition, Disposition.CONVERGED)
        self.assertIn("proxies.no-proxy", met.detail)

        moved = {**proxies, "http-proxy": "http://user:pass@other.example:3128"}
        short = self.step.check(context(self._host({**self.daemon, "proxies": moved}), site=site))
        self.assertEqual(short.disposition, Disposition.UNFIXABLE)
        self.assertIn("proxies.http-proxy is", short.detail)
        self.assertIn("…@other.example:3128", short.detail)
        self.assertIn(f'GIDEON needs "{proxy}"', short.detail)
        self.assertNotIn("user:pass", short.detail)

    def test_lapsed_proxy_is_reported_and_unwritten(self) -> None:
        """A conditional key the site no longer sets is kept and reported, never removed."""

        daemon = {**self.daemon, "proxies": {
            "http-proxy": "http://proxy.example:3128",
            "https-proxy": "http://proxy.example:3128",
        }}
        host = self._host(daemon)
        checked = self.step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertTrue(checked.detail.endswith(
            "keys GIDEON does not own: proxies.http-proxy, proxies.https-proxy"
        ))
        self.step.apply(context(host))
        self.assertEqual(self._daemon_writes(host), [])
        self.assertEqual(self._docker_restarts(host), 0)
        self.assertEqual(json.loads(host.files[os.fspath(_DAEMON)]), daemon)

    def test_address_pool_absent_is_written_once_and_restarts_docker(self) -> None:
        """A stated pool fills an absent daemon key in one announced Docker restart."""

        base = "198.18.0.0/16"
        site = replace(self.site, docker_address_pool=base)
        host = self._host(self.daemon)
        checked = self.step.check(context(host, site=site))
        self.assertEqual(checked.disposition, Disposition.DRIFT, checked)
        self.assertIn("default-address-pools", checked.detail)
        self.assertIn("maintenance window", checked.fix)
        self.assertIn("--acknowledge-disruption", checked.fix)

        host.calls.clear()
        self.step.apply(context(host, site=site))
        self.assertEqual(len(self._daemon_writes(host)), 1)
        self.assertEqual(
            [method for method, _ in host.calls if method == "write_text"],
            ["write_text"],
        )
        self.assertEqual(self._docker_restarts(host), 1)
        written = json.loads(host.files[os.fspath(_DAEMON)])
        self.assertEqual(written["default-address-pools"], dockerdaemon.address_pool_value(base))
        self.assertEqual(
            self.step.check(context(host, site=site)).disposition,
            Disposition.CONVERGED,
        )

    def test_equal_address_pool_is_converged_without_write_or_restart(self) -> None:
        """The exact one-entry pool meets the site without changing the daemon."""

        base = "198.18.0.0/16"
        site = replace(self.site, docker_address_pool=base)
        daemon = {**self.daemon, "default-address-pools": dockerdaemon.address_pool_value(base)}
        host = self._host(daemon)
        checked = self.step.check(context(host, site=site))
        self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)

        host.calls.clear()
        self.step.apply(context(host, site=site))
        self.assertEqual(self._daemon_writes(host), [])
        self.assertFalse(any(method == "write_text" for method, _ in host.calls))
        self.assertEqual(self._docker_restarts(host), 0)
        self.assertEqual(json.loads(host.files[os.fspath(_DAEMON)]), daemon)

    def test_different_address_pool_refuses_before_write_or_restart(self) -> None:
        """A different entry or extra entry remains the other operator's setting."""

        base = "198.18.0.0/16"
        site = replace(self.site, docker_address_pool=base)
        wanted = dockerdaemon.address_pool_value(base)
        other = dockerdaemon.address_pool_value("198.19.0.0/16")
        for found in (other, wanted + other):
            with self.subTest(found=found):
                daemon = {**self.daemon, "default-address-pools": found}
                host = self._host(daemon)
                checked = self.step.check(context(host, site=site))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE, checked)
                self.assertIn("default-address-pools", checked.detail)
                self.assertIn(dockerdaemon.render(found), checked.detail)
                self.assertIn(dockerdaemon.render(wanted), checked.detail)
                self.assertIn("docs/runbooks/install-upgrade.md §10", checked.fix)

                host.calls.clear()
                with self.assertRaises(StepFailure) as raised:
                    self.step.apply(context(host, site=site))
                self.assertEqual(raised.exception.detail, checked.detail)
                self.assertEqual(raised.exception.fix, checked.fix)
                self.assertFalse(any(method == "write_text" for method, _ in host.calls))
                self.assertEqual(self._docker_restarts(host), 0)
                self.assertEqual(json.loads(host.files[os.fspath(_DAEMON)]), daemon)

    def test_unset_address_pool_is_foreign_and_kept(self) -> None:
        """A daemon pool remains foreign when the site no longer selects it."""

        daemon = {
            **self.daemon,
            "default-address-pools": dockerdaemon.address_pool_value("198.18.0.0/16"),
        }
        host = self._host(daemon)
        checked = self.step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.CONVERGED, checked)
        self.assertIn(
            "daemon.json also holds keys GIDEON does not own: default-address-pools",
            checked.detail,
        )

        host.calls.clear()
        self.step.apply(context(host))
        self.assertEqual(self._daemon_writes(host), [])
        self.assertFalse(any(method == "write_text" for method, _ in host.calls))
        self.assertEqual(self._docker_restarts(host), 0)
        self.assertEqual(json.loads(host.files[os.fspath(_DAEMON)]), daemon)

    def test_non_list_address_pool_refuses_as_malformed(self) -> None:
        """A selected pool with the wrong container kind is refused as a list."""

        site = replace(self.site, docker_address_pool="198.18.0.0/16")
        host = self._host({**self.daemon, "default-address-pools": {"base": "198.19.0.0/16"}})
        checked = self.step.check(context(host, site=site))
        self.assertEqual(checked.disposition, Disposition.UNFIXABLE, checked)
        self.assertIn("default-address-pools is", checked.detail)
        self.assertIn("not a list", checked.detail)

        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            self.step.apply(context(host, site=site))
        self.assertEqual(raised.exception.detail, checked.detail)
        self.assertFalse(any(method == "write_text" for method, _ in host.calls))
        self.assertEqual(self._docker_restarts(host), 0)

    def test_invalid_json_array_and_malformed_feature_refuse_before_writes(self) -> None:
        """Broken daemon JSON and a malformed owned container refuse before any write."""

        cases = (
            ("{invalid", "not a JSON object", "one JSON object"),
            ("[]", "not a JSON object", "one JSON object"),
            (json.dumps({**self.daemon, "features": "on"}), 'features is "on", not an object', "named key"),
        )
        for daemon_text, detail, fix in cases:
            with self.subTest(daemon_text=daemon_text):
                files = docker_files(self.daemon)
                files[os.fspath(_DAEMON)] = daemon_text
                host = FakeHost(files=files, commands=self.commands)
                checked = self.step.check(context(host))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn(detail, checked.detail)
                self.assertIn(os.fspath(_DAEMON), checked.fix)
                self.assertIn(fix, checked.fix)

                before_calls = len(host.calls)
                with self.assertRaises(StepFailure) as raised:
                    self.step.apply(context(host))
                self.assertEqual(raised.exception.detail, checked.detail)
                self.assertEqual(raised.exception.fix, checked.fix)
                self.assertEqual(
                    [call for call in host.calls[before_calls:] if call[0] in {"write_text", "mkdir"}],
                    [],
                )

    def test_rewrite_keeps_a_restrictive_mode_and_refusals_hide_nested_userinfo(self) -> None:
        """A rewrite never widens the file's mode, and no refusal prints a nested credential."""

        daemon = {key: value for key, value in self.daemon.items() if key != "log-driver"}
        daemon["proxies"] = {"no-proxy": "localhost", "http-proxy": "http://user:pass@other.example:3128"}
        host = FakeHost(
            files=docker_files(daemon),
            commands=self.commands,
            stats={os.fspath(_DAEMON): os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))},
        )
        self.step.apply(context(host))
        self.assertEqual(
            [mode for path, mode in host.write_modes if path == os.fspath(_DAEMON)],
            [0o600],
        )

        proxy = "http://proxy.example:3128"
        site = replace(self.site, egress_proxy=proxy)
        cases = (
            {**self.daemon, "proxies": ["http://user:pass@other.example:3128"]},
            [{"proxies": {"http-proxy": "http://user:pass@other.example:3128"}}],
        )
        for value in cases:
            with self.subTest(value=value):
                files = docker_files(self.daemon)
                files[os.fspath(_DAEMON)] = json.dumps(value)
                checked = self.step.check(context(FakeHost(files=files, commands=self.commands), site=site))
                self.assertEqual(checked.disposition, Disposition.UNFIXABLE)
                self.assertIn("…@other.example:3128", checked.detail)
                self.assertNotIn("user:pass", checked.detail)

    def test_reordered_json_is_converged_and_unwritten(self) -> None:
        """Daemon content is judged, never key order or indentation."""

        reordered: dict[str, object] = {
            "log-driver": "journald",
            "features": {"cdi": True},
            "data-root": "/var/lib/docker",
        }
        host = self._host(reordered)
        original = host.files[os.fspath(_DAEMON)]
        self.assertNotEqual(original, json.dumps(reordered, indent=2, sort_keys=True) + "\n")
        self.assertEqual(self.step.check(context(host)).disposition, Disposition.CONVERGED)
        self.step.apply(context(host))
        self.assertEqual(self._daemon_writes(host), [])
        self.assertEqual(host.files[os.fspath(_DAEMON)], original)

    def test_empty_object_writes_fresh_box_bytes(self) -> None:
        """An empty daemon object takes every unconditional key in the fresh box's bytes."""

        host = self._host({})
        checked = self.step.check(context(host))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertEqual(
            checked.detail,
            f"{_DAEMON} lacks GIDEON's keys: data-root, log-driver, features.cdi",
        )
        self.step.apply(context(host))
        self.assertEqual(len(self._daemon_writes(host)), 1)
        self.assertEqual(self._docker_restarts(host), 1)
        self.assertEqual(
            host.files[os.fspath(_DAEMON)],
            json.dumps(self.daemon, indent=2, sort_keys=True) + "\n",
        )


class DockerDaemonLeafTests(unittest.TestCase):
    """The leaf's table of owned keys is held to the model."""

    @staticmethod
    def _header_index(lines: Sequence[str]) -> int:
        return next(
            index for index, line in enumerate(lines)
            if line.startswith("|") and line.split("|")[1].strip() == "GIDEON's `daemon.json` key"
        )

    def _table_names(self, text: str) -> set[str]:
        lines = text.splitlines()
        names: set[str] = set()
        for line in lines[self._header_index(lines) + 2:]:
            if not line.startswith("|"):
                break
            names.update(re.findall(r"`([^`]+)`", line.split("|")[1]))
        return names

    def test_leaf_table_names_exactly_the_owned_keys(self) -> None:
        """The leaf table and OWNED_KEYS move together, and the parse bites."""

        if absent_from_export("docs/archi/provision.md", ROOT):
            self.skipTest("the architecture leaf is absent from this exported tree")
        leaf = (ROOT / "docs/archi/provision.md").read_text()
        names = {key.name for key in dockerdaemon.OWNED_KEYS}
        self.assertEqual(self._table_names(leaf), names)

        lines = leaf.splitlines()
        first_row = self._header_index(lines) + 2
        without_one_row = "\n".join(lines[:first_row] + lines[first_row + 1:])
        self.assertNotEqual(self._table_names(without_one_row), names)

    def test_address_pool_row_states_default_need_and_site_condition(self) -> None:
        """The leaf gives the pool's default, one-entry need, and site condition."""

        if absent_from_export("docs/archi/provision.md", ROOT):
            self.skipTest("the architecture leaf is absent from this exported tree")
        leaf = (ROOT / "docs/archi/provision.md").read_text()
        rows = [
            line for line in leaf.splitlines()
            if line.startswith("| `default-address-pools` |")
        ]
        self.assertEqual(len(rows), 1)
        cells = [cell.strip() for cell in rows[0].split("|")]
        self.assertEqual(cells[2], "absent, or an empty list")
        self.assertEqual(
            cells[3],
            "exactly one entry — the site's `docker_address_pool` as `base`, "
            f"`size` {dockerdaemon.ADDRESS_POOL_SIZE}",
        )
        self.assertEqual(cells[4], "the site sets `docker_address_pool`")


class BoxWideSettingsLeafTests(unittest.TestCase):
    """The leaf's box-wide setting names and steps match the step registry."""

    @staticmethod
    def _header_index(lines: Sequence[str]) -> int:
        return next(
            index for index, line in enumerate(lines)
            if line.startswith("|") and line.split("|")[1].strip() == "Box-wide setting"
        )

    def _table_pairs(self, text: str) -> set[tuple[str, str]]:
        lines = text.splitlines()
        pairs: set[tuple[str, str]] = set()
        for line in lines[self._header_index(lines) + 2:]:
            if not line.startswith("|"):
                break
            cells = [cell.strip() for cell in line.split("|")]
            name = re.fullmatch(r"`([^`]+)`", cells[1])
            step = re.fullmatch(r"`([^`]+)`", cells[2])
            if name is not None and step is not None:
                pairs.add((name.group(1), step.group(1)))
        return pairs

    def test_leaf_table_pairs_match_step_settings(self) -> None:
        if absent_from_export("docs/archi/provision.md", ROOT):
            self.skipTest("the architecture leaf is absent from this exported tree")
        leaf = (ROOT / "docs/archi/provision.md").read_text()
        pairs = {(setting.name, step.name) for step in STEPS for setting in step.settings}
        self.assertEqual(self._table_pairs(leaf), pairs)

        lines = leaf.splitlines()
        first_row = self._header_index(lines) + 2
        without_one_row = "\n".join(lines[:first_row] + lines[first_row + 1:])
        self.assertNotEqual(self._table_pairs(without_one_row), pairs)


def directory_stat(mode: int, uid: int = 0, gid: int = 0) -> os.stat_result:
    return os.stat_result((stat.S_IFDIR | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


def file_stat(mode: int, uid: int = 998, gid: int = 998) -> os.stat_result:
    return os.stat_result((stat.S_IFREG | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


UFW_AFTER_RULES = (
    "# rules.input-after\n*filter\n:ufw-after-input - [0:0]\n"
    "-A ufw-after-input -p udp --dport 137 -j ufw-skip-to-policy-input\nCOMMIT\n"
)


class NetworkStepTests(unittest.TestCase):
    UFW_STATUS = ("ufw", "status", "numbered")
    UFW_VERBOSE = ("ufw", "status", "verbose")
    SSHD = ("sshd", "-T")
    SSHD_TEST = ("sshd", "-t")
    SSH_ACTIVE = ("systemctl", "is-active", "ssh")
    SSH_RELOAD = ("systemctl", "reload", "ssh")
    SSH_POLICY_PATH = str(SSHD_RANGE_POLICY)
    SSHD_GLOBAL = (
        "permitrootlogin prohibit-password\npasswordauthentication no\n"
        "kbdinteractiveauthentication no\nauthenticationmethods any\n"
        "pubkeyauthentication yes\npersourcepenalties crash:123 authfail:17 noauth:19\n"
        "persourcenetblocksize 32:128\npersourcepenaltyexemptlist none\n"
    )
    SSHD_LIMITS = "".join(
        f"{keyword} {value}\n"
        for keyword, values in SshRangeLimitsTests.EFFECTIVE.items() for value in values
    )
    LAN_ONLY_BLOCK = (
        "# GIDEON BEGIN provision:firewall\n"
        "*filter\n"
        ":gideon-docker-user - [0:0]\n"
        "-A gideon-docker-user -m conntrack --ctstate RELATED,ESTABLISHED -m comment --comment gideon-provision -j RETURN\n"
        "-A gideon-docker-user -i docker0 -m comment --comment gideon-provision -j RETURN\n"
        "-A gideon-docker-user -i br-+ -m comment --comment gideon-provision -j RETURN\n"
        "-A gideon-docker-user -s 192.0.2.0/24 -p tcp -m conntrack --ctorigdstport 443 --ctdir ORIGINAL -m comment --comment gideon-provision -j RETURN\n"
        "-A gideon-docker-user -s 192.168.122.0/24 -p tcp -m conntrack --ctorigdstport 5000 --ctdir ORIGINAL -m comment --comment gideon-provision -j RETURN\n"
        "-A gideon-docker-user -o docker0 -p tcp -m conntrack --ctorigdstport 443 --ctdir ORIGINAL -m comment --comment gideon-provision -j DROP\n"
        "-A gideon-docker-user -o br-+ -p tcp -m conntrack --ctorigdstport 443 --ctdir ORIGINAL -m comment --comment gideon-provision -j DROP\n"
        "-A gideon-docker-user -o docker0 -p tcp -m conntrack --ctorigdstport 5000 --ctdir ORIGINAL -m comment --comment gideon-provision -j DROP\n"
        "-A gideon-docker-user -o br-+ -p tcp -m conntrack --ctorigdstport 5000 --ctdir ORIGINAL -m comment --comment gideon-provision -j DROP\n"
        "-A gideon-docker-user -m comment --comment gideon-provision -j RETURN\n"
        "COMMIT\n"
        "# GIDEON END provision:firewall\n"
    )

    def test_without_block_preserves_other_firewall_text(self) -> None:
        blocks = (
            "# GIDEON BEGIN provision:firewall\n-A gideon-docker-user -j ACCEPT\n"
            "# GIDEON END provision:firewall\n",
            "# BEGIN gideon-provision docker-user\n-A gideon-docker-user -j ACCEPT\n"
            "# END gideon-provision docker-user\n",
        )
        for block in blocks:
            with self.subTest(block=block):
                self.assertEqual(without_block(f"before\n\n{block}after\n"), "before\n\nafter\n")
        self.assertEqual(without_block("before\n\nafter\n"), "before\n\nafter\n")

    def test_ufw_active_handles_active_inactive_and_unreadable(self) -> None:
        command = ("ufw", "status")
        for stdout, expected in (("Status: active\n", True), ("Status: inactive\n", False)):
            with self.subTest(stdout=stdout):
                self.assertIs(ufw_active(FakeHost(commands={command: completed(command, stdout)})), expected)
        self.assertIsNone(ufw_active(FakeHost()))

    def assert_firewall_refusal(
        self, host: FakeHost, *details: str, site: SiteConfig | None = None,
        read_commands: set[tuple[str, ...]] | None = None,
    ) -> CheckResult:
        step = FirewallStep()
        reading = step.check(context(host, site=site))
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        for detail in details:
            self.assertIn(detail, reading.detail)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host, site=site))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (reading.detail, reading.fix))
        assert_no_host_mutation(self, host, {self.UFW_STATUS, self.UFW_VERBOSE} | (read_commands or set()))
        return reading

    def test_inactive_ufw_refuses_before_rule_changes(self) -> None:
        host = self.firewall_converged_host()
        host.commands[self.UFW_STATUS] = completed(self.UFW_STATUS, "Status: inactive\n")
        host.commands[DOCKER_PS_ARGV] = completed(
            DOCKER_PS_ARGV, "other-box\tother-project\n"
        )

        with self.assertRaises(StepFailure) as raised:
            FirewallStep().apply(context(host))

        self.assertIn("enabling ufw reaches every container", raised.exception.detail)
        self.assertIn("project other-project (other-box)", raised.exception.detail)
        self.assertIn("--acknowledge-disruption", raised.exception.fix)
        assert_no_host_mutation(
            self,
            host,
            {self.UFW_STATUS, DOCKER_VERSION_ARGV, DOCKER_ACTIVE_ARGV, DOCKER_PS_ARGV},
        )

    def test_acknowledged_inactive_ufw_enables_without_container_listing(self) -> None:
        host = self.firewall_converged_host()
        host.commands[self.UFW_STATUS] = completed(
            self.UFW_STATUS,
            host.commands[self.UFW_STATUS].stdout.replace(
                "Status: active", "Status: inactive"
            ),
        )
        for command in (
            ("ufw", "default", "deny", "incoming"),
            ("ufw", "--force", "enable"),
        ):
            host.commands[command] = completed(command)

        FirewallStep().apply(
            replace(context(host), disruption_acknowledged=True)
        )

        runs = [argv for argv, _, _ in host.runs]
        self.assertNotIn(DOCKER_VERSION_ARGV, runs)
        self.assertNotIn(DOCKER_ACTIVE_ARGV, runs)
        self.assertNotIn(DOCKER_PS_ARGV, runs)
        self.assertIn(("ufw", "default", "deny", "incoming"), runs)
        self.assertIn(("ufw", "--force", "enable"), runs)

    def test_firewall_removes_only_stale_tagged_rules_and_preserves_order(self) -> None:
        status = (
            "Status: inactive\n"
            "     To                         Action      From\n"
            "     --                         ------      ----\n"
            "[ 3] 22/tcp                    ALLOW IN    192.0.2.0/24 # gideon-provision\n"
            "[ 8] 443/tcp                   ALLOW IN    198.51.100.0/24 # gideon-provision\n"
        )
        host = self.firewall_converged_host()
        host.commands[self.UFW_STATUS] = completed(self.UFW_STATUS, status)
        host.files["/etc/ufw/after.rules"] = UFW_AFTER_RULES
        host.files.pop(os.fspath(DOCKER_USER_UNIT))
        for command in (
            ("ufw", "--force", "delete", "8"),
            ("ufw", "allow", "proto", "tcp", "from", "192.0.2.0/24", "to", "any", "port", "443", "comment", "gideon-provision"),
            ("ufw", "default", "deny", "incoming"),
            ("ufw", "--force", "enable"),
            ("systemctl", "daemon-reload"),
        ):
            host.commands[command] = completed(command)
        step = FirewallStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("ufw is inactive, the installed default", reading.detail)
        step.apply(context(host))
        self.assertNotIn(("run", (self.UFW_VERBOSE, False)), host.calls)
        self.assertEqual(
            host.files["/etc/ufw/after.rules"],
            UFW_AFTER_RULES.rstrip("\n") + "\n\n" + self.LAN_ONLY_BLOCK,
        )
        self.assertEqual(host.files[os.fspath(DOCKER_USER_UNIT)], _DOCKER_USER_UNIT_TEXT)
        self.assertIn((os.fspath(DOCKER_USER_UNIT), 0o644), host.write_modes)
        ordered = [
            ("write_text", ("/etc/ufw/after.rules", host.files["/etc/ufw/after.rules"])),
            ("run", (("ufw", "reload"), True)),
            ("write_text", (os.fspath(DOCKER_USER_UNIT), _DOCKER_USER_UNIT_TEXT)),
            ("run", (("systemctl", "daemon-reload"), True)),
            ("run", (("systemctl", "enable", "gideon-docker-user"), True)),
            ("run", (("systemctl", "start", "gideon-docker-user"), True)),
            ("run", (("iptables", "-w", "-S", "DOCKER-USER"), True)),
        ]
        positions = [host.calls.index(call) for call in ordered]
        self.assertEqual(positions, sorted(positions))
        mutations: list[tuple[str, ...]] = []
        for method, arguments in host.calls:
            if (
                method == "run"
                and isinstance(arguments, tuple)
                and arguments
                and isinstance(arguments[0], tuple)
                and arguments[0]
                and arguments[0][0] == "ufw"
                and arguments[0][1:] != ("status", "numbered")
            ):
                mutations.append(arguments[0])
        self.assertEqual(mutations[0], ("ufw", "--force", "delete", "8"))
        self.assertLess(
            next(index for index, call in enumerate(mutations) if call[-1] == "gideon-provision"),
            next(index for index, call in enumerate(mutations) if call == ("ufw", "--force", "enable")),
        )
        self.assertLess(
            mutations.index(("ufw", "default", "deny", "incoming")),
            mutations.index(("ufw", "--force", "enable")),
        )

    def firewall_converged_host(self) -> FakeHost:
        status = (
            "Status: active\n"
            "[ 1] 22/tcp                    ALLOW IN    192.0.2.0/24 # gideon-provision\n"
            "[ 2] 443/tcp                   ALLOW IN    192.0.2.0/24 # gideon-provision\n"
        )
        chain = "-N gideon-docker-user\n" + "\n".join(_docker_user_rules(["192.0.2.0/24"], [])) + "\n"
        owned_chain = ("iptables", "-w", "-S", "gideon-docker-user")
        shared_chain = ("iptables", "-w", "-S", "DOCKER-USER")
        return FakeHost(
            commands={
                ("ufw", "status", "numbered"): completed(("ufw", "status", "numbered"), status),
                ("ufw", "status", "verbose"): completed(("ufw", "status", "verbose"), "Status: active\nDefault: deny (incoming), allow (outgoing)\n"),
                owned_chain: completed(owned_chain, chain),
                shared_chain: completed(shared_chain, "-N DOCKER-USER\n" + _JUMP + "\n"),
                ("systemctl", "is-enabled", "gideon-docker-user"): completed(("systemctl", "is-enabled", "gideon-docker-user"), "enabled\n"),
                ("systemctl", "enable", "gideon-docker-user"): completed(("systemctl", "enable", "gideon-docker-user")),
                ("systemctl", "start", "gideon-docker-user"): completed(("systemctl", "start", "gideon-docker-user")),
                ("ufw", "reload"): completed(("ufw", "reload")),
                DOCKER_VERSION_ARGV: completed(DOCKER_VERSION_ARGV),
                DOCKER_ACTIVE_ARGV: completed(DOCKER_ACTIVE_ARGV, "active\n"),
                DOCKER_PS_ARGV: completed(DOCKER_PS_ARGV),
            },
            files={
                "/etc/ufw/after.rules": UFW_AFTER_RULES + "\n" + _docker_user_block(["192.0.2.0/24"], []),
                os.fspath(DOCKER_USER_UNIT): _DOCKER_USER_UNIT_TEXT,
            },
        )

    def test_firewall_converges_with_the_docker_user_block_loaded(self) -> None:
        result = FirewallStep().check(context(self.firewall_converged_host()))
        self.assertEqual(result.disposition, Disposition.CONVERGED, result)

    class FirewallHost(FakeHost):
        """Read back the tagged rules and the chain loaded by a successful reload."""

        def __init__(self, base: FakeHost) -> None:
            super().__init__(commands=base.commands, files=base.files)
            self.rules: list[tuple[str, int]] = []
            self.files["/etc/ufw/after.rules"] = UFW_AFTER_RULES
            self.active = True
            self.insert_allows = False
            self.loaded_ssh_policy: str | None = None
            self.after_ssh_reload: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}

        def run(
            self,
            argv: Command,
            *,
            check: bool = False,
            input: str | None = None,
            cwd: PathLike | None = None,
            env: Mapping[str, str] | None = None,
            timeout: float | None = None,
            passthrough: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            command = tuple(argv)
            if command == ("ufw", "status", "numbered"):
                lines = ["Status: active" if self.active else "Status: inactive"]
                if self.active:
                    for number, (source, port) in enumerate(self.rules, start=1):
                        marker = " (v6)" if ":" in source else ""
                        lines.append(
                            f"[{number:2}] {port}/tcp{marker} ALLOW IN "
                            f"{source.removesuffix('/32') if not marker else source} # gideon-provision"
                        )
                self.commands[command] = completed(command, "\n".join(lines) + "\n")
            elif (
                command[:2] == ("ufw", "allow") or command[:3] == ("ufw", "--force", "delete")
                or command in {("ufw", "default", "deny", "incoming"), ("ufw", "--force", "enable")}
            ):
                self.commands.setdefault(command, completed(command))
            result = super().run(
                argv, check=check, input=input, cwd=cwd, env=env,
                timeout=timeout, passthrough=passthrough,
            )
            if result.returncode == 0:
                if command[:2] == ("ufw", "allow"):
                    rule = (command[5], int(command[9]))
                    if rule not in self.rules:
                        if self.insert_allows:
                            self.rules.insert(0, rule)
                        else:
                            self.rules.append(rule)
                elif command[:3] == ("ufw", "--force", "delete"):
                    self.rules.pop(int(command[3]) - 1)
                elif command == ("ufw", "--force", "enable"):
                    self.active = True
                elif command == ("ufw", "reload"):
                    chain = ("iptables", "-w", "-S", "gideon-docker-user")
                    lines = self.files["/etc/ufw/after.rules"].splitlines()
                    self.commands[chain] = completed(
                        chain, "\n".join(line for line in lines if line.startswith("-A gideon-docker-user ")) + "\n",
                    )
                elif command == ("systemctl", "reload", "ssh"):
                    self.loaded_ssh_policy = self.files.get(str(SSHD_RANGE_POLICY))
                    self.commands.update(self.after_ssh_reload)
            return result

    def ufw_mutations(self, host: FakeHost) -> list[str]:
        return [
            " ".join(argv)
            for argv, _, _ in host.runs
            if argv[:2] == ("ufw", "allow") or argv[:3] == ("ufw", "--force", "delete")
        ]

    @staticmethod
    def ssh_address_command(address: str) -> tuple[str, ...]:
        return ("sshd", "-T", "-C", f"addr={address},lport=22")

    @staticmethod
    def ufw_allow_command(source: str, port: int) -> tuple[str, ...]:
        return ("ufw", "allow", "proto", "tcp", "from", source, "to", "any", "port", str(port), "comment", "gideon-provision")

    def ssh_endpoint_commands(self, site: SiteConfig) -> list[tuple[str, ...]]:
        commands = []
        for cidr in site.ssh_only_cidrs:
            network = ipaddress.IPv4Network(cidr)
            commands.append(self.ssh_address_command(str(network.network_address)))
            if network.num_addresses > 1:
                commands.append(self.ssh_address_command(str(network.broadcast_address)))
        return commands

    def ssh_site(self) -> SiteConfig:
        site = load_site(EXAMPLE).config
        assert site is not None
        return replace(site, ssh_only_cidrs=["198.51.100.0/24"])

    def ssh_firewall_host(self, site: SiteConfig, *, current_policy: bool = False) -> FirewallHost:
        host = self.FirewallHost(self.firewall_converged_host())
        host.rules = [(cidr, port) for cidr in site.lan_cidrs for port in (22, 443)]
        host.files[str(AFTER_RULES)] = UFW_AFTER_RULES + "\n" + _docker_user_block(site.lan_cidrs, [])
        chain = ("iptables", "-w", "-S", "gideon-docker-user")
        host.commands[chain] = completed(chain, "\n".join(_docker_user_rules(site.lan_cidrs, [])) + "\n")
        host.files[SshRangeLimitsTests.CONFIG] = SshRangeLimitsTests.INCLUDE
        host.files[AccountStepTests.POLICY] = AccountStepTests.POLICY_TEXT
        host.commands.update({
            self.SSHD: completed(self.SSHD, self.SSHD_GLOBAL),
            self.SSHD_TEST: completed(self.SSHD_TEST),
            self.SSH_ACTIVE: completed(self.SSH_ACTIVE, "active\n"),
            self.SSH_RELOAD: completed(self.SSH_RELOAD),
        })
        for command in self.ssh_endpoint_commands(site):
            host.commands[command] = completed(command, self.SSHD_LIMITS)
        for cidr in site.lan_cidrs:
            network = ipaddress.ip_network(cidr)
            if isinstance(network, ipaddress.IPv4Network):
                command = self.ssh_address_command(str(next(iter(network.hosts()))))
                host.commands[command] = completed(command, self.SSHD_GLOBAL)
        if current_policy:
            policy = ssh_range_policy_text(site.ssh_only_cidrs)
            assert policy is not None
            host.files[self.SSH_POLICY_PATH] = policy
            host.loaded_ssh_policy = policy
        return host

    def run_firewall(self, host: FakeHost, site: SiteConfig) -> tuple[int, str]:
        document = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        document.update({
            "lan_cidrs": site.lan_cidrs, "https_only_cidrs": site.https_only_cidrs,
            "ssh_only_cidrs": site.ssh_only_cidrs,
        })
        host.files["/etc/gideon/site.yaml"] = yaml.safe_dump(document)
        host.files[str(LOCK)] = LOCK.read_text(encoding="utf-8")
        host.files[str(MODELS)] = MODELS.read_text(encoding="utf-8")
        args = type("Arguments", (), {"only": "firewall", "dry_run": False, "list": False})()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = run_provision(args, host=host, lock_path=LOCK, models_path=MODELS, steps=[FirewallStep()])
        return code, output.getvalue()

    def assert_firewall_message(self, text: str, *details: str) -> None:
        for detail in details:
            self.assertIn(detail, text)
        self.assertNotRegex(text, r"(?:192\.0\.2|198\.51\.100|203\.0\.113)\.\d+|2001:db8:")

    def assert_ssh_open_order(
        self, host: FirewallHost, site: SiteConfig, *, written: bool = True, completes: bool = True,
    ) -> None:
        policy = ssh_range_policy_text(site.ssh_only_cidrs)
        self.assertIsNotNone(policy)
        self.assertEqual(host.loaded_ssh_policy, policy)
        test = host.calls.index(("run", (self.SSHD_TEST, False)))
        active = host.calls.index(("run", (self.SSH_ACTIVE, False)))
        reload = host.calls.index(("run", (self.SSH_RELOAD, False)))
        if written:
            write = host.calls.index(("write_text", (self.SSH_POLICY_PATH, policy)))
            self.assertLess(write, test)
        else:
            self.assertNotIn(("write_text", (self.SSH_POLICY_PATH, policy)), host.calls)
        self.assertLess(test, active)
        self.assertLess(active, reload)
        expected_reads = [("run", (command, False)) for command in self.ssh_endpoint_commands(site)]
        reads = [host.calls.index(call, reload + 1) for call in expected_reads]
        opens = [host.calls.index(("run", (self.ufw_allow_command(cidr, 22), False))) for cidr in site.ssh_only_cidrs]
        self.assertLess(max(reads), min(opens))
        self.assertEqual([call for call in host.calls[reload + 1:min(opens)] if call in expected_reads], expected_reads)
        firewall_reload = ("run", (("ufw", "reload"), True))
        if completes:
            self.assertLess(max(opens), host.calls.index(firewall_reload))
        else:
            self.assertNotIn(firewall_reload, host.calls)

    def test_firewall_absent_and_empty_ssh_only_list_preserve_legacy_calls(self) -> None:
        for suffix in ("", "\nssh_only_cidrs: []\n"):
            with self.subTest(suffix=suffix):
                site = load_site_text(EXAMPLE.read_text(encoding="utf-8") + suffix).config
                assert site is not None
                host = self.FirewallHost(self.firewall_converged_host())
                ctx = context(host, site=site)
                step = FirewallStep()
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, "port 22 for lan_cidrs[0] is missing", "port 443 for lan_cidrs[0] is missing")
                host.calls.clear()
                step.apply(ctx)
                cidr, = site.lan_cidrs
                after_rules = UFW_AFTER_RULES + "\n" + self.LAN_ONLY_BLOCK
                self.assertEqual(host.calls, [
                    ("run", (self.UFW_STATUS, False)),
                    ("exists", self.SSH_POLICY_PATH),
                    ("run", (self.UFW_VERBOSE, False)),
                    ("run", (self.ufw_allow_command(cidr, 22), False)),
                    ("run", (self.ufw_allow_command(cidr, 443), False)),
                    ("read_text", str(AFTER_RULES)),
                    ("write_text", (str(AFTER_RULES), after_rules)),
                    ("run", (("ufw", "reload"), True)),
                    ("read_text", str(DOCKER_USER_UNIT)),
                    ("run", (("systemctl", "enable", "gideon-docker-user"), True)),
                    ("run", (("systemctl", "start", "gideon-docker-user"), True)),
                    ("run", (("iptables", "-w", "-S", "DOCKER-USER"), True)),
                ])
                self.assertEqual(host.rules, [(cidr, 22), (cidr, 443)])
                self.assertEqual(host.files[str(AFTER_RULES)], after_rules)
                host.calls.clear()
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
                self.assertIn(("exists", self.SSH_POLICY_PATH), host.calls)
                self.assertNotIn(("read_text", self.SSH_POLICY_PATH), host.calls)
                self.assertFalse(any(argv[0] == "sshd" or argv == self.SSH_RELOAD for argv, _, _ in host.runs))

    def test_firewall_ssh_only_and_shared_ranges_open_after_effective_limits(self) -> None:
        ranges = ["198.51.100.0/25", "203.0.113.7/32"]
        for https in ([], [ranges[1]]):
            with self.subTest(https=https):
                site = replace(self.ssh_site(), ssh_only_cidrs=ranges, https_only_cidrs=https)
                host = self.ssh_firewall_host(site)
                chain = ("iptables", "-w", "-S", "gideon-docker-user")
                if https:
                    # The shared range already has its HTTPS access.
                    host.rules.append((https[0], 443))
                    host.files[str(AFTER_RULES)] = UFW_AFTER_RULES + "\n" + _docker_user_block(site.lan_cidrs, https)
                    host.commands[chain] = completed(chain, "\n".join(_docker_user_rules(site.lan_cidrs, https)) + "\n")
                ctx = context(host, site=site)
                step = FirewallStep()
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, "port 22 for ssh_only_cidrs[0] is missing", "port 22 for ssh_only_cidrs[1] is missing")
                host.calls.clear()
                step.apply(ctx)
                self.assert_ssh_open_order(host, site)
                self.assertEqual(self.ufw_mutations(host), [" ".join(self.ufw_allow_command(cidr, 22)) for cidr in ranges])
                self.assertIn((self.SSH_POLICY_PATH, 0o644), host.write_modes)
                self.assertEqual(set(host.rules), {
                    *((cidr, port) for cidr in site.lan_cidrs for port in (22, 443)),
                    *((cidr, 22) for cidr in ranges),
                    *((cidr, 443) for cidr in https),
                })
                block = host.files[str(AFTER_RULES)]
                self.assertEqual(block, UFW_AFTER_RULES + "\n" + _docker_user_block(site.lan_cidrs, https))
                self.assertNotIn(ranges[0], block)
                self.assertNotIn(ranges[0], host.commands[chain].stdout)
                if https:
                    self.assertIn(f"-s {ranges[1]} -p tcp -m conntrack --ctorigdstport 443", block)
                    self.assertIn(f"-s {ranges[1]} -p tcp -m conntrack --ctorigdstport 443", host.commands[chain].stdout)
                else:
                    self.assertNotIn(ranges[1], block)
                    self.assertNotIn(ranges[1], host.commands[chain].stdout)
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.CONVERGED)
                self.assertIn("SSH range limits hold", reading.detail)
                host.calls.clear()
                # An unrelated missing LAN allow is repaired under the existing limits.
                host.rules.remove((site.lan_cidrs[0], 443))
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, "port 443 for lan_cidrs[0] is missing")
                step.apply(ctx)
                self.assertNotIn(("run", (self.SSHD_TEST, False)), host.calls)
                self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)
                self.assertFalse(any(method == "write_text" for method, _ in host.calls))
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_removes_ssh_allow_before_drop_in_in_one_apply(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site, current_policy=True)
        cidr, = site.ssh_only_cidrs
        host.rules.append((cidr, 22))
        cleared = replace(site, ssh_only_cidrs=[])
        ctx = context(host, site=cleared)
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "rule 3 on port 22 is stale")
        host.calls.clear()
        step.apply(ctx)
        positions = [host.calls.index(call) for call in (
            ("run", (("ufw", "--force", "delete", "3"), False)),
            ("unlink", self.SSH_POLICY_PATH),
            ("run", (self.SSHD_TEST, False)),
            ("run", (self.SSH_RELOAD, False)),
            ("run", (("ufw", "reload"), True)),
        )]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(host.rules, [(cidr, port) for cidr in site.lan_cidrs for port in (22, 443)])
        self.assertNotIn(self.SSH_POLICY_PATH, host.files)
        self.assertIsNone(host.loaded_ssh_policy)
        self.assertFalse(any(argv[:2] == self.SSHD for argv, _, _ in host.runs))
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_leftover_drop_in_is_drift_with_empty_key(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site, current_policy=True)
        ctx = context(host, site=replace(site, ssh_only_cidrs=[]))
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, self.SSH_POLICY_PATH, "ssh_only_cidrs empty")
        step.apply(ctx)
        self.assertNotIn(self.SSH_POLICY_PATH, host.files)
        self.assertIsNone(host.loaded_ssh_policy)
        self.assertEqual(self.ufw_mutations(host), [])
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_ssh_shortfalls_refuse_before_opening_or_writing(self) -> None:
        site = self.ssh_site()
        main = SshRangeLimitsTests.CONFIG
        include = SshRangeLimitsTests.INCLUDE
        early = str(SSHD_RANGE_POLICY.parent / "00-example.conf")
        later = str(SSHD_RANGE_POLICY.parent / "50-example.conf")
        penalties = "persourcepenalties crash:123 authfail:17 noauth:19\n"
        exemptions = "persourcepenaltyexemptlist none\n"
        cases: tuple[tuple[str, str, dict[str, str], str], ...] = (
            ("penalties off", self.SSHD_GLOBAL.replace(penalties, "persourcepenalties no\n"), {}, "persourcepenalties"),
            ("penalties absent", self.SSHD_GLOBAL.replace(penalties, ""), {}, "persourcepenalties"),
            ("zero authfail", self.SSHD_GLOBAL.replace(penalties, "persourcepenalties crash:123 authfail:0 noauth:19\n"), {}, "persourcepenalties"),
            ("zero noauth", self.SSHD_GLOBAL.replace(penalties, "persourcepenalties crash:123 authfail:17 noauth:0\n"), {}, "persourcepenalties"),
            ("pooled penalties", self.SSHD_GLOBAL.replace("persourcenetblocksize 32:128", "persourcenetblocksize 24:128"), {}, "persourcenetblocksize"),
            ("exempt address", self.SSHD_GLOBAL.replace(exemptions, "persourcepenaltyexemptlist 198.51.100.7\n"), {}, "persourcepenaltyexemptlist"),
            ("malformed exemption", self.SSHD_GLOBAL.replace(exemptions, "persourcepenaltyexemptlist 198.51.100.7,not-an-address\n"), {}, "persourcepenaltyexemptlist"),
            ("earlier subnet", self.SSHD_GLOBAL, {early: "Match Address 198.51.100.32/27\nPermitRootLogin yes\n"}, "Match block"),
            ("earlier root", self.SSHD_GLOBAL, {early: "Match User root\nPermitRootLogin yes\n"}, "Match block"),
            ("drop-in include", self.SSHD_GLOBAL, {later: "Include /etc/ssh/other.conf\n"}, "Include"),
            ("main include ahead", self.SSHD_GLOBAL, {main: "Include /etc/ssh/other.conf\n" + include}, "first Include or Match"),
            ("later allowed group", self.SSHD_GLOBAL, {later: "Match Address 198.51.100.32/27\nAllowGroups example-group\n"}, "AllowGroups"),
        )
        for label, global_text, files, expected in cases:
            with self.subTest(case=label):
                host = self.ssh_firewall_host(site)
                host.files.update(files)
                host.commands[self.SSHD] = completed(self.SSHD, global_text)
                original_files, original_rules = dict(host.files), list(host.rules)
                reading = self.assert_firewall_refusal(host, "SSH range limits", expected, *files, site=site, read_commands={self.SSHD})
                self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
                self.assert_firewall_message(reading.detail + reading.fix, expected)
                self.assertEqual(host.files, original_files)
                self.assertEqual(host.rules, original_rules)
        # With ufw inactive the same shortfall precedes enabling it.
        host = self.ssh_firewall_host(site)
        host.active = False
        host.commands[self.SSHD] = completed(self.SSHD, "persourcepenalties no\n")
        original_files, original_rules = dict(host.files), list(host.rules)
        reading = self.assert_firewall_refusal(host, "persourcepenalties", site=site, read_commands={self.SSHD})
        self.assert_firewall_message(reading.detail + reading.fix, "SSH range limits")
        self.assertEqual(host.files, original_files)
        self.assertEqual(host.rules, original_rules)
        self.assertFalse(host.active)

    def test_firewall_current_drop_in_refuses_limit_short_by_effect(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site, current_policy=True)
        first, last = self.ssh_endpoint_commands(site)
        host.commands[last] = completed(last, self.SSHD_LIMITS.replace("permitrootlogin no", "permitrootlogin yes"))
        original_files, original_rules = dict(host.files), list(host.rules)
        reading = self.assert_firewall_refusal(
            host, "SSH range limits", "permitrootlogin yes", "permitrootlogin no", "ssh_only_cidrs[0]",
            site=site, read_commands={self.SSHD, first, last},
        )
        self.assertEqual(reading.fix, BOX_WIDE_SHORTFALL_FIX)
        self.assert_firewall_message(reading.detail + reading.fix, "ssh_only_cidrs[0]")
        self.assertLess(host.calls.index(("run", (first, False))), host.calls.index(("run", (last, False))))
        self.assertEqual(host.files, original_files)
        self.assertEqual(host.rules, original_rules)

    def test_firewall_unreadable_sshd_configuration_row_omits_diagnostic(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site)
        diagnostic = "malformed PerSourcePenaltyExemptList 198.51.100.7,not-an-address"
        host.commands[self.SSHD] = subprocess.CompletedProcess(self.SSHD, 255, "", diagnostic)
        reading = self.assert_firewall_refusal(host, "SSH range limits", "sshd -T", "exit status 255", site=site, read_commands={self.SSHD})
        self.assertEqual(reading.fix, SSHD_READ_FIX)
        self.assert_firewall_message(reading.detail + reading.fix, "exit status 255")
        self.assertNotIn(diagnostic, reading.detail + reading.fix)
        host.calls.clear()
        code, output = self.run_firewall(host, site)
        self.assertEqual(code, 1)
        self.assert_firewall_message(output, "firewall: failed", "SSH range limits", "exit status 255", SSHD_READ_FIX)
        self.assertNotIn(diagnostic, output)
        assert_no_host_mutation(self, host, {self.UFW_STATUS, self.SSHD})

    def test_firewall_sshd_test_failure_restores_previous_drop_in(self) -> None:
        site = self.ssh_site()
        wanted = ssh_range_policy_text(site.ssh_only_cidrs)
        for previous in (None, ssh_range_policy_text(["203.0.113.0/25"])):
            with self.subTest(previous=previous):
                host = self.ssh_firewall_host(site)
                if previous is not None:
                    host.files[self.SSH_POLICY_PATH] = previous
                    host.loaded_ssh_policy = previous
                host.commands[self.SSHD_TEST] = subprocess.CompletedProcess(self.SSHD_TEST, 255, "", "bad Match Address 198.51.100.0/24")
                ctx = context(host, site=site)
                step = FirewallStep()
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, "ssh_only_cidrs[0]")
                host.calls.clear()
                with self.assertRaises(StepFailure) as raised:
                    step.apply(ctx)
                self.assert_firewall_message(raised.exception.detail + raised.exception.fix, self.SSH_POLICY_PATH, "sshd -t", "exit status 255")
                self.assertEqual(raised.exception.fix, SSHD_READ_FIX)
                self.assertNotIn("bad Match Address", raised.exception.detail)
                self.assertEqual(host.files.get(self.SSH_POLICY_PATH), previous)
                rollback = ("unlink", self.SSH_POLICY_PATH) if previous is None else ("write_text", (self.SSH_POLICY_PATH, previous))
                write = host.calls.index(("write_text", (self.SSH_POLICY_PATH, wanted)))
                test = host.calls.index(("run", (self.SSHD_TEST, False)))
                self.assertLess(write, test)
                self.assertLess(test, host.calls.index(rollback))
                self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)
                self.assertEqual(self.ufw_mutations(host), [])

    def test_firewall_moved_lan_reading_restores_and_reloads_previous_drop_in(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site)
        previous = ssh_range_policy_text(["203.0.113.0/25"])
        assert previous is not None
        host.files[self.SSH_POLICY_PATH] = previous
        host.loaded_ssh_policy = previous
        lan = ipaddress.IPv4Network(site.lan_cidrs[0])
        lan_read = self.ssh_address_command(str(next(iter(lan.hosts()))))
        host.after_ssh_reload[lan_read] = completed(lan_read, self.SSHD_GLOBAL.replace("permitrootlogin prohibit-password", "permitrootlogin no"))
        ctx = context(host, site=site)
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "ssh_only_cidrs[0]")
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(ctx)
        self.assert_firewall_message(raised.exception.detail + raised.exception.fix, "lan_cidrs[0]", "changed effective settings", self.SSH_POLICY_PATH)
        self.assertEqual(raised.exception.fix, BOX_WIDE_SHORTFALL_FIX)
        self.assertEqual(host.files[self.SSH_POLICY_PATH], previous)
        self.assertEqual(host.loaded_ssh_policy, previous)
        calls = host.calls
        first_lan = calls.index(("run", (lan_read, False)))
        write = calls.index(("write_text", (self.SSH_POLICY_PATH, ssh_range_policy_text(site.ssh_only_cidrs))))
        test = calls.index(("run", (self.SSHD_TEST, False)))
        reload = calls.index(("run", (self.SSH_RELOAD, False)))
        effect = calls.index(("run", (self.ssh_endpoint_commands(site)[-1], False)), reload + 1)
        after_lan = calls.index(("run", (lan_read, False)), effect + 1)
        rollback = calls.index(("write_text", (self.SSH_POLICY_PATH, previous)))
        second_reload = calls.index(("run", (self.SSH_RELOAD, False)), rollback + 1)
        order = [first_lan, write, test, reload, effect, after_lan, rollback, second_reload]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.ufw_mutations(host), [])

    def test_firewall_range_moved_back_to_lan_beside_a_remaining_range_converges(self) -> None:
        returning = "198.51.100.0/24"
        generated = ssh_range_policy_text([returning, "203.0.113.0/24"])
        assert generated is not None
        quoted = generated.replace(f"Match Address {returning},203.0.113.0/24", f'"Match" Address "{returning},203.0.113.0/24"')
        for label, previous in (("as written", generated), ("quoted by hand", quoted)):
            with self.subTest(label):
                site = replace(self.ssh_site(), ssh_only_cidrs=["203.0.113.0/24"])
                host = self.ssh_firewall_host(site)
                host.files[self.SSH_POLICY_PATH] = previous
                host.loaded_ssh_policy = previous
                host.rules.extend([(returning, 22), ("203.0.113.0/24", 22)])
                site = replace(site, lan_cidrs=[*site.lan_cidrs, returning])
                # While the old drop-in names it, the returning range reads the limits; after the reload, the global settings.
                returning_read = self.ssh_address_command("198.51.100.1")
                host.commands[returning_read] = completed(returning_read, self.SSHD_LIMITS)
                host.after_ssh_reload[returning_read] = completed(returning_read, self.SSHD_GLOBAL)

                FirewallStep().apply(context(host, site=site))

                self.assertEqual(host.files[self.SSH_POLICY_PATH], ssh_range_policy_text(site.ssh_only_cidrs))
                self.assertEqual(host.loaded_ssh_policy, host.files[self.SSH_POLICY_PATH])
                self.assertIn((returning, 443), host.rules)
                self.assertEqual(sorted(port for cidr, port in host.rules if cidr == "203.0.113.0/24"), [22])
                self.assertNotIn(("run", (returning_read, False)), host.calls)

    def test_firewall_hand_edited_previous_drop_in_converges(self) -> None:
        site = self.ssh_site()
        wanted = ssh_range_policy_text(site.ssh_only_cidrs)
        for previous in ("", "# edited by hand\n", "Match Address not-a-range\n    PermitRootLogin no\n"):
            with self.subTest(previous=previous):
                host = self.ssh_firewall_host(site)
                host.files[self.SSH_POLICY_PATH] = previous
                host.loaded_ssh_policy = previous
                FirewallStep().apply(context(host, site=site))
                self.assertEqual(host.files[self.SSH_POLICY_PATH], wanted)
                self.assertIn((site.ssh_only_cidrs[0], 22), host.rules)

    def test_firewall_unreadable_ssh_state_refuses_before_opening_and_inactive_skips_reload(self) -> None:
        site = self.ssh_site()
        for label, state, opens in (
            ("query failed", subprocess.CompletedProcess(self.SSH_ACTIVE, 1, "", "Failed to connect to bus"), False),
            ("unit failed", subprocess.CompletedProcess(self.SSH_ACTIVE, 3, "failed\n", ""), False),
            ("inactive", subprocess.CompletedProcess(self.SSH_ACTIVE, 3, "inactive\n", ""), True),
        ):
            with self.subTest(label):
                host = self.ssh_firewall_host(site)
                host.commands[self.SSH_ACTIVE] = state
                if opens:
                    FirewallStep().apply(context(host, site=site))
                else:
                    with self.assertRaises(StepFailure) as raised:
                        FirewallStep().apply(context(host, site=site))
                    self.assert_firewall_message(raised.exception.detail, "systemctl is-active ssh")
                    self.assertNotIn("bus", raised.exception.detail)
                    self.assertNotIn(self.SSH_POLICY_PATH, host.files)
                self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)
                self.assertEqual((site.ssh_only_cidrs[0], 22) in host.rules, opens)

    def test_firewall_lan_move_closes_before_policy_write_and_opens_on_reload_retry(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site)
        cidr, = site.ssh_only_cidrs
        former_lan = site.lan_cidrs + [cidr]
        host.rules.extend([(cidr, 22), (cidr, 443)])
        host.files[str(AFTER_RULES)] = UFW_AFTER_RULES + "\n" + _docker_user_block(former_lan, [])
        chain = ("iptables", "-w", "-S", "gideon-docker-user")
        host.commands[chain] = completed(chain, "\n".join(_docker_user_rules(former_lan, [])) + "\n")
        host.commands[self.SSH_RELOAD] = subprocess.CompletedProcess(self.SSH_RELOAD, 1, "", "fictitious reload error")
        ctx = context(host, site=site)
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "rule 3 on port 22", "ssh_only_cidrs[0]", self.SSH_POLICY_PATH)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(ctx)
        self.assert_firewall_message(raised.exception.detail + raised.exception.fix, "systemctl reload ssh", "exit status 1", self.SSH_POLICY_PATH)
        self.assertNotIn("fictitious reload error", raised.exception.detail)
        wanted = ssh_range_policy_text(site.ssh_only_cidrs)
        positions = [host.calls.index(call) for call in (
            ("run", (("ufw", "--force", "delete", "4"), False)),
            ("run", (("ufw", "--force", "delete", "3"), False)),
            ("write_text", (self.SSH_POLICY_PATH, wanted)),
            ("run", (self.SSHD_TEST, False)),
            ("run", (self.SSH_RELOAD, False)),
        )]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn((cidr, 22), host.rules)
        self.assertNotIn((cidr, 443), host.rules)
        self.assertNotIn(cidr, host.files[str(AFTER_RULES)])
        self.assertIsNone(host.loaded_ssh_policy)
        self.assertNotIn(self.SSH_POLICY_PATH, host.files)
        self.assertNotIn(("run", (self.ufw_allow_command(cidr, 22), False)), host.calls)

        host.commands[self.SSH_RELOAD] = completed(self.SSH_RELOAD)
        host.calls.clear()
        step.apply(ctx)
        self.assert_ssh_open_order(host, site)
        self.assertIn((cidr, 22), host.rules)
        self.assertNotIn((cidr, 443), host.rules)
        self.assertNotIn(cidr, host.commands[chain].stdout)
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_missing_allow_reloads_current_policy_after_interrupted_run(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site, current_policy=True)
        # The policy was written but the daemon never loaded it.
        host.loaded_ssh_policy = None
        ctx = context(host, site=site)
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "port 22 for ssh_only_cidrs[0] is missing")
        host.calls.clear()
        step.apply(ctx)
        self.assert_ssh_open_order(host, site, written=False)
        self.assertIn((site.ssh_only_cidrs[0], 22), host.rules)
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_runner_closes_only_overlapping_allow_on_shortfall(self) -> None:
        site = replace(self.ssh_site(), https_only_cidrs=["203.0.113.0/24"])
        cidr, = site.ssh_only_cidrs
        earlier = str(SSHD_RANGE_POLICY.parent / "00-example.conf")
        for shortfall, current_policy, expected in (
            ("penalties", False, "persourcepenalties"),
            ("precedence", False, earlier),
            ("effective", True, "permitrootlogin yes"),
        ):
            with self.subTest(shortfall=shortfall):
                host = self.ssh_firewall_host(site, current_policy=current_policy)
                # The missing HTTPS allow and stale 443 allow are unrelated to closing 22.
                host.rules.extend([(cidr, 22), (cidr, 443)])
                if shortfall == "penalties":
                    host.commands[self.SSHD] = completed(self.SSHD, "persourcepenalties no\n")
                elif shortfall == "precedence":
                    host.files[earlier] = "Match User root\nPermitRootLogin yes\n"
                else:
                    first = self.ssh_endpoint_commands(site)[0]
                    host.commands[first] = completed(first, self.SSHD_LIMITS.replace("permitrootlogin no", "permitrootlogin yes"))
                step = FirewallStep()
                ctx = context(host, site=site)
                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, "rule 3 on port 22", "ssh_only_cidrs[0]", expected)
                host.calls.clear()
                host.runs.clear()
                original_rules = list(host.rules)
                code, output = self.run_firewall(host, site)
                self.assertEqual(code, 1)
                self.assert_firewall_message(output, "firewall: failed", "SSH range limits", expected, BOX_WIDE_SHORTFALL_FIX)
                self.assertEqual(self.ufw_mutations(host), ["ufw --force delete 3"])
                self.assertEqual(host.rules, [rule for rule in original_rules if rule != (cidr, 22)])
                self.assertNotIn((site.https_only_cidrs[0], 443), host.rules)
                self.assertIn((cidr, 443), host.rules)
                self.assertFalse(any(method in {"write_text", "unlink"} for method, _ in host.calls))
                self.assertNotIn(("run", (self.SSH_RELOAD, False)), host.calls)

                reading = step.check(ctx)
                self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
                self.assert_firewall_message(reading.detail + reading.fix, expected)
                host.calls.clear()
                host.runs.clear()
                code, output = self.run_firewall(host, site)
                self.assertEqual(code, 1)
                self.assert_firewall_message(output, "firewall: failed", expected, BOX_WIDE_SHORTFALL_FIX)
                self.assertEqual(self.ufw_mutations(host), [])
                self.assertNotIn((cidr, 22), host.rules)
                self.assertFalse(any(method in {"write_text", "unlink"} for method, _ in host.calls))

    def test_firewall_runner_preserves_split_lan_ssh_before_deleting_renumbered_allow(self) -> None:
        site = replace(
            self.ssh_site(), lan_cidrs=["192.0.2.0/25"], ssh_only_cidrs=["192.0.2.128/25"],
            https_only_cidrs=["203.0.113.0/24"],
        )
        host = self.ssh_firewall_host(site)
        old = "192.0.2.0/24"
        lan, = site.lan_cidrs
        host.rules = [(old, 22), (old, 443)]
        host.insert_allows = True
        host.commands[self.SSHD] = completed(self.SSHD, "persourcepenalties no\n")
        ctx = context(host, site=site)
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "rule 1 on port 22", "ssh_only_cidrs[0]", "persourcepenalties")
        host.calls.clear()
        host.runs.clear()
        code, output = self.run_firewall(host, site)
        self.assertEqual(code, 1)
        self.assert_firewall_message(output, "firewall: failed", "persourcepenalties", BOX_WIDE_SHORTFALL_FIX)
        allow = host.calls.index(("run", (self.ufw_allow_command(lan, 22), False)))
        reread = host.calls.index(("run", (self.UFW_STATUS, False)), allow + 1)
        delete = host.calls.index(("run", (("ufw", "--force", "delete", "2"), False)))
        self.assertLess(allow, reread)
        self.assertLess(reread, delete)
        self.assertEqual(self.ufw_mutations(host), [" ".join(self.ufw_allow_command(lan, 22)), "ufw --force delete 2"])
        self.assertEqual(host.rules, [(lan, 22), (old, 443)])
        self.assertFalse(any(method in {"write_text", "unlink"} for method, _ in host.calls))
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        self.assert_firewall_message(reading.detail + reading.fix, "persourcepenalties")
        host.runs.clear()
        host.calls.clear()
        code, output = self.run_firewall(host, site)
        self.assertEqual(code, 1)
        self.assert_firewall_message(output, "firewall: failed", "persourcepenalties")
        self.assertEqual(host.rules, [(lan, 22), (old, 443)])
        self.assertEqual(self.ufw_mutations(host), [])
        self.assertFalse(any(method in {"write_text", "unlink"} for method, _ in host.calls))

    def test_firewall_inactive_ufw_deletes_saved_allow_before_removing_policy(self) -> None:
        site = self.ssh_site()
        host = self.ssh_firewall_host(site, current_policy=True)
        cidr, = site.ssh_only_cidrs
        host.rules.append((cidr, 22))
        host.active = False
        ctx = context(host, site=replace(site, ssh_only_cidrs=[]))
        step = FirewallStep()
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "ufw is inactive")
        host.calls.clear()
        step.apply(ctx)
        enable = host.calls.index(("run", (("ufw", "--force", "enable"), True)))
        for lan in site.lan_cidrs:
            for port in (22, 443):
                self.assertLess(host.calls.index(("run", (self.ufw_allow_command(lan, port), False))), enable)
        numbered = host.calls.index(("run", (self.UFW_STATUS, False)), enable + 1)
        delete = host.calls.index(("run", (("ufw", "--force", "delete", "3"), False)))
        remove = host.calls.index(("unlink", self.SSH_POLICY_PATH))
        test = host.calls.index(("run", (self.SSHD_TEST, False)))
        reload = host.calls.index(("run", (self.SSH_RELOAD, False)))
        order = [enable, numbered, delete, remove, test, reload]
        self.assertEqual(order, sorted(order))
        self.assertTrue(host.active)
        self.assertEqual(host.rules, [(cidr, port) for cidr in site.lan_cidrs for port in (22, 443)])
        self.assertNotIn(self.SSH_POLICY_PATH, host.files)
        self.assertIsNone(host.loaded_ssh_policy)
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_runner_reports_failed_allow_by_key_port_and_exit_status(self) -> None:
        base = replace(self.ssh_site(), ssh_only_cidrs=[])
        cidr = "198.51.100.0/24"
        for key, site, port in (
            ("lan_cidrs[1]", replace(base, lan_cidrs=base.lan_cidrs + [cidr]), 22),
            ("https_only_cidrs[0]", replace(base, https_only_cidrs=[cidr]), 443),
            ("ssh_only_cidrs[0]", replace(base, ssh_only_cidrs=[cidr]), 22),
        ):
            with self.subTest(key=key):
                host = self.ssh_firewall_host(site)
                host.rules = [(cidr, port) for cidr in base.lan_cidrs for port in (22, 443)]
                command = self.ufw_allow_command(cidr, port)
                diagnostic = f"fictitious ufw error for {cidr}"
                host.commands[command] = subprocess.CompletedProcess(command, 1, "", diagnostic)
                reading = FirewallStep().check(context(host, site=site))
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assert_firewall_message(reading.detail + reading.fix, key, f"port {port}")
                code, output = self.run_firewall(host, site)
                self.assertEqual(code, 1)
                self.assert_firewall_message(output, "firewall: failed", key, f"port {port}", "exit status 1")
                self.assertNotIn(diagnostic, output)
                self.assertIn(("run", (command, False)), host.calls)
                self.assertNotIn((cidr, port), host.rules)
                if site.ssh_only_cidrs:
                    self.assert_ssh_open_order(host, site, completes=False)

    def test_firewall_runner_reports_failed_delete_by_number_port_and_exit_status(self) -> None:
        site = replace(self.ssh_site(), ssh_only_cidrs=[])
        host = self.ssh_firewall_host(site)
        stale = ("203.0.113.0/24", 443)
        host.rules.append(stale)
        command = ("ufw", "--force", "delete", "3")
        diagnostic = f"fictitious ufw error for {stale[0]}"
        host.commands[command] = subprocess.CompletedProcess(command, 1, "", diagnostic)
        reading = FirewallStep().check(context(host, site=site))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assert_firewall_message(reading.detail + reading.fix, "rule 3 on port 443 is stale")
        code, output = self.run_firewall(host, site)
        self.assertEqual(code, 1)
        self.assert_firewall_message(output, "firewall: failed", "rule 3", "port 443", "exit status 1")
        self.assertNotIn(diagnostic, output)
        self.assertIn(("run", (command, False)), host.calls)
        self.assertIn(stale, host.rules)

    def test_firewall_absent_and_empty_https_only_list_preserve_rules_and_block(self) -> None:
        example = EXAMPLE.read_text(encoding="utf-8")
        for suffix in ("", "\nhttps_only_cidrs: []\n"):
            with self.subTest(suffix=suffix):
                site = load_site_text(example + suffix).config
                assert site is not None
                host = self.FirewallHost(self.firewall_converged_host())
                ctx = context(host, site=site)
                step = FirewallStep()
                self.assertEqual(step.check(ctx).disposition, Disposition.DRIFT)
                step.apply(ctx)
                self.assertEqual(self.ufw_mutations(host), [
                    "ufw allow proto tcp from 192.0.2.0/24 to any port 22 comment gideon-provision",
                    "ufw allow proto tcp from 192.0.2.0/24 to any port 443 comment gideon-provision",
                ])
                self.assertEqual(
                    host.files["/etc/ufw/after.rules"],
                    UFW_AFTER_RULES + "\n" + self.LAN_ONLY_BLOCK,
                )
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_both_lists_open_https_and_only_lan_opens_ssh(self) -> None:
        site = load_site_text(
            EXAMPLE.read_text(encoding="utf-8") + "\nhttps_only_cidrs: [198.51.100.0/24]\n"
        ).config
        assert site is not None
        host = self.FirewallHost(self.firewall_converged_host())
        ctx = context(host, site=site)
        step = FirewallStep()
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), [
            "ufw allow proto tcp from 192.0.2.0/24 to any port 22 comment gideon-provision",
            "ufw allow proto tcp from 192.0.2.0/24 to any port 443 comment gideon-provision",
            "ufw allow proto tcp from 198.51.100.0/24 to any port 443 comment gideon-provision",
        ])
        registry_rule = "-A gideon-docker-user -s 192.168.122.0/24"
        expected_block = self.LAN_ONLY_BLOCK.replace(
            registry_rule,
            "-A gideon-docker-user -s 198.51.100.0/24 -p tcp -m conntrack --ctorigdstport 443 --ctdir ORIGINAL -m comment --comment gideon-provision -j RETURN\n"
            + registry_rule,
        )
        self.assertEqual(host.files["/etc/ufw/after.rules"], UFW_AFTER_RULES + "\n" + expected_block)
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_moves_range_between_lists_in_one_apply_each_way(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        site = context(host).site
        assert site is not None
        lan = replace(site, lan_cidrs=["198.51.100.0/24", "192.0.2.0/24"])
        https = replace(site, https_only_cidrs=["198.51.100.0/24"])
        step = FirewallStep()
        step.apply(context(host, site=lan))
        self.assertEqual(step.check(context(host, site=lan)).disposition, Disposition.CONVERGED)
        for target, expected in (
            (https, ["ufw --force delete 3"]),
            (lan, ["ufw allow proto tcp from 198.51.100.0/24 to any port 22 comment gideon-provision"]),
        ):
            with self.subTest(target=target.https_only_cidrs):
                ctx = context(host, site=target)
                self.assertEqual(step.check(ctx).disposition, Disposition.DRIFT)
                host.runs.clear()
                host.write_modes.clear()
                step.apply(ctx)
                self.assertEqual(self.ufw_mutations(host), expected)
                self.assertEqual(host.write_modes, [("/etc/ufw/after.rules", 0o640)])
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
                host.runs.clear()
                host.write_modes.clear()
                step.apply(ctx)
                self.assertEqual(self.ufw_mutations(host), [])
                self.assertEqual(host.write_modes, [])

    def test_firewall_rule_drift_names_keys_and_rule_numbers_never_a_range(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        site = context(host).site
        assert site is not None
        host.rules = [("192.0.2.0/24", 22), ("203.0.113.0/24", 443), ("203.0.113.0/24", 22)]
        result = FirewallStep().check(context(host, site=replace(
            site, https_only_cidrs=["198.51.100.0/24"],
        )))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertEqual(
            result.detail,
            "tagged UFW rules differ from the site file: port 443 for lan_cidrs[0] is missing; "
            "port 443 for https_only_cidrs[0] is missing; rule 2 on port 443 is stale; "
            "rule 3 on port 22 is stale",
        )

    def test_firewall_single_hosts_converge_with_ufw_bare_addresses(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        site = context(host).site
        assert site is not None
        ctx = context(host, site=replace(
            site, lan_cidrs=["192.0.2.7/32"], https_only_cidrs=["203.0.113.7/32"],
        ))
        step = FirewallStep()
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), [
            "ufw allow proto tcp from 192.0.2.7/32 to any port 22 comment gideon-provision",
            "ufw allow proto tcp from 192.0.2.7/32 to any port 443 comment gideon-provision",
            "ufw allow proto tcp from 203.0.113.7/32 to any port 443 comment gideon-provision",
        ])
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
        host.runs.clear()
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), [])
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_deletes_a_stale_tagged_anywhere_rule_by_number(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        host.rules = [("192.0.2.0/24", 22), ("Anywhere", 443), ("192.0.2.0/24", 443)]
        ctx = context(host)
        step = FirewallStep()
        self.assertEqual(step.check(ctx).disposition, Disposition.DRIFT)
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), ["ufw --force delete 2"])
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_existing_lan_text_and_mixed_address_families(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        site = context(host).site
        assert site is not None
        ctx = context(host, site=replace(
            site, lan_cidrs=["2001:db8::/32", "192.0.2.0/255.255.255.0"],
        ))
        step = FirewallStep()
        self.assertEqual(step.check(ctx).disposition, Disposition.DRIFT)
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), [
            "ufw allow proto tcp from 192.0.2.0/255.255.255.0 to any port 22 comment gideon-provision",
            "ufw allow proto tcp from 192.0.2.0/255.255.255.0 to any port 443 comment gideon-provision",
            "ufw allow proto tcp from 2001:db8::/32 to any port 22 comment gideon-provision",
            "ufw allow proto tcp from 2001:db8::/32 to any port 443 comment gideon-provision",
        ])
        reading = step.check(ctx)
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        self.assertEqual(reading.detail, "ufw status could not be parsed")
        self.assertIn("site.https_only_cidrs", reading.fix)
        with self.assertRaises(StepFailure) as raised:
            step.apply(ctx)
        self.assertEqual(raised.exception.detail, reading.detail)

    def test_firewall_compares_noncanonical_lan_text_to_canonical_ufw_source(self) -> None:
        host = self.FirewallHost(self.firewall_converged_host())
        site = context(host).site
        assert site is not None
        ctx = context(host, site=replace(site, lan_cidrs=["192.0.2.0/255.255.255.0"]))
        host.rules = [("192.0.2.0/24", 22), ("192.0.2.0/24", 443)]
        step = FirewallStep()
        step.apply(ctx)
        self.assertEqual(self.ufw_mutations(host), [])
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_firewall_unrecognized_tagged_source_is_unparsed(self) -> None:
        host = self.firewall_converged_host()
        host.commands[self.UFW_STATUS] = completed(
            self.UFW_STATUS,
            "Status: active\n[ 1] 443/tcp ALLOW IN fictitious-source # gideon-provision\n",
        )
        self.assert_firewall_refusal(host, "ufw status could not be parsed")

    def test_active_deny_and_reject_are_met_without_resetting_policy(self) -> None:
        for policy in ("deny", "reject"):
            with self.subTest(policy=policy):
                host = self.firewall_converged_host()
                host.commands[self.UFW_VERBOSE] = completed(
                    self.UFW_VERBOSE,
                    f"Status: active\nDefault: {policy} (incoming), allow (outgoing)\n",
                )
                step = FirewallStep()
                reading = step.check(context(host))
                self.assertEqual(reading.disposition, Disposition.CONVERGED)
                host.calls.clear()
                step.apply(context(host))
                self.assertEqual([call for call in host.calls if call[0] in {"write_text", "unlink", "mkdir"}], [])
                self.assertNotIn(("run", (("ufw", "default", "deny", "incoming"), True)), host.calls)
                self.assertNotIn(("run", (("ufw", "--force", "enable"), True)), host.calls)
                self.assertIn(("run", (("ufw", "reload"), True)), host.calls)
                self.assertNotIn(DOCKER_VERSION_ARGV, [argv for argv, _, _ in host.runs])
                self.assertNotIn(DOCKER_PS_ARGV, [argv for argv, _, _ in host.runs])

    def test_active_allow_refuses_before_rules_drift_or_mutation(self) -> None:
        host = self.firewall_converged_host()
        host.files.pop("/etc/ufw/after.rules")
        host.commands[self.UFW_VERBOSE] = completed(
            self.UFW_VERBOSE, "Status: active\nDefault: allow (incoming), allow (outgoing)\n"
        )
        self.assert_firewall_refusal(host, "firewall default policy", "allow (incoming)", "deny (incoming)")

    def test_unreadable_default_policy_refuses_before_mutation(self) -> None:
        for response in (
            completed(("ufw", "status", "verbose"), "Status: active\n"),
            subprocess.CompletedProcess(list(self.UFW_VERBOSE), 1, "", "fictitious ufw error"),
        ):
            with self.subTest(response=response.returncode, output=response.stdout):
                host = self.firewall_converged_host()
                host.commands[self.UFW_VERBOSE] = response
                self.assert_firewall_refusal(host, "ufw status verbose", "default incoming policy")

    def test_firewall_block_missing_or_stale_is_drift(self) -> None:
        host = self.firewall_converged_host()
        host.files["/etc/ufw/after.rules"] = UFW_AFTER_RULES
        result = FirewallStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("firewall block in /etc/ufw/after.rules is missing", result.detail)
        host = self.firewall_converged_host()
        host.files["/etc/ufw/after.rules"] = host.files["/etc/ufw/after.rules"].replace("192.0.2.0/24 -p tcp", "198.51.100.0/24 -p tcp")
        result = FirewallStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("differs from site.lan_cidrs and site.https_only_cidrs", result.detail)

    def test_firewall_previous_markers_are_replaced_by_one_current_block(self) -> None:
        host = self.firewall_converged_host()
        host.files["/etc/ufw/after.rules"] = (
            UFW_AFTER_RULES
            + "\n# BEGIN gideon-provision docker-user\n"
            + "*filter\n:DOCKER-USER - [0:0]\nCOMMIT\n"
            + "# END gideon-provision docker-user\n"
        )
        reading = FirewallStep().check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("previous markers", reading.detail)
        FirewallStep().apply(context(host))
        after_rules = host.files["/etc/ufw/after.rules"]
        self.assertEqual(after_rules.count("# GIDEON BEGIN provision:firewall"), 1)
        self.assertEqual(after_rules.count("# GIDEON END provision:firewall"), 1)
        self.assertNotIn("# BEGIN gideon-provision docker-user", after_rules)
        self.assertNotIn("# END gideon-provision docker-user", after_rules)
        self.assertNotIn(":DOCKER-USER - [0:0]", after_rules)
        self.assertEqual(after_rules.count(":gideon-docker-user - [0:0]"), 1)
        self.assertEqual(FirewallStep().check(context(host)).disposition, Disposition.CONVERGED)
        host.write_modes.clear()
        FirewallStep().apply(context(host))
        self.assertEqual(host.write_modes, [])

    def test_firewall_chain_absent_or_inexact_is_drift(self) -> None:
        command = ("iptables", "-w", "-S", "gideon-docker-user")
        responses = (
            subprocess.CompletedProcess(list(command), 1, "", "fictitious absent chain"),
            completed(command, "-N gideon-docker-user\n-A gideon-docker-user -j RETURN\n"),
        )
        for response in responses:
            with self.subTest(returncode=response.returncode, stdout=response.stdout):
                host = self.firewall_converged_host()
                host.commands[command] = response
                result = FirewallStep().check(context(host))
                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertIn("firewall chain gideon-docker-user does not carry its rules", result.detail)

    def test_firewall_unreadable_chain_or_unit_is_unfixable(self) -> None:
        class UnreadableCommandHost(FakeHost):
            unreadable_command: tuple[str, ...]

            def run(
                self,
                argv: Command,
                *,
                check: bool = False,
                input: str | None = None,
                cwd: PathLike | None = None,
                env: Mapping[str, str] | None = None,
                timeout: float | None = None,
                passthrough: bool = False,
            ) -> subprocess.CompletedProcess[str]:
                if tuple(argv) == self.unreadable_command:
                    raise OSError("fictitious command refusal")
                return super().run(
                    argv, check=check, input=input, cwd=cwd, env=env,
                    timeout=timeout, passthrough=passthrough,
                )

        class UnreadableUnitHost(FakeHost):
            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                if os.fspath(path) == os.fspath(DOCKER_USER_UNIT):
                    raise PermissionError("fictitious unit refusal")
                return super().read_text(path, encoding=encoding)

        base = self.firewall_converged_host()
        for command in (
            ("iptables", "-w", "-S", "gideon-docker-user"),
            ("iptables", "-w", "-S", "DOCKER-USER"),
            ("systemctl", "is-enabled", "gideon-docker-user"),
        ):
            with self.subTest(command=command):
                command_host = UnreadableCommandHost(commands=base.commands, files=base.files)
                command_host.unreadable_command = command
                reading = FirewallStep().check(context(command_host))
                self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
                self.assertIn("cannot read", reading.detail)
                self.assertIn("Rewrite GIDEON's firewall block", reading.fix)
        unit_host = UnreadableUnitHost(commands=base.commands, files=base.files)
        reading = FirewallStep().check(context(unit_host))
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        self.assertIn(os.fspath(DOCKER_USER_UNIT), reading.detail)
        self.assertIn("Rewrite GIDEON's firewall block", reading.fix)

    def test_docker_user_rules_never_touch_container_egress_or_established_flows(self) -> None:
        rules = _docker_user_rules(["192.0.2.0/24", "198.51.100.0/24"], [])
        self.assertTrue(rules[0].startswith("-A gideon-docker-user -m conntrack --ctstate RELATED,ESTABLISHED"))
        self.assertEqual(rules[1:3], [
            "-A gideon-docker-user -i docker0 -m comment --comment gideon-provision -j RETURN",
            "-A gideon-docker-user -i br-+ -m comment --comment gideon-provision -j RETURN",
        ])
        self.assertTrue(rules[-1].endswith("-j RETURN"))
        drops = [rule for rule in rules if rule.endswith("-j DROP")]
        # One drop per published port per Docker bridge: only a packet forwarded
        # INTO a Docker bridge is judged. Forwarded traffic that leaves by any
        # other interface — the acceptance VM's NAT egress to an HTTPS host —
        # passes, whatever its destination port (the VM found this).
        self.assertEqual(len(drops), 4)
        self.assertTrue(all("-s " not in rule for rule in drops), "drops never judge by source address")
        self.assertEqual(
            sorted(rule.split(" -p ")[0] for rule in drops),
            sorted(f"-A gideon-docker-user -o {bridge}" for bridge in ("docker0", "br-+") for _ in (443, 5000)),
        )
        self.assertTrue(all("-o docker0" in rule or "-o br-+" in rule for rule in drops))
        self.assertEqual(sum("-s 198.51.100.0/24" in rule for rule in rules), 1)
        self.assertEqual(sum("192.168.122.0/24" in rule and "5000" in rule for rule in rules), 1)
        self.assertLess(max(index for index, rule in enumerate(rules) if "-j RETURN" in rule and "-s " in rule), rules.index(drops[0]))

    def test_firewall_foreign_rules_before_and_after_jump_are_preserved(self) -> None:
        host = self.firewall_converged_host()
        command = ("iptables", "-w", "-S", "DOCKER-USER")
        foreign_before = "-A DOCKER-USER -j RETURN"
        foreign_after = "-A DOCKER-USER -m comment --comment other-application -j RETURN"
        host.commands[command] = completed(
            command,
            "-N DOCKER-USER\n" + foreign_before + "\n" + _JUMP + "\n" + foreign_after + "\n",
        )
        self.assertEqual(FirewallStep().check(context(host)).disposition, Disposition.CONVERGED)
        host.calls.clear()
        FirewallStep().apply(context(host))
        self.assertFalse(any(
            command[:3] == ("iptables", "-w", "-D") for command, _, _ in host.runs
        ))

    def test_firewall_missing_jump_is_restored_by_start(self) -> None:
        host = self.firewall_converged_host()
        command = ("iptables", "-w", "-S", "DOCKER-USER")
        host.commands[command] = completed(command, "-N DOCKER-USER\n")
        reading = FirewallStep().check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("jump from DOCKER-USER into gideon-docker-user is missing", reading.detail)
        host.calls.clear()
        FirewallStep().apply(context(host))
        self.assertIn(("run", (("systemctl", "start", "gideon-docker-user"), True)), host.calls)
        self.assertLess(
            host.calls.index(("run", (("systemctl", "start", "gideon-docker-user"), True))),
            host.calls.index(("run", (command, True))),
        )

    def test_firewall_duplicate_jump_is_pruned_by_position(self) -> None:
        host = self.firewall_converged_host()
        command = ("iptables", "-w", "-S", "DOCKER-USER")
        foreign = "-A DOCKER-USER -j RETURN"
        host.commands[command] = completed(
            command, "-N DOCKER-USER\n" + _JUMP + "\n" + foreign + "\n" + _JUMP + "\n",
        )
        delete = ("iptables", "-w", "-D", "DOCKER-USER", "3")
        host.commands[delete] = completed(delete)
        reading = FirewallStep().check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("present more than once", reading.detail)
        host.calls.clear()
        FirewallStep().apply(context(host))
        self.assertEqual(
            [run for run, _, _ in host.runs if run[:3] == ("iptables", "-w", "-D")],
            [delete],
        )
        self.assertIn(("run", (delete, True)), host.calls)

    def test_firewall_previous_shared_rules_are_pruned_from_highest_position(self) -> None:
        host = self.firewall_converged_host()
        command = ("iptables", "-w", "-S", "DOCKER-USER")
        previous = [
            rule.replace("-A gideon-docker-user", "-A DOCKER-USER", 1)
            for rule in _docker_user_rules(["192.0.2.0/24"], [])
        ]
        self.assertEqual(len(previous), 10)
        host.commands[command] = completed(
            command, "-N DOCKER-USER\n" + _JUMP + "\n" + "\n".join(previous) + "\n",
        )
        expected_deletes = [
            ("iptables", "-w", "-D", "DOCKER-USER", str(position))
            for position in range(11, 1, -1)
        ]
        for delete in expected_deletes:
            host.commands[delete] = completed(delete)
        reading = FirewallStep().check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("previous rules remain in DOCKER-USER", reading.detail)
        host.calls.clear()
        FirewallStep().apply(context(host))
        deletes = [
            run for run, _, _ in host.runs if run[:3] == ("iptables", "-w", "-D")
        ]
        self.assertEqual(deletes, expected_deletes)
        self.assertNotIn(("iptables", "-w", "-D", "DOCKER-USER", "1"), deletes)

    def test_firewall_comment_prefix_is_foreign(self) -> None:
        host = self.firewall_converged_host()
        command = ("iptables", "-w", "-S", "DOCKER-USER")
        foreign = "-A DOCKER-USER -m comment --comment gideon-provision-x -j RETURN"
        host.commands[command] = completed(
            command, "-N DOCKER-USER\n" + _JUMP + "\n" + foreign + "\n",
        )
        self.assertEqual(FirewallStep().check(context(host)).disposition, Disposition.CONVERGED)
        host.calls.clear()
        FirewallStep().apply(context(host))
        self.assertFalse(any(
            run[:3] == ("iptables", "-w", "-D") for run, _, _ in host.runs
        ))

    def test_firewall_unit_missing_different_or_disabled(self) -> None:
        for state in ("missing", "different", "disabled"):
            with self.subTest(state=state):
                host = self.firewall_converged_host()
                unit = os.fspath(DOCKER_USER_UNIT)
                if state == "missing":
                    host.files.pop(unit)
                elif state == "different":
                    host.files[unit] = "[Unit]\nDescription=fictitious old unit\n"
                else:
                    command = ("systemctl", "is-enabled", "gideon-docker-user")
                    host.commands[command] = subprocess.CompletedProcess(
                        list(command), 1, "disabled\n", ""
                    )
                daemon_reload = ("systemctl", "daemon-reload")
                host.commands[daemon_reload] = completed(daemon_reload)
                reading = FirewallStep().check(context(host))
                self.assertEqual(reading.disposition, Disposition.DRIFT)
                self.assertIn("gideon-docker-user.service", reading.detail)
                host.calls.clear()
                FirewallStep().apply(context(host))
                wrote_unit = any(path == unit for path, _ in host.write_modes)
                self.assertEqual(wrote_unit, state != "disabled")
                self.assertEqual(
                    ("run", (daemon_reload, True)) in host.calls,
                    state != "disabled",
                )
                self.assertIn(("run", (("systemctl", "enable", "gideon-docker-user"), True)), host.calls)
                self.assertEqual(host.files[unit], _DOCKER_USER_UNIT_TEXT)
                if wrote_unit:
                    self.assertIn((unit, 0o644), host.write_modes)

    def test_time_sync_source_change_reloads_chrony(self) -> None:
        package = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "chrony")
        enabled = ("systemctl", "is-enabled", "chrony")
        active = ("systemctl", "is-active", "chrony")
        reload_sources = ("chronyc", "reload", "sources")
        enable = ("systemctl", "enable", "--now", "chrony")
        host = FakeHost(
            files={"/etc/chrony/sources.d/gideon.sources": "pool old.example iburst maxsources 3\n"},
            commands={
                package: completed(package, "install ok installed 1\n"),
                enabled: completed(enabled, "enabled\n"),
                active: completed(active, "active\n"),
                reload_sources: completed(reload_sources),
                enable: completed(enable),
                **dict(apt_command_results(["chrony"])),
            },
        )
        step = TimeSyncStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertEqual(host.files["/etc/chrony/sources.d/gideon.sources"], "pool example.org iburst maxsources 3\n")
        self.assertIn(("run", (reload_sources, True)), host.calls)


class WaitOnlineStepTests(unittest.TestCase):
    """The boot-time network wait accepts any one link online."""

    DROPIN = os.fspath(WAIT_ONLINE_DROPIN)

    def test_drop_in_truth_table(self) -> None:
        cases = (
            ("missing", None, Disposition.DRIFT, "is missing"),
            ("different", "[Service]\nExecStart=\n", Disposition.DRIFT, "differs"),
            ("present", _WAIT_ONLINE_TEXT, Disposition.CONVERGED, "has the any-link wait"),
        )
        for case, text, disposition, detail in cases:
            with self.subTest(case=case):
                host = FakeHost(files={} if text is None else {self.DROPIN: text})
                result = WaitOnlineStep().check(context(host))
                self.assertEqual(result.disposition, disposition)
                self.assertIn(detail, result.detail)
                self.assertEqual(result.fix, "" if disposition is Disposition.CONVERGED else _WAIT_ONLINE_FIX)
                # The unit's own state is never consulted: a check runs no command.
                self.assertEqual([call for call in host.calls if call[0] == "run"], [])

    def test_an_unreadable_drop_in_is_unfixable(self) -> None:
        class UnreadableHost(FakeHost):
            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                raise PermissionError(os.fspath(path))

        result = WaitOnlineStep().check(context(UnreadableHost()))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("cannot read", result.detail)
        self.assertEqual(result.fix, _WAIT_ONLINE_FIX)

    def test_apply_writes_the_drop_in_then_reloads_and_resets_the_unit(self) -> None:
        reload = ("systemctl", "daemon-reload")
        reset = ("systemctl", "reset-failed", "systemd-networkd-wait-online.service")
        host = FakeHost(commands={reload: completed(reload), reset: completed(reset)})
        WaitOnlineStep().apply(context(host))
        self.assertEqual(
            host.calls,
            [
                ("mkdir", (os.fspath(WAIT_ONLINE_DROPIN.parent), 0o755, True, True)),
                ("write_text", (self.DROPIN, _WAIT_ONLINE_TEXT)),
                ("run", (reload, True)),
                ("run", (reset, True)),
            ],
        )
        self.assertIn("--any", _WAIT_ONLINE_TEXT)
        self.assertEqual(WaitOnlineStep().check(context(host)).disposition, Disposition.CONVERGED)


class GideonCommandStepTests(unittest.TestCase):
    def test_command_file_truth_table(self) -> None:
        cases: tuple[
            tuple[
                str,
                dict[str, str],
                dict[str, os.stat_result],
                Disposition,
                str,
            ],
            ...,
        ] = (
            ("missing", {}, {}, Disposition.DRIFT, "missing"),
            (
                "different",
                {os.fspath(COMMAND_PATH): "#!/bin/sh\n"},
                {os.fspath(COMMAND_PATH): file_stat(COMMAND_MODE)},
                Disposition.DRIFT,
                "differs",
            ),
            (
                "wrong mode",
                {os.fspath(COMMAND_PATH): command_text(INSTALL_HOME)},
                {os.fspath(COMMAND_PATH): file_stat(0o644)},
                Disposition.DRIFT,
                "0644",
            ),
            (
                "converged",
                {os.fspath(COMMAND_PATH): command_text(INSTALL_HOME)},
                {os.fspath(COMMAND_PATH): file_stat(COMMAND_MODE)},
                Disposition.CONVERGED,
                "the release's command",
            ),
        )
        for name, files, stats, disposition, detail in cases:
            with self.subTest(name=name):
                result = GideonCommandStep().check(context(FakeHost(files=files, stats=stats)))
                self.assertEqual(result.disposition, disposition)
                self.assertIn(detail, result.detail)
                self.assertEqual(result.fix, "" if disposition is Disposition.CONVERGED else COMMAND_FIX)

    def test_unreadable_command_is_unfixable(self) -> None:
        class UnreadableHost(FakeHost):
            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                raise OSError(os.fspath(path))

        result = GideonCommandStep().check(context(UnreadableHost()))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("cannot read", result.detail)
        self.assertIn("Repair access", result.fix)

    def test_apply_creates_command_directory_then_writes_executable(self) -> None:
        host = FakeHost()
        announcement = GideonCommandStep().apply(context(host))
        self.assertEqual(announcement, COMMAND_ANNOUNCEMENT)
        self.assertEqual(
            host.calls,
            [
                ("mkdir", ("/usr/local/bin", 0o755, True, True)),
                ("write_text", (os.fspath(COMMAND_PATH), command_text(INSTALL_HOME))),
            ],
        )
        self.assertEqual(host.write_modes, [(os.fspath(COMMAND_PATH), COMMAND_MODE)])


class TimezoneStepTests(unittest.TestCase):
    SHOW = ("timedatectl", "show", "-p", "Timezone", "--value")

    def test_site_absent_is_pending_input_with_the_shared_site_fix(self) -> None:
        host = FakeHost()
        result = TimezoneStep().check(replace(context(host), site=None))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertEqual(result.fix, SITE_MISSING_FIX)

    def test_site_timezone_converges_and_check_runs_one_command(self) -> None:
        host = FakeHost()
        site = context(host).site
        assert site is not None
        host.commands[self.SHOW] = completed(self.SHOW, f"{site.office.timezone}\n")

        result = TimezoneStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertEqual(host.calls, [("run", (self.SHOW, False))])

    def test_different_timezone_drifts_and_apply_sets_the_site_timezone(self) -> None:
        host = FakeHost()
        site = context(host).site
        assert site is not None
        other_zone = "Etc/UTC"
        apply_command = ("timedatectl", "set-timezone", site.office.timezone)
        host.commands[self.SHOW] = completed(self.SHOW, f"{other_zone}\n")
        host.commands[apply_command] = completed(apply_command)

        result = TimezoneStep().check(context(host))
        TimezoneStep().apply(context(host))

        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn(other_zone, result.detail)
        self.assertIn(site.office.timezone, result.detail)
        self.assertEqual(
            host.calls,
            [
                ("run", (self.SHOW, False)),
                ("run", (self.SHOW, False)),
                ("run", (apply_command, True)),
            ],
        )

    def test_utc_alias_is_also_the_installed_default(self) -> None:
        host = FakeHost(commands={self.SHOW: completed(self.SHOW, "UTC\n")})
        reading = TimezoneStep().check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("installed default", reading.detail)

    def test_site_zone_is_met_without_a_write(self) -> None:
        host = FakeHost()
        site = context(host).site
        assert site is not None
        self.assertNotIn(site.office.timezone, ("Etc/UTC", "UTC"))
        host.commands[self.SHOW] = completed(self.SHOW, f"{site.office.timezone}\n")
        step = TimezoneStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        host.calls.clear()
        step.apply(context(host))
        self.assertEqual(host.calls, [("run", (self.SHOW, False))])

    def test_moved_short_zone_refuses_before_mutation(self) -> None:
        host = FakeHost(commands={self.SHOW: completed(self.SHOW, "America/New_York\n")})
        site = context(host).site
        assert site is not None
        self.assertNotEqual(site.office.timezone, "America/New_York")
        step = TimezoneStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        self.assertIn("time zone", reading.detail)
        self.assertIn("America/New_York", reading.detail)
        self.assertIn(site.office.timezone, reading.detail)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (reading.detail, reading.fix))
        assert_no_host_mutation(self, host, {self.SHOW})

    def test_timedatectl_failure_is_unfixable(self) -> None:
        host = FakeHost(
            commands={
                self.SHOW: subprocess.CompletedProcess(
                    list(self.SHOW), 1, "", "timedatectl failed\n"
                )
            }
        )

        result = TimezoneStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("systemd-timedated", result.fix)
        self.assertEqual(host.calls, [("run", (self.SHOW, False))])
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            TimezoneStep().apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (result.detail, result.fix))
        assert_no_host_mutation(self, host, {self.SHOW})


class MaintenanceStepTests(unittest.TestCase):
    PACKAGE = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "unattended-upgrades")
    NEEDRESTART_PACKAGE = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "needrestart")
    DROP_IN = os.fspath(AUTO_UPGRADES_DROP_IN)

    def maintenance_host(
        self,
        *,
        values: Mapping[str, str] | None = None,
        drop_in: str | None = None,
        needrestart_installed: bool = True,
        needrestart_drop_in: str | None = NEEDRESTART_DROP_IN_TEXT,
    ) -> FakeHost:
        output = "APT::Periodic \"\";\n"
        output += "".join(
            f'APT::Periodic::{key} "{value}";\n'
            for key, value in (values or {}).items()
        )
        files = {} if drop_in is None else {self.DROP_IN: drop_in}
        if needrestart_drop_in is not None:
            files[os.fspath(NEEDRESTART_DROP_IN)] = needrestart_drop_in
        return FakeHost(
            files=files,
            commands={
                self.PACKAGE: completed(self.PACKAGE, "install ok installed 99.0-fictitious\n"),
                self.NEEDRESTART_PACKAGE: subprocess.CompletedProcess(
                    list(self.NEEDRESTART_PACKAGE),
                    0 if needrestart_installed else 1,
                    "install ok installed 99.0-fictitious\n" if needrestart_installed else "",
                    "",
                ),
                _PERIODIC: completed(_PERIODIC, output),
            },
        )

    def assert_periodic_refusal(self, host: FakeHost, *details: str) -> None:
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
        for detail in details:
            self.assertIn(detail, reading.detail)
        host.calls.clear()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual((raised.exception.detail, raised.exception.fix), (reading.detail, reading.fix))
        assert_no_host_mutation(self, host, {self.PACKAGE, self.NEEDRESTART_PACKAGE, _PERIODIC})

    def test_unattended_upgrades_installs_and_writes_only_its_dropin(self) -> None:
        install = ("apt-get", "install", "-y", "unattended-upgrades")
        host = FakeHost(commands={
            self.PACKAGE: completed(self.PACKAGE),
            _PERIODIC: completed(_PERIODIC, "APT::Periodic \"\";\n"),
            **dict(apt_command_results(["unattended-upgrades"])),
        })
        step = UnattendedUpgradesStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertIn(("run", (install, True)), host.calls)
        self.assertIn(("run", (_PERIODIC, False)), host.calls)
        self.assertEqual(
            host.files[self.DROP_IN],
            'APT::Periodic::Update-Package-Lists "1";\n'
            'APT::Periodic::Unattended-Upgrade "1";\n',
        )
        self.assertEqual(host.write_modes, [(self.DROP_IN, 0o644)])

    def test_zero_without_a_drop_in_refuses_before_mutation(self) -> None:
        host = self.maintenance_host(values={
            "Update-Package-Lists": "0", "Unattended-Upgrade": "1"
        })
        self.assert_periodic_refusal(host, "apt periodic triggers", "Update-Package-Lists 0", "a value other than 0")

    def test_zero_with_a_clean_drop_in_refuses_before_mutation(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "0", "Unattended-Upgrade": "1"},
            drop_in='APT::Periodic::Update-Package-Lists "1";\n',
        )
        self.assert_periodic_refusal(host, "apt periodic triggers", "Update-Package-Lists 0", "a value other than 0")

    def test_zero_in_a_stale_drop_in_rewrites_only_its_key(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "0", "Unattended-Upgrade": "7"},
            drop_in='APT::Periodic::Update-Package-Lists "0";\n',
        )
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("holds a line GIDEON does not write", reading.detail)
        host.calls.clear()
        step.apply(context(host))
        self.assertEqual(host.files[self.DROP_IN], 'APT::Periodic::Update-Package-Lists "1";\n')
        self.assertEqual(
            [call for call in host.calls if call[0] == "write_text"],
            [("write_text", (self.DROP_IN, 'APT::Periodic::Update-Package-Lists "1";\n'))],
        )

    def test_weekly_lists_with_unset_upgrade_writes_only_the_unset_key(self) -> None:
        host = self.maintenance_host(values={"Update-Package-Lists": "7"})
        step = UnattendedUpgradesStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertEqual(host.files[self.DROP_IN], 'APT::Periodic::Unattended-Upgrade "1";\n')

    def test_both_unset_write_both_lines(self) -> None:
        host = self.maintenance_host()
        step = UnattendedUpgradesStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertEqual(
            host.files[self.DROP_IN],
            'APT::Periodic::Update-Package-Lists "1";\n'
            'APT::Periodic::Unattended-Upgrade "1";\n',
        )

    def test_both_on_without_a_drop_in_are_met_without_a_write(self) -> None:
        host = self.maintenance_host(values={
            "Update-Package-Lists": "7", "Unattended-Upgrade": "1"
        })
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.CONVERGED)
        self.assertIn("Update-Package-Lists 7", reading.detail)
        host.calls.clear()
        step.apply(context(host))
        assert_no_host_mutation(self, host, {self.PACKAGE, self.NEEDRESTART_PACKAGE, _PERIODIC})
        self.assertNotIn(self.DROP_IN, host.files)

    def test_failing_apt_config_refuses_before_mutation(self) -> None:
        host = self.maintenance_host()
        host.commands[_PERIODIC] = subprocess.CompletedProcess(
            list(_PERIODIC), 2, "", "fictitious apt error\nsecond line\n"
        )
        self.assert_periodic_refusal(host, "apt-config", "fictitious apt error")

    def test_needrestart_drop_in_adds_two_overrides_and_sets_nothing_else(self) -> None:
        settings = [
            line for line in NEEDRESTART_DROP_IN_TEXT.splitlines()
            if line and not line.startswith("#")
        ]
        self.assertEqual(settings, [
            "$nrconf{override_rc}{qr(^gideon-)} = 0;",
            r"$nrconf{override_rc}{qr(^actions\.runner\.)} = 0;",
        ])

    def test_missing_needrestart_drop_in_writes_only_its_exact_text(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "7", "Unattended-Upgrade": "1"},
            needrestart_drop_in=None,
        )
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn("needrestart would restart GIDEON's units", reading.detail)
        self.assertIn(os.fspath(NEEDRESTART_DROP_IN), reading.detail)
        self.assertIn(os.fspath(NEEDRESTART_DROP_IN), reading.fix)
        step.apply(context(host))
        self.assertEqual(host.files, {os.fspath(NEEDRESTART_DROP_IN): NEEDRESTART_DROP_IN_TEXT})
        self.assertEqual(host.write_modes, [(os.fspath(NEEDRESTART_DROP_IN), 0o644)])
        self.assertEqual(
            [call for call in host.calls if call[0] == "write_text"],
            [("write_text", (os.fspath(NEEDRESTART_DROP_IN), NEEDRESTART_DROP_IN_TEXT))],
        )
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_equal_needrestart_drop_in_is_met_without_a_write(self) -> None:
        host = self.maintenance_host(values={
            "Update-Package-Lists": "7", "Unattended-Upgrade": "1"
        })
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.CONVERGED)
        self.assertIn("needrestart defers the gideon-* and actions.runner.* units", reading.detail)
        self.assertIn(os.fspath(NEEDRESTART_DROP_IN), reading.detail)
        step.apply(context(host))
        assert_no_host_mutation(self, host, {self.PACKAGE, self.NEEDRESTART_PACKAGE, _PERIODIC})

    def test_differing_needrestart_drop_in_is_rewritten_whole(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "7", "Unattended-Upgrade": "1"},
            needrestart_drop_in="# fictitious obsolete deferral\n",
        )
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn(f"{NEEDRESTART_DROP_IN} differs from GIDEON's text", reading.detail)
        step.apply(context(host))
        self.assertEqual(host.files, {os.fspath(NEEDRESTART_DROP_IN): NEEDRESTART_DROP_IN_TEXT})
        self.assertEqual(host.write_modes, [(os.fspath(NEEDRESTART_DROP_IN), 0o644)])

    def test_absent_needrestart_needs_no_drop_in_or_write(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "7", "Unattended-Upgrade": "1"},
            needrestart_installed=False,
            needrestart_drop_in=None,
        )
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.CONVERGED)
        self.assertIn("needrestart is not installed, no deferral file needed", reading.detail)
        step.apply(context(host))
        assert_no_host_mutation(self, host, {self.PACKAGE, self.NEEDRESTART_PACKAGE, _PERIODIC})
        self.assertEqual(host.files, {})

    def test_unreadable_needrestart_drop_in_refuses_before_either_write(self) -> None:
        host = self.maintenance_host(needrestart_drop_in=None)
        host.stats[os.fspath(NEEDRESTART_DROP_IN)] = os.stat_result(
            (stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 0, 0, 0, 0)
        )
        self.assert_periodic_refusal(host, "cannot read", os.fspath(NEEDRESTART_DROP_IN))
        self.assertIn(os.fspath(NEEDRESTART_DROP_IN), UnattendedUpgradesStep().check(context(host)).fix)
        self.assertEqual(host.files, {})

    def test_periodic_shortfall_with_missing_needrestart_drop_in_refuses(self) -> None:
        host = self.maintenance_host(
            values={"Update-Package-Lists": "0", "Unattended-Upgrade": "1"},
            needrestart_drop_in=None,
        )
        self.assert_periodic_refusal(host, "apt periodic triggers", "Update-Package-Lists 0")
        self.assertEqual(host.files, {})

    def test_periodic_drift_with_missing_needrestart_drop_in_writes_both_in_order(self) -> None:
        host = self.maintenance_host(needrestart_drop_in=None)
        step = UnattendedUpgradesStep()
        reading = step.check(context(host))
        self.assertEqual(reading.disposition, Disposition.DRIFT)
        self.assertIn(self.DROP_IN, reading.detail)
        self.assertIn(os.fspath(NEEDRESTART_DROP_IN), reading.detail)
        self.assertEqual(reading.fix, f"Write {AUTO_UPGRADES_DROP_IN}, then re-run provision.")
        step.apply(context(host))
        self.assertEqual(
            [call for call in host.calls if call[0] == "write_text"],
            [
                ("write_text", (
                    self.DROP_IN,
                    'APT::Periodic::Update-Package-Lists "1";\n'
                    'APT::Periodic::Unattended-Upgrade "1";\n',
                )),
                ("write_text", (os.fspath(NEEDRESTART_DROP_IN), NEEDRESTART_DROP_IN_TEXT)),
            ],
        )


class HostToolsStepTests(unittest.TestCase):
    LDAP = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "ldap-utils")
    SKOPEO = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "skopeo")
    AGE = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "age")
    RSYNC = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "rsync")

    def test_missing_tools_install_together_and_converge_when_present(self) -> None:
        update = ("apt-get", "update")
        install = ("apt-get", "install", "-y", "ldap-utils", "skopeo", "age", "rsync")
        host = FakeHost(commands=dict(apt_command_results((
            "ldap-utils", "skopeo", "age", "rsync",
        ))))
        step = HostToolsStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("ldap-utils, skopeo, age, rsync", result.detail)
        self.assertIn("apt-get install -y ldap-utils skopeo age rsync", result.fix)
        step.apply(context(host))
        # The lists are refreshed before the install: a fresh cloud image ships
        # none, and skopeo and age live in universe (the acceptance VM found this).
        runs = [command for command, _cwd, _env in host.runs]
        self.assertLess(runs.index(update), runs.index(install))
        self.assertIn(("run", (install, True)), host.calls)
        host.commands[self.LDAP] = completed(self.LDAP, "hold ok installed 2.6.7\n")
        host.commands[self.SKOPEO] = completed(self.SKOPEO, "install ok installed 1.21.0\n")
        host.commands[self.AGE] = completed(self.AGE, "install ok installed 1.0.0\n")
        host.commands[self.RSYNC] = completed(self.RSYNC, "install ok installed 3.2.7\n")
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_only_the_missing_tool_is_installed(self) -> None:
        install = ("apt-get", "install", "-y", "skopeo")
        host = FakeHost(
            commands={
                self.LDAP: completed(self.LDAP, "install ok installed 2.6.7\n"),
                self.AGE: completed(self.AGE, "install ok installed 1.0.0\n"),
                self.RSYNC: completed(self.RSYNC, "install ok installed 3.2.7\n"),
                **dict(apt_command_results(["skopeo"])),
            }
        )
        step = HostToolsStep()
        self.assertIn("skopeo", step.check(context(host)).detail)
        step.apply(context(host))
        self.assertIn(("run", (install, True)), host.calls)


class ArchiveToolsStepTests(unittest.TestCase):
    RCLONE = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "rclone")

    def test_absent_rclone_is_the_only_package_installed_then_present_apply_is_inert(self) -> None:
        host = FakeHost(commands=dict(apt_command_results(("rclone",))))
        step = ArchiveToolsStep()
        self.assertTrue(step.build_box_only)
        self.assertFalse(step.needs_site)
        checked = step.check(context(host, no_site=True))
        self.assertEqual(checked.disposition, Disposition.DRIFT)
        self.assertIn("rclone not installed", checked.detail)
        self.assertIn("apt-get install -y rclone", checked.fix)
        step.apply(context(host, no_site=True))
        commands = [command for command, _cwd, _env in host.runs]
        self.assertEqual([command for command in commands if command[0] == "apt-get"], [
            ("apt-get", "update"), ("apt-get", "-s", "install", "-y", "rclone"),
            ("apt-get", "install", "-y", "rclone"),
        ])
        self.assertTrue(all(command == self.RCLONE for command in commands if command[0] == "dpkg-query"))
        self.assertIn(("run", (("apt-get", "install", "-y", "rclone"), True)), host.calls)
        host.commands[self.RCLONE] = completed(self.RCLONE, "install ok installed 1000.0.0\n")
        host.runs.clear()
        checked = step.check(context(host, no_site=True))
        self.assertEqual(checked.disposition, Disposition.CONVERGED)
        self.assertEqual(checked.detail, "rclone is installed")
        step.apply(context(host, no_site=True))
        self.assertTrue(all(command == self.RCLONE for command, _cwd, _env in host.runs))

    def test_present_or_held_rclone_needs_no_apt_call(self) -> None:
        for status in ("install ok", "hold ok"):
            with self.subTest(status=status):
                host = FakeHost(commands={self.RCLONE: completed(self.RCLONE, f"{status} installed 1000.0.0\n")})
                step = ArchiveToolsStep()
                self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
                step.apply(context(host))
                self.assertTrue(host.runs)
                self.assertTrue(all(command == self.RCLONE for command, _cwd, _env in host.runs))


class SessionHookStepTests(unittest.TestCase):
    PROGRAM = sessionhook.HOOK_PROGRAM
    ADAPTER = sessionhook.ADAPTER_PROGRAM
    PLUGIN = sessionhook.PLUGIN_FILE
    SETTINGS = sessionhook.HOOK_SETTINGS
    REQUIREMENTS = sessionhook.CODEX_REQUIREMENTS
    OPENCODE_CONFIG = sessionhook.OPENCODE_CONFIG
    ROOT = sessionhook.MANAGED_SETTINGS_DIR
    DIRECTORY = str(Path(SETTINGS).parent)
    CODEX_DIRECTORY = sessionhook.CODEX_MANAGED_DIR
    OPENCODE_DIRECTORY = sessionhook.OPENCODE_MANAGED_DIR
    PLUGIN_DIRECTORY = sessionhook.PLUGIN_DIR
    SOURCE = Path(sessionhook.__file__).read_text(encoding="utf-8")
    ADAPTER_SOURCE = Path(sessionadapter.__file__).read_text(encoding="utf-8")
    PLUGIN_SOURCE_PATH = Path(sessionhook.__file__).with_name("sessionplugin.js")
    PLUGIN_SOURCE = PLUGIN_SOURCE_PATH.read_text(encoding="utf-8")
    MODES = {
        PROGRAM: 0o755, ADAPTER: 0o755, PLUGIN: 0o644, SETTINGS: 0o644, REQUIREMENTS: 0o644, OPENCODE_CONFIG: 0o644,
    }
    PROOFS = ((ADAPTER, "codex"), (ADAPTER, "opencode"), (ADAPTER, "codex"), (ADAPTER, "codex"))

    class ProofHost(FakeHost):
        failure: subprocess.CompletedProcess[str] | Exception | None = None
        failing_tool: str | None = None

        def run(
            self, argv: Command, *, check: bool = False, input: str | None = None,
            cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, passthrough: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            assert input is not None
            payload = json.loads(input)
            tool = payload.get("tool_name", payload.get("tool"))
            rule = "data-path" if tool in ("Bash", "shell") else "mcp-server"
            refusal = f"{sessionhook.HOOK_IDENTIFIER} ({rule}): fictitious refusal\n"
            failure = self.failure if tool == self.failing_tool else None
            self.commands[tuple(argv)] = (
                failure if isinstance(failure, subprocess.CompletedProcess)
                else subprocess.CompletedProcess(list(argv), 2, "", refusal)
            )
            result = super().run(
                argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough,
            )
            if isinstance(failure, Exception):
                raise failure
            return result

    def stale_content(self, path: str) -> str:
        if path == self.REQUIREMENTS:
            return f"# {MANAGED_MARKER}\n# fictitious stale content\n"
        if path == self.OPENCODE_CONFIG:
            return f"// {MANAGED_MARKER}\n// fictitious stale content\n"
        return "fictitious stale content\n"

    def installed_host(self) -> ProofHost:
        return self.ProofHost(
            files={
                self.PROGRAM: self.SOURCE, self.ADAPTER: self.ADAPTER_SOURCE, self.PLUGIN: self.PLUGIN_SOURCE,
                self.SETTINGS: _DROP_IN, self.REQUIREMENTS: codex_requirements(), self.OPENCODE_CONFIG: opencode_config(),
            },
            stats={
                self.ROOT: directory_stat(0o755),
                self.DIRECTORY: directory_stat(0o755),
                self.CODEX_DIRECTORY: directory_stat(0o755),
                self.OPENCODE_DIRECTORY: directory_stat(0o755),
                self.PLUGIN_DIRECTORY: directory_stat(0o755),
                **{path: file_stat(mode, 0, 0) for path, mode in self.MODES.items()},
            },
        )

    def test_drop_in_limits_the_stdio_mcp_environment_and_keeps_the_hook(self) -> None:
        document = json.loads(_DROP_IN)
        self.assertEqual(document["env"], {"CLAUDE_CODE_MCP_ALLOWLIST_ENV": "1"})
        self.assertNotIn("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", _DROP_IN)
        self.assertEqual(document["hooks"], {
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": self.PROGRAM,
                    "args": [],
                    "onFailure": "block",
                    "timeout": _HOOK_TIMEOUT,
                }],
            }],
        })

    def test_drop_in_environment_drift_repairs_only_the_settings_and_proves(self) -> None:
        step = SessionHookStep()
        for case, env in (
            ("missing", None),
            ("disabled", {_MCP_ALLOWLIST_ENV: "0"}),
            ("scrub", {_MCP_ALLOWLIST_ENV: "1", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}),
        ):
            with self.subTest(case=case):
                host = self.installed_host()
                document = json.loads(_DROP_IN)
                if env is None:
                    del document["env"]
                else:
                    document["env"] = env
                host.files[self.SETTINGS] = json.dumps(document, indent=2) + "\n"
                ctx = context(host, no_site=True)
                result = step.check(ctx)
                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertIn(self.SETTINGS, result.detail)
                self.assertEqual(result.fix, f"Repair {self.SETTINGS}, then re-run provision.")
                self.assertFalse(host.runs)
                step.apply(ctx)
                self.assertEqual(host.write_modes, [(self.SETTINGS, self.MODES[self.SETTINGS])])
                self.assertEqual(host.files[self.SETTINGS], _DROP_IN)
                self.assertEqual([call for op, call in host.calls if op == "run"],
                                 [(proof, False) for proof in self.PROOFS])
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
                self.assertIsNone(step.apply(ctx))

    def test_converged_check_reads_the_directories_programs_then_settings_and_proves(self) -> None:
        step = SessionHookStep()
        host = self.installed_host()
        self.assertFalse(step.needs_site)
        with patch.object(host, "run", wraps=host.run) as run:
            result = step.check(context(host, no_site=True))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        for path in self.MODES:
            self.assertIn(path, result.detail)
        self.assertEqual(host.calls, [
            ("stat", self.ROOT), ("stat", self.DIRECTORY), ("stat", self.CODEX_DIRECTORY),
            ("stat", self.OPENCODE_DIRECTORY), ("stat", self.PLUGIN_DIRECTORY),
            ("read_text", self.PROGRAM), ("stat", self.PROGRAM),
            ("read_text", self.ADAPTER), ("stat", self.ADAPTER),
            ("read_text", self.PLUGIN), ("stat", self.PLUGIN),
            ("read_text", self.SETTINGS), ("stat", self.SETTINGS),
            ("read_text", self.REQUIREMENTS), ("stat", self.REQUIREMENTS),
            ("read_text", self.OPENCODE_CONFIG), ("stat", self.OPENCODE_CONFIG),
            *(("run", (proof, False)) for proof in self.PROOFS),
        ])
        self.assertIn("every adapter proof passed", result.detail)
        for proof, (args, kwargs) in zip(self.PROOFS, run.call_args_list, strict=True):
            self.assertEqual(args, (list(proof),))
            self.assertEqual(kwargs["timeout"], _HOOK_TIMEOUT)
        calls = [json.loads(kwargs["input"]) for _, kwargs in run.call_args_list]
        for key in ("session_id", "turn_id"):
            self.assertIsInstance(calls[0][key], str)
            self.assertTrue(calls[0][key])
        self.assertEqual(calls, self.proof_calls(calls[0]["session_id"], calls[0]["turn_id"]))

    def proof_calls(self, session_id: str, turn_id: str) -> list[dict[str, object]]:
        codex = {"session_id": session_id, "turn_id": turn_id, "hook_event_name": "PreToolUse", "cwd": "/"}
        command = {"command": f"stat {sessionhook.DRILL_ROOT}"}
        return [
            {**codex, "tool_name": "Bash", "tool_input": command},
            {"tool": "shell", "input": command, "sessionID": session_id, "directory": "/"},
            {**codex, "tool_name": f"mcp__{_PROOF_SERVER}__lookup", "tool_input": {}},
            {**codex, "tool_name": "ReadMcpResourceTool", "tool_input": {}},
        ]

    def test_proof_failures_are_unfixable_without_echoing_the_call(self) -> None:
        for index, proof in enumerate(self.PROOFS):
            _, payload, rule = _PROOF_CALLS[index]
            tool = str(payload.get("tool_name", payload.get("tool")))
            call_text = json.dumps(payload)
            wrong = "data-path" if rule == "mcp-server" else "own-files"
            refusal = f"{sessionhook.HOOK_IDENTIFIER} ({rule}): {call_text}"
            for detail, outcome in (
                ("answered the call", subprocess.CompletedProcess(list(proof), 0, call_text, "")),
                ("wrong refusal rule", subprocess.CompletedProcess(
                    list(proof), 2, "", f"{sessionhook.HOOK_IDENTIFIER} ({wrong}): {call_text}",
                )),
                ("exited 1", subprocess.CompletedProcess(list(proof), 1, "", call_text)),
                ("exited -9", subprocess.CompletedProcess(list(proof), -9, "", "")),
                ("wrote to stdout", subprocess.CompletedProcess(list(proof), 2, call_text, refusal)),
                ("wrong refusal rule", subprocess.CompletedProcess(list(proof), 2, "", "")),
                ("timed out", subprocess.TimeoutExpired(list(proof), _HOOK_TIMEOUT, output=call_text)),
                ("could not run", OSError(call_text)),
                ("could not run", subprocess.CalledProcessError(1, list(proof), output=call_text)),
            ):
                with self.subTest(tool=tool, detail=detail):
                    host = self.installed_host()
                    host.failing_tool = tool
                    host.failure = outcome
                    with patch.object(host, "run", wraps=host.run) as run:
                        result = SessionHookStep().check(context(host, no_site=True))
                    self.assertEqual([invocation.args for invocation in run.call_args_list],
                                     [(list(previous),) for previous in self.PROOFS[:index + 1]])
                    self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                    self.assertIn(proof[1], result.detail)
                    self.assertIn(rule, result.detail)
                    self.assertNotIn(tool, result.detail)
                    self.assertNotIn(call_text, result.detail)
                    self.assertIn(detail, result.detail)
                    self.assertNotIn(sessionhook.DRILL_ROOT, result.detail)
                    self.assertIn("Repair the installed session adapter or hook", result.fix)
                    self.assertIn("re-run provision", result.fix)
                    self.assertEqual(host.write_modes, [])

    def test_a_directory_the_session_user_cannot_enter_is_drift_and_repaired(self) -> None:
        step = SessionHookStep()
        for path in (self.ROOT, self.DIRECTORY, self.CODEX_DIRECTORY, self.OPENCODE_DIRECTORY, self.PLUGIN_DIRECTORY):
            for case, details in (
                ("root-only", directory_stat(0o700)),
                ("owner", directory_stat(0o755, 1000, 0)),
                ("group", directory_stat(0o755, 0, 1000)),
            ):
                with self.subTest(path=path, case=case):
                    host = self.installed_host()
                    host.stats[path] = details
                    ctx = context(host, no_site=True)
                    result = step.check(ctx)
                    self.assertEqual(result.disposition, Disposition.DRIFT)
                    self.assertIn(path, result.detail)
                    self.assertIn(path, result.fix)
                    self.assertIn("re-run provision", result.fix)
                    step.apply(ctx)
                    self.assertEqual(host.write_modes, [])
                    self.assertIn(("chmod", (path, 0o755)), host.calls)
                    self.assertIn(("chown", (path, 0, 0)), host.calls)

    def test_a_directory_path_holding_another_file_is_unfixable(self) -> None:
        step = SessionHookStep()
        for path in (self.DIRECTORY, self.OPENCODE_DIRECTORY, self.PLUGIN_DIRECTORY):
            with self.subTest(path=path):
                host = self.installed_host()
                host.stats[path] = file_stat(0o755, 0, 0)
                ctx = context(host, no_site=True)
                result = step.check(ctx)
                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn(f"{path} is not a directory", result.detail)
                with self.assertRaises(StepFailure):
                    step.apply(ctx)
                self.assertEqual(host.write_modes, [])

    def test_file_drift_reports_the_path_and_fix(self) -> None:
        step = SessionHookStep()
        for path, mode in self.MODES.items():
            for case in ("absent", "content", "mode", "owner", "group"):
                with self.subTest(path=path, case=case):
                    host = self.installed_host()
                    if case == "absent":
                        del host.files[path]
                        del host.stats[path]
                    elif case == "content":
                        host.files[path] = self.stale_content(path)
                    elif case == "mode":
                        host.stats[path] = file_stat(0o600, 0, 0)
                    elif case == "owner":
                        host.stats[path] = file_stat(mode, 1000, 0)
                    else:
                        host.stats[path] = file_stat(mode, 0, 1000)

                    result = step.check(context(host, no_site=True))
                    self.assertEqual(result.disposition, Disposition.DRIFT)
                    self.assertIn(path, result.detail)
                    self.assertIn(path, result.fix)
                    self.assertIn("re-run provision", result.fix)
                    self.assertFalse(host.runs)

    def test_unreadable_file_is_unfixable(self) -> None:
        step = SessionHookStep()
        for path in self.MODES:
            for operation in ("read_text", "stat"):
                with self.subTest(path=path, operation=operation):
                    host = self.installed_host()
                    original = getattr(host, operation)

                    def unreadable(candidate: PathLike, target: str = path, read=original) -> object:
                        if os.fspath(candidate) == target:
                            raise PermissionError("fictitious unreadable file")
                        return read(candidate)

                    with patch.object(host, operation, side_effect=unreadable):
                        result = step.check(context(host, no_site=True))
                    self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                    self.assertIn(path, result.detail)
                    self.assertIn("fictitious unreadable file", result.detail)
                    self.assertIn("re-run provision", result.fix)

    def test_unreadable_settings_prevent_apply_even_with_a_missing_program(self) -> None:
        step = SessionHookStep()
        for settings in (self.SETTINGS, self.REQUIREMENTS, self.OPENCODE_CONFIG):
            with self.subTest(settings=settings):
                host = self.installed_host()
                del host.files[self.PROGRAM]
                del host.stats[self.PROGRAM]

                def read_text(path: PathLike, target: str = settings, read=host.read_text) -> str:
                    if os.fspath(path) == target:
                        raise PermissionError("fictitious unreadable settings")
                    return read(path)

                ctx = context(host, no_site=True)
                with patch.object(host, "read_text", side_effect=read_text):
                    self.assertEqual(step.check(ctx).disposition, Disposition.UNFIXABLE)
                    with self.assertRaises(StepFailure) as refused:
                        step.apply(ctx)
                self.assertIn(settings, refused.exception.detail)
                self.assertIn("re-run provision", refused.exception.fix)
                self.assertEqual(host.write_modes, [])

    def test_foreign_managed_documents_prevent_all_repairs(self) -> None:
        step = SessionHookStep()
        for path, comment in ((self.REQUIREMENTS, "#"), (self.OPENCODE_CONFIG, "//")):
            for text in ("", f"{comment} fictitious foreign requirements\n", f"\n{comment} {MANAGED_MARKER}\n"):
                with self.subTest(path=path, text=text):
                    host = self.installed_host()
                    host.files[path] = text
                    del host.files[self.ADAPTER]
                    del host.stats[self.ADAPTER]
                    ctx = context(host, no_site=True)
                    result = step.check(ctx)
                    self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                    self.assertIn(path, result.detail)
                    self.assertIn("another party", result.detail)
                    self.assertIn("GIDEON never overwrites it", result.detail)
                    self.assertIn("re-run provision", result.fix)
                    with self.assertRaises(StepFailure) as refused:
                        step.apply(ctx)
                    self.assertEqual(refused.exception.detail, result.detail)
                    self.assertEqual(refused.exception.fix, result.fix)
                    self.assertEqual(host.files[path], text)
                    self.assertTrue(all(operation in {"read_text", "stat"} for operation, _ in host.calls))

    def test_unreadable_adapter_or_plugin_source_prevents_all_repairs(self) -> None:
        original_read = Path.read_text
        step = SessionHookStep()
        for source, name in ((Path(sessionadapter.__file__), "adapter"), (self.PLUGIN_SOURCE_PATH, "plugin")):
            with self.subTest(source=source):
                host = FakeHost()
                ctx = context(host, no_site=True)

                def unreadable(path: Path, *, encoding: str | None = None, target: Path = source,
                               kind: str = name) -> str:
                    if path == target:
                        raise PermissionError(f"fictitious unreadable {kind} source")
                    return original_read(path, encoding=encoding)

                with patch.object(Path, "read_text", autospec=True, side_effect=unreadable):
                    result = step.check(ctx)
                    self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                    self.assertIn(str(source), result.detail)
                    self.assertIn(f"fictitious unreadable {name} source", result.detail)
                    self.assertIn(f"Restore the session {name} source", result.fix)
                    with self.assertRaises(StepFailure) as refused:
                        step.apply(ctx)
                self.assertEqual(refused.exception.detail, result.detail)
                self.assertEqual(refused.exception.fix, result.fix)
                self.assertEqual(host.write_modes, [])
                self.assertFalse(host.runs)

    def test_apply_installs_programs_before_documents_and_then_proves(self) -> None:
        host = self.ProofHost()
        with patch.object(host, "run", wraps=host.run) as run:
            announcement = SessionHookStep().apply(context(host, no_site=True))
        self.assertEqual([invocation.args for invocation in run.call_args_list], [(list(proof),) for proof in self.PROOFS])
        calls = [json.loads(invocation.kwargs["input"]) for invocation in run.call_args_list]
        self.assertEqual(calls, self.proof_calls(calls[0]["session_id"], calls[0]["turn_id"]))
        self.assertEqual(host.files[self.PROGRAM], self.SOURCE)
        self.assertEqual(host.files[self.ADAPTER], self.ADAPTER_SOURCE)
        self.assertEqual(host.files[self.PLUGIN], self.PLUGIN_SOURCE)
        self.assertEqual(host.write_modes, list(self.MODES.items()))
        drop_in = host.files[self.SETTINGS]
        self.assertEqual(json.loads(drop_in), {
            "env": {"CLAUDE_CODE_MCP_ALLOWLIST_ENV": "1"},
            "hooks": {
                "PreToolUse": [{
                    "matcher": "*",
                    "hooks": [{
                        "type": "command",
                        "command": self.PROGRAM,
                        "args": [],
                        "onFailure": "block",
                        "timeout": _HOOK_TIMEOUT,
                    }],
                }],
            },
        })
        requirements = host.files[self.REQUIREMENTS]
        self.assertEqual(requirements.splitlines()[0], f"# {MANAGED_MARKER}")
        self.assertEqual(requirements.splitlines().count(f"# {MANAGED_MARKER}"), 1)
        self.assertEqual(tomllib.loads(requirements), {
            "features": {"hooks": True},
            "hooks": {"PreToolUse": [{"hooks": [{
                "type": "command", "command": f"{self.ADAPTER} codex",
                "timeout": _HOOK_TIMEOUT, "onFailure": "block",
            }]}]},
        })
        config = host.files[self.OPENCODE_CONFIG]
        self.assertEqual(config.splitlines()[0], f"// {MANAGED_MARKER}")
        self.assertEqual(config.splitlines().count(f"// {MANAGED_MARKER}"), 1)
        self.assertEqual(json.loads(config.partition("\n")[2]), {
            "policies": [
                {"action": "plugin.use", "resource": "*", "effect": "deny"},
                {"action": "plugin.use", "resource": self.PLUGIN_DIRECTORY, "effect": "allow"},
            ],
            "plugins": [self.PLUGIN_DIRECTORY],
        })
        self.assertEqual(sessionadapter.HOOK_PROGRAM, self.PROGRAM)
        self.assertEqual(sessionadapter.HOOK_IDENTIFIER, sessionhook.HOOK_IDENTIFIER)
        self.assertEqual(sessionadapter.SYSLOG_SOCKET, sessionhook.SYSLOG_SOCKET)
        program, = re.findall(r"^const ADAPTER_PROGRAM = (.+);$", self.PLUGIN_SOURCE, re.MULTILINE)
        timeout, = re.findall(r"^const PLUGIN_TIMEOUT_MS = (.+);$", self.PLUGIN_SOURCE, re.MULTILINE)
        self.assertEqual(json.loads(program), self.ADAPTER)
        self.assertLess(sessionadapter.ADAPTER_TIMEOUT, _HOOK_TIMEOUT)
        self.assertEqual(json.loads(timeout), _HOOK_TIMEOUT * 1000)
        self.assertEqual([call for call in host.calls if call[0] not in {"stat", "read_text"}], [
            ("mkdir", (self.ROOT, 0o755, True, True)),
            ("chmod", (self.ROOT, 0o755)), ("chown", (self.ROOT, 0, 0)),
            ("mkdir", (self.DIRECTORY, 0o755, True, True)),
            ("chmod", (self.DIRECTORY, 0o755)), ("chown", (self.DIRECTORY, 0, 0)),
            ("mkdir", (self.CODEX_DIRECTORY, 0o755, True, True)),
            ("chmod", (self.CODEX_DIRECTORY, 0o755)), ("chown", (self.CODEX_DIRECTORY, 0, 0)),
            ("mkdir", (self.OPENCODE_DIRECTORY, 0o755, True, True)),
            ("chmod", (self.OPENCODE_DIRECTORY, 0o755)), ("chown", (self.OPENCODE_DIRECTORY, 0, 0)),
            ("mkdir", (self.PLUGIN_DIRECTORY, 0o755, True, True)),
            ("chmod", (self.PLUGIN_DIRECTORY, 0o755)), ("chown", (self.PLUGIN_DIRECTORY, 0, 0)),
            ("write_text", (self.PROGRAM, self.SOURCE)),
            ("chmod", (self.PROGRAM, 0o755)), ("chown", (self.PROGRAM, 0, 0)),
            ("write_text", (self.ADAPTER, self.ADAPTER_SOURCE)),
            ("chmod", (self.ADAPTER, 0o755)), ("chown", (self.ADAPTER, 0, 0)),
            ("write_text", (self.PLUGIN, self.PLUGIN_SOURCE)),
            ("chmod", (self.PLUGIN, 0o644)), ("chown", (self.PLUGIN, 0, 0)),
            ("write_text", (self.SETTINGS, drop_in)),
            ("chmod", (self.SETTINGS, 0o644)), ("chown", (self.SETTINGS, 0, 0)),
            ("write_text", (self.REQUIREMENTS, requirements)),
            ("chmod", (self.REQUIREMENTS, 0o644)), ("chown", (self.REQUIREMENTS, 0, 0)),
            ("write_text", (self.OPENCODE_CONFIG, config)),
            ("chmod", (self.OPENCODE_CONFIG, 0o644)), ("chown", (self.OPENCODE_CONFIG, 0, 0)),
            *(("run", (proof, False)) for proof in self.PROOFS),
        ])
        assert announcement is not None
        self.assertIn("The session fence is installed", announcement)
        self.assertIn(f"sudo rm {self.SETTINGS}", announcement)
        self.assertIn(f"sudo rm {self.REQUIREMENTS}", announcement)
        self.assertIn(f"sudo rm {self.OPENCODE_CONFIG}", announcement)
        self.assertEqual(announcement.count("sudo rm "), 3)
        self.assertIn("Each harness session must restart", announcement)

    def test_apply_raises_when_the_proof_fails_after_repairs(self) -> None:
        step = SessionHookStep()
        for index, proof in enumerate(self.PROOFS):
            with self.subTest(word=proof[1]):
                host = self.installed_host()
                ctx = context(host, no_site=True)
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
                host.files[self.ADAPTER] = self.stale_content(self.ADAPTER)
                _, payload, rule = _PROOF_CALLS[index]
                host.failing_tool = str(payload.get("tool_name", payload.get("tool")))
                host.failure = completed(proof)
                host.calls.clear()
                with self.assertRaises(StepFailure) as refused:
                    step.apply(ctx)
                self.assertIn(proof[1], refused.exception.detail)
                self.assertIn(rule, refused.exception.detail)
                self.assertIn("answered the call", refused.exception.detail)
                self.assertIn("re-run provision", refused.exception.fix)
                self.assertEqual(host.files[self.ADAPTER], self.ADAPTER_SOURCE)
                self.assertEqual(host.write_modes, [(self.ADAPTER, self.MODES[self.ADAPTER])])
                self.assertEqual(host.calls[-(index + 2):], [
                    ("chown", (self.ADAPTER, 0, 0)),
                    *(("run", (previous, False)) for previous in self.PROOFS[:index + 1]),
                ])

    def test_apply_repairs_only_the_drifting_file_then_converges(self) -> None:
        step = SessionHookStep()
        for path, mode in self.MODES.items():
            with self.subTest(path=path):
                host = self.installed_host()
                host.files[path] = self.stale_content(path)
                ctx = context(host, no_site=True)
                step.apply(ctx)
                self.assertEqual(host.write_modes, [(path, mode)])
                self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
                host.calls.clear()
                self.assertIsNone(step.apply(ctx))
                self.assertTrue(all(operation in {"read_text", "stat"} for operation, _ in host.calls))

    def test_runner_skips_the_session_hook_off_the_build_box(self) -> None:
        host = FakeHost(files={str(path): path.read_text(encoding="utf-8") for path in (LOCK, MODELS)})
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = run_provision(object(), host=host, lock_path=LOCK, steps=[SessionHookStep()])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("session-hook: skipped", stdout.getvalue())
        for path in self.MODES:
            self.assertNotIn(("read_text", path), host.calls)
        self.assertEqual(host.write_modes, [])


class AgeRecipientStepTests(unittest.TestCase):
    RECIPIENT = "age1" + "a" * 58
    IDENTITY = "AGE-SECRET-KEY-1" + "a" * 58

    def test_check_truth_table(self) -> None:
        step = AgeRecipientStep()
        missing = FakeHost()
        self.assertEqual(step.check(context(missing)).disposition, Disposition.DRIFT)

        valid = FakeHost(files={os.fspath(AGE_RECIPIENT_PATH): self.RECIPIENT + "\n"})
        result = step.check(context(valid))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(self.RECIPIENT, result.detail)

        malformed = FakeHost(
            files={os.fspath(AGE_RECIPIENT_PATH): "age1not-valid\n"}
        )
        result = step.check(context(malformed))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("every earlier tarball", result.fix)
        self.assertIn("office password manager", result.fix)

    def test_apply_runs_age_keygen_writes_only_recipient_and_returns_identity(self) -> None:
        command = ("age-keygen",)
        output = f"# public key: {self.RECIPIENT}\n{self.IDENTITY}\n"
        host = FakeHost(commands={command: completed(command, output)})

        announcement = AgeRecipientStep().apply(context(host))

        self.assertIsNotNone(announcement)
        match = AGE_IDENTITY_LINE.fullmatch(announcement or "")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group("value"), self.IDENTITY)
        self.assertIn(("run", (command, True)), host.calls)
        self.assertEqual(
            host.files[os.fspath(AGE_RECIPIENT_PATH)], self.RECIPIENT + "\n"
        )
        self.assertEqual(
            [key for key in host.files if key == os.fspath(AGE_RECIPIENT_PATH)],
            [os.fspath(AGE_RECIPIENT_PATH)],
        )

        host.calls.clear()
        self.assertIsNone(AgeRecipientStep().apply(context(host)))
        self.assertNotIn(("run", (command, True)), host.calls)

    def test_wrapper_refuses_to_generate_the_office_identity_before_the_key_tool(self) -> None:
        command = ("age-keygen",)
        output = f"# public key: {self.RECIPIENT}\n{self.IDENTITY}\n"
        host = FakeHost(commands={command: completed(command, output)})
        step = AgeRecipientStep()
        ctx = context(host)
        unchecked = step.check(ctx)
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            self.assertEqual(step.check(ctx), unchecked)
            with self.assertRaises(StepFailure) as raised:
                step.apply(ctx)
            self.assertIn(str(AGE_RECIPIENT_PATH), raised.exception.detail)
            self.assertIn(f"The box administrator must run gideon host provision --only {step.name}", raised.exception.fix)
            self.assertIn("office password manager", raised.exception.fix)
            self.assertNotIn(self.IDENTITY, raised.exception.detail + raised.exception.fix)
            self.assertNotIn(("run", (command, True)), host.calls)
            self.assertNotIn(os.fspath(AGE_RECIPIENT_PATH), host.files)
            self.assertEqual(host.write_modes, [])
        self.assertEqual(out.getvalue() + err.getvalue(), "")

        with patch.dict(os.environ):
            os.environ.pop(report.GIDEON_SESSION_WRAPPER, None)
            announcement = step.apply(ctx)
        self.assertIn(("run", (command, True)), host.calls)
        self.assertIn(self.IDENTITY, announcement or "")
        self.assertEqual(host.files[os.fspath(AGE_RECIPIENT_PATH)], self.RECIPIENT + "\n")
        host.calls.clear()
        with patch.dict(os.environ, {report.GIDEON_SESSION_WRAPPER: "1"}):
            self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)
            self.assertIsNone(step.apply(ctx))
        self.assertNotIn(("run", (command, True)), host.calls)


class AgeIdentityStepTests(unittest.TestCase):
    IDENTITY = "AGE-SECRET-KEY-1" + ("ACDEFGHJKLMNPQRSTUVWXYZ023456789" * 2)[:58]

    def test_check_truth_table_keeps_identity_content_private(self) -> None:
        step = AgeIdentityStep()
        missing = step.check(context(FakeHost()))
        self.assertEqual(missing.disposition, Disposition.DRIFT)
        self.assertEqual(missing.fix, "Run sudo python3 -m gideon host provision --only age-identity.")

        valid = FakeHost(
            files={os.fspath(AGE_IDENTITY_PATH): self.IDENTITY + "\n"},
            stats={os.fspath(AGE_IDENTITY_PATH): file_stat(AGE_IDENTITY_MODE, 0, 0)},
        )
        result = step.check(context(valid))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertNotIn(self.IDENTITY, result.detail)
        self.assertNotIn(self.IDENTITY, result.fix)

    def test_mode_or_owner_drift_is_repaired_without_keygen(self) -> None:
        for details in (
            file_stat(0o644, 0, 0),
            file_stat(AGE_IDENTITY_MODE, 1000, 1000),
        ):
            with self.subTest(details=details):
                host = FakeHost(
                    files={os.fspath(AGE_IDENTITY_PATH): self.IDENTITY + "\n"},
                    stats={os.fspath(AGE_IDENTITY_PATH): details},
                )
                result = AgeIdentityStep().check(context(host))
                self.assertEqual(result.disposition, Disposition.DRIFT)
                AgeIdentityStep().apply(context(host))
                self.assertIn(("chmod", (os.fspath(AGE_IDENTITY_PATH), AGE_IDENTITY_MODE)), host.calls)
                self.assertIn(("chown", (os.fspath(AGE_IDENTITY_PATH), 0, 0)), host.calls)
                self.assertNotIn(("run", (("age-keygen",), True)), host.calls)

    def test_malformed_content_is_unfixable_without_echoing_identity(self) -> None:
        result = AgeIdentityStep().check(
            context(
                FakeHost(
                    files={os.fspath(AGE_IDENTITY_PATH): "not-an-identity\n"},
                )
            )
        )
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertEqual(result.fix, age_identity_fix())
        self.assertNotIn("not-an-identity", result.detail)

    def test_missing_and_malformed_fixes_follow_the_invoked_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                command = "gideon" if installed else "sudo python3 -m gideon"
                missing = AgeIdentityStep().check(context(FakeHost()))
                malformed = AgeIdentityStep().check(
                    context(FakeHost(files={os.fspath(AGE_IDENTITY_PATH): "not-an-identity\n"}))
                )
                self.assertEqual(missing.disposition, Disposition.DRIFT)
                self.assertEqual(
                    missing.fix,
                    f"Run {command} host provision --only age-identity.",
                )
                self.assertEqual(malformed.disposition, Disposition.UNFIXABLE)
                self.assertEqual(
                    malformed.fix,
                    "Delete /etc/gideon/backup_age_identity, keeping no copy under /etc/gideon "
                    "(only that exact path is excluded from a backup set), and run "
                    f"{command} host provision --only age-identity to mint a new one; "
                    "every earlier set then opens on this box with the office identity alone.",
                )
                self.assertNotIn("not-an-identity", malformed.detail)
                if installed:
                    self.assertNotIn("python3 -m gideon", missing.fix + malformed.fix)

    def test_apply_mints_only_the_secret_line(self) -> None:
        command = ("age-keygen",)
        public = "age1" + "a" * 58
        host = FakeHost(
            commands={
                command: completed(command, f"# public key: {public}\n{self.IDENTITY}\n"),
            }
        )

        step: Step = AgeIdentityStep()
        announcement = step.apply(context(host))
        self.assertIsNone(announcement)
        self.assertIn(("run", (command, True)), host.calls)
        self.assertEqual(host.files[os.fspath(AGE_IDENTITY_PATH)], self.IDENTITY + "\n")
        self.assertEqual(host.write_modes, [(os.fspath(AGE_IDENTITY_PATH), AGE_IDENTITY_MODE)])
        self.assertIn(("chown", (os.fspath(AGE_IDENTITY_PATH), 0, 0)), host.calls)
        self.assertNotIn(f"# public key: {public}", host.files[os.fspath(AGE_IDENTITY_PATH)])

        host.calls.clear()
        announcement = step.apply(context(host))
        self.assertIsNone(announcement)
        self.assertNotIn(("run", (command, True)), host.calls)


class SecretsStepTests(unittest.TestCase):
    def test_missing_service_group_fix_follows_the_invoked_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        paths = ("/etc/gideon", "/etc/gideon/tls", "/etc/gideon/rendered", "/etc/gideon/secrets")
        stats = {path: directory_stat(0o755) for path in paths[:-1]}
        stats[paths[-1]] = directory_stat(0o700)
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                host = FakeHost(stats=stats)
                result = SecretsDirsStep().check(context(host))
                command = "gideon" if installed else "sudo python3 -m gideon"
                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertEqual(result.detail, "the gideon service group is missing or invalid")
                self.assertEqual(
                    result.fix,
                    f"Run {command} host provision --only service-user, then re-run provision.",
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", result.fix)

    def test_secrets_dirs_requires_service_user_and_reports_group_drift(self) -> None:
        self.assertEqual(SecretsDirsStep.requires, ("service-user",))
        directory_paths = ("/etc/gideon", "/etc/gideon/tls", "/etc/gideon/rendered", "/etc/gideon/secrets")
        stats = {path: directory_stat(0o755) for path in directory_paths[:-1]}
        stats[directory_paths[-1]] = directory_stat(0o700)
        stats["/etc/gideon/secrets/supplied"] = file_stat(0o440, 0, 7)
        host = FakeHost(
            files={"/etc/gideon/secrets/supplied": "secret\n"},
            stats=stats,
            commands={("getent", "group", "gideon"): completed(("getent", "group", "gideon"), "gideon:x:4242:\n")},
        )
        result = SecretsDirsStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("ownership", result.detail)

    def test_secrets_dirs_normalizes_directory_and_file_modes(self) -> None:
        directory_paths = ("/etc/gideon", "/etc/gideon/tls", "/etc/gideon/rendered", "/etc/gideon/secrets")
        stats = {path: directory_stat(0o755) for path in directory_paths[:-1]}
        stats[directory_paths[-1]] = directory_stat(0o755)
        files = {"/etc/gideon/secrets/example": "secret\n"}
        stats["/etc/gideon/secrets/example"] = file_stat(0o644)
        group = ("getent", "group", "gideon")
        host = FakeHost(
            files=files,
            stats=stats,
            commands={group: completed(group, "gideon:x:4242:\n")},
        )
        step = SecretsDirsStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertIn(("chmod", ("/etc/gideon/secrets", 0o700)), host.calls)
        self.assertIn(("chmod", ("/etc/gideon/secrets/example", 0o440)), host.calls)
        self.assertIn(("chown", ("/etc/gideon/secrets/example", 0, 4242)), host.calls)

    def test_secrets_dirs_exempts_backup_keypair_but_converges_supplied_secret_group(self) -> None:
        directory_paths = ("/etc/gideon", "/etc/gideon/tls", "/etc/gideon/rendered", "/etc/gideon/secrets")
        stats = {path: directory_stat(0o755) for path in directory_paths[:-1]}
        stats[directory_paths[-1]] = directory_stat(0o700)
        files = {
            "/etc/gideon/secrets/backup_ssh_key": "private\n",
            "/etc/gideon/secrets/backup_ssh_key.pub": "public\n",
            "/etc/gideon/secrets/supplied": "secret\n",
        }
        stats.update(
            {
                "/etc/gideon/secrets/backup_ssh_key": file_stat(0o400, 998, 998),
                "/etc/gideon/secrets/backup_ssh_key.pub": file_stat(0o440, 998, 998),
                "/etc/gideon/secrets/supplied": file_stat(0o440, 0, 4242),
            }
        )
        group = ("getent", "group", "gideon")
        host = FakeHost(
            files=files,
            stats=stats,
            commands={group: completed(group, "gideon:x:4242:\n")},
        )
        self.assertEqual(SecretsDirsStep().check(context(host)).disposition, Disposition.CONVERGED)

    def test_backup_keypair_public_line_is_reported_when_converged_and_drifted(self) -> None:
        passwd = ("getent", "passwd", "gideon")
        public = "ssh-ed25519 AAAATEST gideon-backup"
        files = {
            "/etc/gideon/secrets/backup_ssh_key": "private",
            "/etc/gideon/secrets/backup_ssh_key.pub": public + "\n",
        }
        stats = {
            "/etc/gideon/secrets/backup_ssh_key": file_stat(0o400),
            "/etc/gideon/secrets/backup_ssh_key.pub": file_stat(0o440),
        }
        host = FakeHost(
            files=files,
            stats=stats,
            commands={passwd: completed(passwd, "gideon:x:998:998::/nonexistent:/usr/sbin/nologin\n")},
        )
        step = BackupKeypairStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.CONVERGED)
        self.assertIn(public, result.detail)

        host.stats["/etc/gideon/secrets/backup_ssh_key"] = file_stat(0o644)
        drifted = step.check(context(host))
        self.assertEqual(drifted.disposition, Disposition.DRIFT)
        self.assertIn(public, drifted.detail)

    def test_backup_keypair_apply_generates_and_owns_both_halves(self) -> None:
        passwd = ("getent", "passwd", "gideon")
        generate = (
            "ssh-keygen", "-t", "ed25519", "-N", "", "-C", "gideon-backup",
            "-f", "/etc/gideon/secrets/backup_ssh_key",
        )
        host = FakeHost(
            commands={
                generate: completed(generate),
                passwd: completed(passwd, "gideon:x:998:998::/nonexistent:/usr/sbin/nologin\n"),
            }
        )
        BackupKeypairStep().apply(context(host))
        self.assertIn(("run", (generate, True)), host.calls)
        self.assertIn(("chmod", ("/etc/gideon/secrets/backup_ssh_key", 0o400)), host.calls)
        self.assertIn(("chown", ("/etc/gideon/secrets/backup_ssh_key.pub", 998, 998)), host.calls)


def acceptance_image() -> str:
    """The KVM step's local image path: the lock URL's basename, never typed."""
    return str(acceptance_image_path(HOST_LOCK))


def kvm_commands() -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    image = acceptance_image()
    commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
        ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", package): completed(
            ("dpkg-query", "-W"), "install ok installed 1\\n"
        )
        for package in (
            "qemu-system-x86",
            "libvirt-daemon-system",
            "guestfs-tools",
            "libguestfs-tools",
            "cloud-image-utils",
        )
    }
    commands.update({
        ("systemctl", "is-enabled", "libvirtd"): completed(("systemctl", "is-enabled", "libvirtd"), "enabled\n"),
        ("systemctl", "is-active", "libvirtd"): completed(("systemctl", "is-active", "libvirtd"), "active\n"),
        ("virsh", "net-info", "default"): completed(("virsh", "net-info", "default"), "Name: default\nActive: yes\nAutostart: yes\n"),
        ("sha256sum", image): completed(("sha256sum", image), "0" * 64 + "  " + image + "\n"),
    })
    commands.update(dict(apt_command_results((
        "qemu-system-x86", "libvirt-daemon-system", "guestfs-tools",
        "libguestfs-tools", "cloud-image-utils",
    ))))
    return commands


RUNNER_DOCKER_GID = 999
RUNNER_PASSWD_QUERY = ("getent", "passwd", "gh-runner")
RUNNER_GROUP_QUERY = ("getent", "group", "docker")
RUNNER_UNIT = "actions.runner.TNMD-FDO.gideon.service"
RUNNER_CHECKS_UNIT = "actions.runner.TNMD-FDO.gideon-checks.service"
RUNNER_PGREP = ("pgrep", "-u", "gh-runner", "-f", r"^/opt/gh\-runner/bin/Runner\.Worker( |$)")
RUNNER_CHECKS_PGREP = ("pgrep", "-u", "gh-runner", "-f", r"^/opt/gh\-runner\-checks/bin/Runner\.Worker( |$)")
RUNNER_FIXTURES = ROOT / "tests/fixtures/host/gh-runner"


def runner_settings_fixture(which: bool | str) -> str:
    """A recorded .runner file, decoded so the runner's byte-order mark stays in the text."""

    name = "runner-updates-off.json" if which == "off" else "runner-updates-on.json"
    return (RUNNER_FIXTURES / name).read_bytes().decode("utf-8")


RUNNER_AS_USER = ("runuser", "-u", "gh-runner", "--")
RUNNER_REMOVE_ARGV = (*RUNNER_AS_USER, "./config.sh", "remove", "--local")
RUNNER_TAR = (*RUNNER_AS_USER, "tar", "-xzf")
RUNNER_COPY = (*RUNNER_AS_USER, "cp", "--", "bin/runsvc.sh", "runsvc.sh")
RUNNER_RELEASE_WRAPPER = "example release wrapper\n"
RUNNER_TOUCH = (*RUNNER_AS_USER, "touch", "--", _RUNNER_EXTRACT_PENDING)
RUNNER_CLEAR = (*RUNNER_AS_USER, "rm", "-f", "--", _RUNNER_EXTRACT_PENDING)
RUNNER_CHMOD = (*RUNNER_AS_USER, "chmod", "0755", "--", "runsvc.sh")
RUNNER_REMOVE_WRAPPER = (*RUNNER_AS_USER, "rm", "-f", "--", "runsvc.sh")
RUNNER_RELOAD = ("systemctl", "daemon-reload")
RUNNER_UNIT_ACTIONS = {("systemctl", verb) for verb in ("stop", "disable", "enable", "start")}
RUNNER_SUDOERS = "/etc/sudoers.d/gideon-acceptance"
RUNNER_SUDOERS_CANDIDATE = "/etc/sudoers.d/gideon-acceptance.candidate"
RUNNER_SUDOERS_TEXT = (
    "gh-runner ALL=(root) NOPASSWD: /usr/local/sbin/gideon-ci-smoke\n"
    "gh-runner ALL=(root) NOPASSWD: /usr/local/sbin/gideon-mask\n"
)
RUNNER_VENV_QUERY = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "python3-venv")
RUNNER_VENV_INSTALL = ("apt-get", "install", "-y", "python3-venv")
RUNNER_CONFIG_ARGV = (
    *RUNNER_AS_USER, "./config.sh", "--unattended", "--replace",
    "--disableupdate", "--url", "https://github.com/TNMD-FDO", "--name", "gideon", "--labels",
    "self-hosted,linux,x64,gpu,dl385-gen11",
)
RUNNER_CHECKS_CONFIG_ARGV = (
    *RUNNER_AS_USER, "./config.sh", "--unattended", "--replace",
    "--disableupdate", "--url", "https://github.com/TNMD-FDO", "--name", "gideon-checks", "--labels",
    "self-hosted,linux,x64,checks",
)


def runner_manifest(version: str) -> str:
    return json.dumps({"targets": {"runner": {f"Runner.Listener/{version}": {}}}})


class RunnerFakeHost(FakeHost):
    """Model the two system units and guard root access to the runner account's files."""

    def __init__(
        self, *, files: Mapping[str, str], stats: Mapping[str, os.stat_result],
        commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]],
        fresh_account: bool = False, docker_member: bool = False,
    ) -> None:
        # The daemon cases own the state model for user files and the user bus.
        # Import here because that fake builds on the FakeHost in this module.
        from test_runner_daemon import ACCOUNT, DaemonHost

        super().__init__(files=files, stats=stats, commands=commands)
        self.account = ACCOUNT
        self.daemon = DaemonHost(fresh=fresh_account)
        self.files.update(self.daemon.files)
        self.stats.update(self.daemon.stats)
        self.daemon.files = self.files
        self.daemon.stats = self.stats
        self.daemon.runs = self.runs
        self.daemon.calls = self.calls
        self.manager = f"user@{ACCOUNT.uid}.service"
        self.pids = {RUNNER_UNIT: 501, RUNNER_CHECKS_UNIT: 502, self.manager: 503}
        self.manager_pending = False
        self.manager_delay = 0
        self.manager_request_time = 0.0
        self.manager_request_stall = False
        self.manager_stall = False
        self.manager_new_has_group = False
        for pid in self.pids.values():
            self.files[f"/proc/{pid}/status"] = f"Groups:\t{ACCOUNT.gid}\n"
        self.passwd = f"gh-runner:x:{ACCOUNT.uid}:{ACCOUNT.gid}::{ACCOUNT.home}:{ACCOUNT.shell}\n"
        self.commands[RUNNER_PASSWD_QUERY] = subprocess.CompletedProcess(
            RUNNER_PASSWD_QUERY, 2 if fresh_account else 0, "" if fresh_account else self.passwd, "",
        )
        self.set_docker_membership(docker_member)
        for command in (("gpasswd", "-d", "gh-runner", "docker"), ("systemctl", "--no-block", "restart", self.manager)):
            self.commands[command] = completed(command)
        useradd = ("useradd", "--system", "--create-home", "--home-dir", ACCOUNT.home, "--shell", ACCOUNT.shell, "gh-runner")
        self.commands[useradd] = completed(useradd)
        self.commands[RUNNER_RELOAD] = completed(RUNNER_RELOAD)
        for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT):
            self.set_reload_owed(unit, False)
            for action in ("stop", "start", "enable", "disable"):
                unit_command = ("systemctl", action, unit)
                self.commands[unit_command] = completed(unit_command)

    def install_unit(self, unit: str) -> None:
        path = f"/etc/systemd/system/{unit}"
        self.files[path] = (RUNNER_FIXTURES / unit).read_text(encoding="utf-8")
        self.stats[path] = file_stat(0o644, 0, 0)

    def set_docker_membership(self, member: bool) -> None:
        self.commands[RUNNER_GROUP_QUERY] = completed(
            RUNNER_GROUP_QUERY, f"docker:x:{RUNNER_DOCKER_GID}:{'gh-runner' if member else ''}\n"
        )

    def hold_docker_group(self, unit: str) -> None:
        self.files[f"/proc/{self.pids[unit]}/status"] = f"Groups:\t{self.account.gid} {RUNNER_DOCKER_GID}\n"

    def set_reload_owed(self, unit: str, owed: bool) -> None:
        query = ("systemctl", "show", "-p", "NeedDaemonReload", "--value", unit)
        self.commands[query] = completed(query, "yes\n" if owed else "no\n")

    @staticmethod
    def _guard(path: PathLike, operation: str) -> None:
        """Root may create and hand over the folder. Below it only named reads are allowed."""

        target = Path(os.path.abspath(path))
        # This checkout stands in for the release root, INSTALL_HOME, though on CI it sits in a runner's folder.
        if target.is_relative_to(ROOT):
            return
        for instance in RUNNER_INSTANCES:
            if not target.is_relative_to(instance.directory):
                continue
            name = str(target.relative_to(instance.directory))
            if name == "." and operation in {"mkdir", "chown", "lstat", "listdir"}:
                return
            if operation == "read_text" and name in (
                ".runner", ".runner_migrated", "bin/Runner.Listener.deps.json", "runsvc.sh", "bin/runsvc.sh",
            ):
                return
            if operation == "exists" and (
                target == instance.archive(HOST_LOCK.gh_runner.version)
                or name in ("config.sh", "bin/runsvc.sh", "bin/Runner.Listener.deps.json", ".runner", ".runner_migrated",
                            _RUNNER_EXTRACT_PENDING)
            ):
                return
            if operation == "lstat" and name == "runsvc.sh":
                return
            raise AssertionError(f"unexpected root {operation} on {target}")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        self._guard(path, "read_text")
        return super().read_text(path, encoding=encoding)

    def exists(self, path: PathLike) -> bool:
        self._guard(path, "exists")
        if os.fspath(path) in (f"/run/user/{self.account.uid}", "/var/lib/systemd/linger/gh-runner"):
            return self.daemon.exists(path)
        return super().exists(path)

    def listdir(self, path: PathLike) -> list[str]:
        self._guard(path, "listdir")
        return super().listdir(path)

    def stat(self, path: PathLike) -> os.stat_result:
        self._guard(path, "stat")
        return super().stat(path)

    def lstat(self, path: PathLike) -> os.stat_result:
        self._guard(path, "lstat")
        if os.fspath(path) == runnerdaemon.STORE_DIRECTORY:
            return self.daemon.lstat(path)
        key = os.fspath(path)
        self.calls.append(("lstat", key))
        if key not in self.stats:
            raise FileNotFoundError(key)
        return self.stats[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        self._guard(path, "write_text")
        key = os.fspath(path)
        for instance in RUNNER_INSTANCES:
            if key != str(instance.unit_file):
                continue
            if key not in self.files:
                self.set_service_enabled(instance.unit, False)
                self.set_service_active(instance.unit, False)
            elif self.files[key] != text:
                # An unreferenced inactive unit is read afresh from disk.
                held = any(
                    self.commands[("systemctl", query, instance.unit)].returncode == 0
                    for query in ("is-active", "is-enabled")
                )
                if held:
                    self.set_reload_owed(instance.unit, True)
        super().write_text(path, text, encoding=encoding, mode=mode)
        self.stats[key] = file_stat(mode, 0, 0)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        self._guard(path, "unlink")
        super().unlink(path, missing_ok=missing_ok)
        self.stats.pop(os.fspath(path), None)

    def rename(self, source: PathLike, destination: PathLike) -> None:
        self._guard(source, "rename")
        self._guard(destination, "rename")
        raise AssertionError("unexpected rename")

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        self._guard(path, "mkdir")
        if os.fspath(path) == runnerdaemon.STORE_DIRECTORY:
            self.daemon.mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
        else:
            super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
            self.stats[os.fspath(path)] = directory_stat(mode)

    def chmod(self, path: PathLike, mode: int) -> None:
        self._guard(path, "chmod")
        super().chmod(path, mode)
        current = self.stats[os.fspath(path)]
        self.stats[os.fspath(path)] = file_stat(mode, current.st_uid, current.st_gid)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self._guard(path, "chown")
        if os.fspath(path) == runnerdaemon.STORE_DIRECTORY:
            self.daemon.chown(path, uid, gid)
        else:
            super().chown(path, uid, gid)
            mode = self.stats[os.fspath(path)].st_mode
            make_stat = directory_stat if stat.S_ISDIR(mode) else file_stat
            self.stats[os.fspath(path)] = make_stat(stat.S_IMODE(mode), uid, gid)

    def _show_process(self, unit: str) -> str:
        if unit == self.manager:
            if self.manager_pending and not self.manager_stall:
                if self.manager_delay:
                    self.manager_delay -= 1
                else:
                    self.manager_pending = False
                    self.pids[unit] += 1000
                    self.files[f"/proc/{self.pids[unit]}/status"] = f"Groups:\t{self.account.gid}\n"
                    if self.manager_new_has_group:
                        self.hold_docker_group(unit)
                    self.daemon.pending = True
            active = self.daemon.runtime
        else:
            active = self.commands[("systemctl", "is-active", unit)].returncode == 0
        return f"ActiveState={'active' if active else 'inactive'}\nMainPID={self.pids[unit] if active else 0}\n"

    def set_service_active(self, unit: str, active: bool) -> None:
        command = ("systemctl", "is-active", unit)
        answer = "active\n" if active else "inactive\n"
        self.commands[command] = subprocess.CompletedProcess(command, 0 if active else 3, answer, "")
        if active:
            self.pids[unit] += 1000
            self.files[f"/proc/{self.pids[unit]}/status"] = f"Groups:\t{self.account.gid}\n"

    def set_service_enabled(self, unit: str, enabled: bool) -> None:
        command = ("systemctl", "is-enabled", unit)
        answer = "enabled\n" if enabled else "disabled\n"
        self.commands[command] = subprocess.CompletedProcess(command, 0 if enabled else 1, answer, "")

    def _account_command(self, command: tuple[str, ...], directory: Path) -> None:
        """Apply successful runuser commands directly to the account's files."""

        def put(name: str, text: str, mode: int = 0o644) -> None:
            key = str(directory / name)
            self.files[key] = text
            self.stats[key] = file_stat(mode, self.account.uid, self.account.gid)

        argv = command[len(RUNNER_AS_USER):]
        match argv:
            case ("touch", "--", name):
                if str(directory / name) not in self.files:
                    put(name, "")
            case ("tar", "-xzf", archive):
                assert Path(archive).parent == directory and archive in self.files
                put("config.sh", "#!/bin/sh\n", 0o755)
                put("bin/runsvc.sh", RUNNER_RELEASE_WRAPPER, 0o755)
                put("bin/Runner.Listener.deps.json", runner_manifest(HOST_LOCK.gh_runner.version))
            case ("rm", "-f", "--", *names):
                for name in names:
                    key = str(directory / name)
                    self.files.pop(key, None)
                    self.stats.pop(key, None)
            case ("cp", "--", "bin/runsvc.sh", "runsvc.sh"):
                source = str(directory / "bin/runsvc.sh")
                previous = self.stats.get(str(directory / "runsvc.sh"), self.stats[source])
                put("runsvc.sh", self.files[source], stat.S_IMODE(previous.st_mode))
            case ("chmod", "0755", "--", "runsvc.sh"):
                put("runsvc.sh", self.files[str(directory / "runsvc.sh")], 0o755)
            case ("wget", *_, "-qO", output, _):
                assert Path(output).parent == directory
                put(Path(output).name, "archive")
                query = ("sha256sum", output)
                self.commands[query] = completed(query, f"{HOST_LOCK.gh_runner.sha256}  {output}\n")
            case ("./config.sh", "remove", "--local"):
                for name in (".runner", ".runner_migrated"):
                    self.files.pop(str(directory / name), None)
                    self.stats.pop(str(directory / name), None)
            case ("./config.sh", "--unattended", *_):
                put(".runner", runner_settings_fixture("off"), 0o600)
            case _:
                raise AssertionError(f"unexpected runner command: {argv}")

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        from test_runner_daemon import MANAGER, PACKAGES

        command = tuple(argv)
        # A command naming no cwd runs where the installed wrapper entered, INSTALL_HOME.
        # The test process's own cwd, on CI the checks runner's checkout, is never root's.
        directory = Path(os.path.abspath(cwd)) if cwd is not None else INSTALL_HOME
        as_runner = command[:len(RUNNER_AS_USER)] == RUNNER_AS_USER
        if not as_runner:
            self._guard(directory, "cwd")
            self._guard(directory / command[0], "program")
            if "/" in command[0] and not os.path.isabs(command[0]):
                raise AssertionError(f"relative root program: {command[0]}")
            checksums = {
                ("sha256sum", str(instance.archive(HOST_LOCK.gh_runner.version))) for instance in RUNNER_INSTANCES
            }
            if command not in checksums and command not in (RUNNER_PGREP, RUNNER_CHECKS_PGREP):
                for arg in command[1:]:
                    self._guard(directory / arg, "command")
                    if "=" in arg:
                        self._guard(directory / arg.partition("=")[-1], "command")
        daemon_command = (
            command[:len(MANAGER)] == MANAGER
            # Only the per-user daemon supplies its runtime directory without an instance cwd.
            or (as_runner and cwd is None and env is not None and "XDG_RUNTIME_DIR" in env)
            or (command[0] == "dpkg-query" and command[-1] in PACKAGES)
            or (command[0] == "apt-get" and self.daemon.packages != PACKAGES)
            or command[0] in ("loginctl", "usermod")
        )
        if daemon_command:
            self.calls.append(("run", (command, check)))
            return self.daemon.run(argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough)
        if as_runner:
            if cwd is None or directory not in {instance.directory for instance in RUNNER_INSTANCES}:
                raise AssertionError(f"unexpected runner cwd: {cwd}")
            if command not in (RUNNER_CONFIG_ARGV, RUNNER_CHECKS_CONFIG_ARGV):
                self.commands.setdefault(command, completed(command))
        elif (
            command[:2] in (("systemctl", "is-active"), ("systemctl", "is-enabled"))
            and command[-1] in (RUNNER_UNIT, RUNNER_CHECKS_UNIT)
            and f"/etc/systemd/system/{command[-1]}" not in self.files
        ):
            self.commands[command] = subprocess.CompletedProcess(command, 4, "not-found\n", "")
        if command[:4] == ("systemctl", "show", "-p", "ActiveState,MainPID"):
            self.daemon.timeouts.append((command, timeout))
            self.commands[command] = completed(command, self._show_process(command[-1]))
        result = super().run(argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout)
        if result.returncode != 0:
            return result
        if as_runner:
            self._account_command(command, directory)
        elif command[0] == "useradd":
            self.commands[RUNNER_PASSWD_QUERY] = completed(RUNNER_PASSWD_QUERY, self.passwd)
        elif command == ("gpasswd", "-d", "gh-runner", "docker"):
            self.set_docker_membership(False)
        elif command == ("systemctl", "--no-block", "restart", self.manager):
            self.daemon.timeouts.append((command, timeout))
            if self.manager_request_stall:
                assert timeout is not None
                self.daemon.clock.sleep(timeout)
                raise subprocess.TimeoutExpired(command, timeout)
            self.daemon.clock.sleep(self.manager_request_time)
            self.manager_pending = True
        elif command[:2] in (("systemctl", "start"), ("systemctl", "stop")):
            self.set_service_active(command[-1], command[1] == "start")
        elif command[:2] in (("systemctl", "enable"), ("systemctl", "disable")):
            self.set_service_enabled(command[-1], command[1] == "enable")
        elif command == RUNNER_RELOAD:
            for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT):
                self.set_reload_owed(unit, False)
        elif command == ("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS):
            self.files[RUNNER_SUDOERS] = self.files.pop(RUNNER_SUDOERS_CANDIDATE)
            self.stats[RUNNER_SUDOERS] = file_stat(0o440, 0, 0)
        elif command == RUNNER_VENV_INSTALL:
            self.commands[RUNNER_VENV_QUERY] = completed(
                RUNNER_VENV_QUERY, "install ok installed 1\n"
            )
        return result


class ServiceStepTests(unittest.TestCase):
    def test_kvm_check_names_missing_acceptance_package(self) -> None:
        commands = kvm_commands()
        missing = ("dpkg-query", "-W", "-f=${Status} ${Version}\\n", "guestfs-tools")
        del commands[missing]

        result = KvmStep().check(context(FakeHost(files={acceptance_image(): "image"}, commands=commands)))

        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("guestfs-tools", result.detail)

    def test_kvm_checksum_mismatch_unlinks_and_redownloads(self) -> None:
        image = acceptance_image()
        commands = kvm_commands()
        commands[("sha256sum", image)] = completed(("sha256sum", image), "f" * 64 + "  " + image + "\n")
        host = FakeHost(files={image: "bad"}, commands=commands)
        digest = HOST_LOCK.acceptance_vm_image.sha256
        step = KvmStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)

        commands[("sha256sum", image)] = completed(("sha256sum", image), digest + "  " + image + "\n")
        download = ("wget", "-qO", image, HOST_LOCK.acceptance_vm_image.url)
        commands[download] = completed(download)
        commands[("systemctl", "enable", "--now", "libvirtd")] = completed(("systemctl", "enable", "--now", "libvirtd"))
        del host.files[image]
        host.commands = commands
        step.apply(context(host))
        self.assertIn(("unlink", image), host.calls)
        self.assertIn(("run", (download, True)), host.calls)

    def test_registry_unit_change_restarts_and_adds_its_own_ufw_tag(self) -> None:
        unit = "/etc/systemd/system/gideon-registry.service"
        pull = ("docker", "pull", HOST_LOCK.registry_image)
        ufw_status = ("ufw", "status", "numbered")
        ufw_add = ("ufw", "allow", "proto", "tcp", "from", "192.168.122.0/24", "to", "any", "port", "5000", "comment", "gideon-registry")
        daemon_reload = ("systemctl", "daemon-reload")
        restart = ("systemctl", "restart", "gideon-registry")
        enable = ("systemctl", "enable", "--now", "gideon-registry")
        commands = {
            pull: completed(pull),
            ufw_status: completed(ufw_status, "Status: active\n"),
            ufw_add: completed(ufw_add),
            daemon_reload: completed(daemon_reload),
            restart: completed(restart),
            enable: completed(enable),
        }
        host = FakeHost(files={unit: "old unit\n"}, commands=commands)
        RegistryStep().apply(context(host))
        self.assertIn("--name gideon-registry", host.files[unit])
        self.assertIn(("run", (ufw_add, True)), host.calls)
        self.assertIn(("run", (daemon_reload, True)), host.calls)
        self.assertIn(("run", (restart, True)), host.calls)
        self.assertNotIn("gideon-provision", ufw_add)

    def _runner_host(
        self,
        *,
        registered: bool | str = False,
        runner_migrated: bool | str = False,
        token: bool = False,
        busy: bool = False,
        installed_version: str | None = None,
        service: bool = False,
        service_enabled: bool = True,
        service_active: bool = True,
        manifest: bool = True,
        checks_registered: bool | str = "off",
        checks_service: bool = True,
        checks_installed_version: str | None = None,
        checks_service_enabled: bool = True,
        checks_service_active: bool = True,
        checks_busy: bool = False,
        fresh_account: bool = False,
        docker_member: bool = False,
    ) -> RunnerFakeHost:
        from test_runner_daemon import ACCOUNT

        files: dict[str, str] = {}
        if token:
            files["/etc/gideon/secrets/gh_runner_token"] = "token\n"
        files[RUNNER_SUDOERS] = RUNNER_SUDOERS_TEXT
        files[str(MASK_WRAPPER_PATH)] = mask_wrapper_text()
        files[str(SMOKE_WRAPPER_PATH)] = smoke_wrapper_text()
        commands: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
            RUNNER_VENV_QUERY: completed(RUNNER_VENV_QUERY, "install ok installed 1\n"),
            ("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE): completed(
                ("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE)
            ),
            ("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS): completed(
                ("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS)
            ),
        }
        commands.update(dict(apt_command_results(["python3-venv"])))
        stats = {
            RUNNER_SUDOERS: file_stat(0o440, 0, 0),
            str(MASK_WRAPPER_PATH): file_stat(0o755, 0, 0),
            str(SMOKE_WRAPPER_PATH): file_stat(0o755, 0, 0),
        }
        instances = (
            ("/opt/gh-runner", RUNNER_PGREP, RUNNER_CONFIG_ARGV, registered, runner_migrated,
             installed_version, busy, manifest),
            ("/opt/gh-runner-checks", RUNNER_CHECKS_PGREP, RUNNER_CHECKS_CONFIG_ARGV, checks_registered, False,
             checks_installed_version, checks_busy, True),
        )
        for directory, pgrep, config, registration, migrated, version, is_busy, has_manifest in instances:
            image = f"{directory}/actions-runner-linux-x64-{HOST_LOCK.gh_runner.version}.tar.gz"
            files[image] = "archive"
            files[f"{directory}/config.sh"] = "#!/bin/sh\n"
            if registration:
                files[f"{directory}/.runner"] = runner_settings_fixture(registration)
            if migrated:
                files[f"{directory}/.runner_migrated"] = runner_settings_fixture(
                    registration if migrated is True else migrated
                )
            if has_manifest:
                files[f"{directory}/bin/Runner.Listener.deps.json"] = runner_manifest(version or HOST_LOCK.gh_runner.version)
            files[f"{directory}/bin/runsvc.sh"] = RUNNER_RELEASE_WRAPPER
            stats[f"{directory}/bin/runsvc.sh"] = file_stat(0o755, ACCOUNT.uid, ACCOUNT.gid)
            stats[directory] = directory_stat(0o755, ACCOUNT.uid, ACCOUNT.gid)
            commands[("sha256sum", image)] = completed(
                ("sha256sum", image), HOST_LOCK.gh_runner.sha256 + "  " + image + "\n"
            )
            commands[pgrep] = subprocess.CompletedProcess(list(pgrep), 0 if is_busy else 1, "", "")
            commands[config] = completed(config)
        host = RunnerFakeHost(
            files=files, stats=stats, commands=commands, fresh_account=fresh_account, docker_member=docker_member,
        )
        for instance, present, enabled, active in (
            (RUNNER_INSTANCES[0], service, service_enabled, service_active),
            (RUNNER_INSTANCES[1], checks_service, checks_service_enabled, checks_service_active),
        ):
            unit = instance.unit
            directory = str(instance.directory)
            if present:
                host.install_unit(unit)
                host.files[f"{directory}/runsvc.sh"] = host.files[f"{directory}/bin/runsvc.sh"]
                host.stats[f"{directory}/runsvc.sh"] = file_stat(0o755, ACCOUNT.uid, ACCOUNT.gid)
            host.set_service_enabled(unit, present and enabled)
            host.set_service_active(unit, present and active)
        return host

    def test_runner_daemon_findings_join_the_step(self) -> None:
        host = self._runner_host(registered="off", service=True)
        host.daemon.info["Driver"] = "native"
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("answer: docker.service docker info differs in Driver", result.detail)
        self.assertIn("journalctl --user", result.fix)

    def test_docker_group_membership_is_drift_and_removed_without_manager_restart(self) -> None:
        host = self._runner_host(registered="off", service=True, docker_member=True)
        step = GhRunnerStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("gh-runner is in the docker group", result.detail)
        self.assertIn("provision to remove gh-runner", result.fix)
        step.apply(context(host))
        commands = [command for command, _, _ in host.runs]
        removal = ("gpasswd", "-d", "gh-runner", "docker")
        self.assertEqual(commands.count(removal), 1)
        self.assertNotIn(("systemctl", "--no-block", "restart", host.manager), commands)
        for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT):
            self.assertLess(commands.index(("systemctl", "stop", unit)), commands.index(removal))
            self.assertLess(commands.index(removal), commands.index(("systemctl", "start", unit)))
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_stale_runner_process_without_membership_cycles_both_instances(self) -> None:
        host = self._runner_host(registered="off", service=True)
        host.hold_docker_group(RUNNER_CHECKS_UNIT)
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        commands = [command for command, _, _ in host.runs]
        self.assertNotIn(("systemctl", "--no-block", "restart", host.manager), commands)
        self.assertFalse(any(
            command[0] == "gpasswd" or command[:2] in (("systemctl", "enable"), ("systemctl", "disable"))
            for command in commands
        ))
        stops = [("systemctl", "stop", unit) for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT)]
        starts = [("systemctl", "start", unit) for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT)]
        self.assertEqual([command for command in commands if command in (*stops, *starts)], stops + starts)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_unit_running_without_its_marker_is_stopped_before_group_removal(self) -> None:
        host = self._runner_host(registered="off", service=True, docker_member=True)
        self.assertNotIn(str(RUNNER_INSTANCES[1].directory / ".service"), host.files)
        host.hold_docker_group(RUNNER_CHECKS_UNIT)
        step = GhRunnerStep()
        result = step.check(context(host))
        self.assertIn(f"{RUNNER_CHECKS_UNIT} main process holds the docker group", result.detail)
        step.apply(context(host))
        commands = [command for command, _, _ in host.runs]
        removal = ("gpasswd", "-d", "gh-runner", "docker")
        self.assertLess(commands.index(("systemctl", "stop", RUNNER_CHECKS_UNIT)), commands.index(removal))
        self.assertLess(commands.index(removal), commands.index(("systemctl", "start", RUNNER_CHECKS_UNIT)))

    def test_cutover_stops_every_running_unit_and_restarts_only_ready_units(self) -> None:
        for fault in ("missing", "foreign", "disabled", "reload", "pending"):
            with self.subTest(fault=fault):
                host = self._runner_host(registered="off", service=True, docker_member=True)
                host.hold_docker_group(RUNNER_CHECKS_UNIT)
                path = str(RUNNER_INSTANCES[1].unit_file)
                if fault == "missing":
                    host.files.pop(path)
                    host.stats.pop(path)
                elif fault == "foreign":
                    host.files[path] = "example unit"
                elif fault == "disabled":
                    host.set_service_enabled(RUNNER_CHECKS_UNIT, False)
                elif fault == "reload":
                    host.set_reload_owed(RUNNER_CHECKS_UNIT, True)
                else:
                    host.files[str(RUNNER_INSTANCES[1].directory / _RUNNER_EXTRACT_PENDING)] = ""
                step = GhRunnerStep()
                result = step.check(context(host))
                self.assertIn(f"{RUNNER_CHECKS_UNIT} main process holds the docker group", result.detail)
                step.apply(context(host))
                commands = [command for command, _, _ in host.runs]
                removal = ("gpasswd", "-d", "gh-runner", "docker")
                self.assertLess(commands.index(("systemctl", "stop", RUNNER_CHECKS_UNIT)), commands.index(removal))
                self.assertLess(commands.index(removal), commands.index(("systemctl", "start", RUNNER_UNIT)))
                # The checks unit can start only in its own apply, after its repair.
                checks_start = ("systemctl", "start", RUNNER_CHECKS_UNIT)
                repair: tuple[str, ...] = RUNNER_RELOAD
                if fault == "disabled":
                    repair = ("systemctl", "enable", RUNNER_CHECKS_UNIT)
                elif fault == "pending":
                    repair = RUNNER_CLEAR
                    extract = (*RUNNER_TAR, str(RUNNER_INSTANCES[1].archive(HOST_LOCK.gh_runner.version)))
                    self.assertLess(commands.index(RUNNER_TOUCH), commands.index(extract))
                    self.assertLess(commands.index(extract), commands.index(repair))
                self.assertNotIn(checks_start, commands[:commands.index(repair)])
                self.assertLess(commands.index(("systemctl", "start", RUNNER_UNIT)), commands.index(repair))
                self.assertLess(commands.index(repair), commands.index(checks_start))
                self.assertEqual(commands.count(checks_start), 1)

    def test_docker_primary_group_refuses_before_mutation(self) -> None:
        host = self._runner_host(registered="off", service=True)
        wrong = host.passwd.replace(f":{host.account.uid}:{host.account.gid}:", f":{host.account.uid}:{RUNNER_DOCKER_GID}:")
        host.commands[RUNNER_PASSWD_QUERY] = completed(RUNNER_PASSWD_QUERY, wrong)
        step = GhRunnerStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("primary group", result.detail)
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(raised.exception.fix, result.fix)
        self.assertTrue(all(command[0] == "getent" for command, _, _ in host.runs))

    def test_each_unit_holding_the_group_is_drift_or_busy_pending_input(self) -> None:
        for which in (RUNNER_UNIT, RUNNER_CHECKS_UNIT, "manager"):
            for busy in (None, RUNNER_PGREP, RUNNER_CHECKS_PGREP):
                with self.subTest(unit=which, busy=busy):
                    host = self._runner_host(registered="off", service=True)
                    unit = host.manager if which == "manager" else which
                    host.hold_docker_group(unit)
                    if busy is not None:
                        host.commands[busy] = completed(busy)
                    step = GhRunnerStep()
                    result = step.check(context(host))
                    expected = Disposition.PENDING_INPUT if busy else Disposition.DRIFT
                    self.assertEqual(result.disposition, expected)
                    self.assertIn(f"{unit} main process holds the docker group", result.detail)
                    if busy:
                        self.assertEqual(result.fix, _RUNNER_WAIT_FIX)
                        with self.assertRaises(StepFailure) as raised:
                            step.apply(context(host))
                        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
                        self.assertFalse(any(command[:2] in (("systemctl", "stop"), ("gpasswd", "-d")) or command[:3] == ("systemctl", "--no-block", "restart") for command, _, _ in host.runs))

    def test_runner_unit_text_matches_the_recorded_units(self) -> None:
        for instance, unit in zip(RUNNER_INSTANCES, (RUNNER_UNIT, RUNNER_CHECKS_UNIT), strict=True):
            with self.subTest(instance=instance.name):
                self.assertEqual(instance.unit_file, Path("/etc/systemd/system") / unit)
                self.assertEqual(_runner_unit_text(instance).encode(), (RUNNER_FIXTURES / unit).read_bytes())

    def test_runner_check_ignores_service_markers(self) -> None:
        for instance in RUNNER_INSTANCES:
            for value in (None, "", "example.service\n", instance.unit + " \n", instance.unit + "\n\n"):
                with self.subTest(instance=instance.name, value=value):
                    host = self._runner_host(registered="off", service=True)
                    marker = str(instance.directory / ".service")
                    if value is not None:
                        host.files[marker] = value
                    step = GhRunnerStep()
                    self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
                    step.apply(context(host))
                    self.assertNotIn(("read_text", marker), host.calls)
                    self.assertEqual(host.files.get(marker), value)
                    self.assertFalse(any(command[:2] in RUNNER_UNIT_ACTIONS for command, _, _ in host.runs))

    def test_runner_mode_repair_preserves_live_units_and_markers(self) -> None:
        host = self._runner_host(registered="off", service=True)
        step = GhRunnerStep()
        for instance in RUNNER_INSTANCES:
            host.stats[str(instance.unit_file)] = file_stat(0o664, 0, 0)
            host.files[str(instance.directory / ".service")] = instance.unit + "\n"
        before = host.files.copy()
        pids = host.pids.copy()

        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))

        self.assertEqual(host.files, before)
        self.assertEqual(host.pids, pids)
        self.assertEqual(host.write_modes, [])
        self.assertEqual(
            [args for action, args in host.calls if action == "chmod"],
            [(str(instance.unit_file), 0o644) for instance in RUNNER_INSTANCES],
        )
        for instance in RUNNER_INSTANCES:
            details = host.stats[str(instance.unit_file)]
            self.assertEqual((stat.S_IMODE(details.st_mode), details.st_uid, details.st_gid), (0o644, 0, 0))
        self.assertFalse(any(
            cmd == RUNNER_RELOAD or cmd[:2] in RUNNER_UNIT_ACTIONS or cwd is not None
            for cmd, cwd, _ in host.runs
        ))
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_fake_rejects_root_access_to_the_account_tree(self) -> None:
        host = self._runner_host(registered="off", service=True)
        for instance in RUNNER_INSTANCES:
            folder = instance.directory
            marker = folder / ".service"
            host.files[str(marker)] = instance.unit + "\n"
            archive = instance.archive(HOST_LOCK.gh_runner.version)
            with self.subTest(instance=instance.name, violation="root cwd"), self.assertRaises(AssertionError):
                host.run(["true"], cwd=folder)
            with self.subTest(instance=instance.name, violation="relative program"), self.assertRaises(AssertionError):
                host.run(["./example-program"])
            with self.subTest(instance=instance.name, violation="root write"), self.assertRaises(AssertionError):
                host.write_text(folder / "example", "planted write")
            with self.subTest(instance=instance.name, violation="marker read"), self.assertRaises(AssertionError):
                host.read_text(marker)
            with self.subTest(instance=instance.name, violation="root extraction"), self.assertRaises(AssertionError):
                host.run(["tar", "-xzf", str(archive)])

    def test_runner_unit_findings(self) -> None:
        for instance in RUNNER_INSTANCES:
            for fault in ("missing", "text", "mode", "owner", "unreadable"):
                with self.subTest(instance=instance.name, fault=fault):
                    host = self._runner_host(registered="off", service=True)
                    path = str(instance.unit_file)
                    if fault == "missing":
                        host.files.pop(path)
                    elif fault == "text":
                        host.files[path] += "example change\n"
                    elif fault == "mode":
                        host.stats[path] = file_stat(0o664, 0, 0)
                    elif fault == "owner":
                        host.stats[path] = file_stat(0o644, 123, 456)
                    original = host.read_text

                    def read_text(
                        path: PathLike, *, encoding: str = "utf-8",
                        unreadable: str | None = path if fault == "unreadable" else None, original=original,
                    ) -> str:
                        if os.fspath(path) == unreadable:
                            raise PermissionError("example refusal")
                        return original(path, encoding=encoding)

                    with patch.object(host, "read_text", side_effect=read_text):
                        result = GhRunnerStep().check(context(host))
                    expected = Disposition.UNFIXABLE if fault == "unreadable" else Disposition.DRIFT
                    self.assertEqual(result.disposition, expected)
                    self.assertIn(path, result.detail)
                    self.assertIn("provision", result.fix)

    def assert_runner_order(self, host: RunnerFakeHost, *expected: tuple[object, ...]) -> None:
        """Compare commands and host file changes on the same timeline."""

        events = []
        for operation, args in host.calls:
            if operation == "run" and isinstance(args, tuple):
                events.append(args[0])
            else:
                events.append((operation, args))
        self.assertEqual([event for event in events if event in expected], list(expected))

    def assert_runner_state(self, host: RunnerFakeHost, *, enabled: bool, active: bool) -> None:
        self.assertEqual(host.run(["systemctl", "is-enabled", RUNNER_UNIT]).returncode, 0 if enabled else 1)
        self.assertEqual(host.run(["systemctl", "is-active", RUNNER_UNIT]).returncode, 0 if active else 3)

    def test_runner_disable_failure_precedes_any_change_to_the_release_registration_or_unit(self) -> None:
        instance = RUNNER_INSTANCES[0]
        stop = ("systemctl", "stop", RUNNER_UNIT)
        disable = ("systemctl", "disable", RUNNER_UNIT)
        for change in ("extract", "reregister", "rewrite"):
            with self.subTest(change=change):
                host = self._runner_host(
                    registered=True if change == "reregister" else "off", service=True, token=True,
                    installed_version="0.0.0" if change == "extract" else None,
                )
                if change == "rewrite":
                    host.files[str(instance.unit_file)] = "example old unit\n"
                before = host.files.copy()
                host.commands[disable] = subprocess.CompletedProcess(disable, 1, "", "example disable failure")
                with self.assertRaises(StepFailure) as raised:
                    GhRunnerStep().apply(context(host))
                self.assertIn("disable", raised.exception.detail)
                self.assertIn("provision", raised.exception.fix)
                commands = [argv for argv, _, _ in host.runs]
                self.assertLess(commands.index(stop), commands.index(disable))
                self.assertFalse(any(
                    cmd[:len(RUNNER_AS_USER)] == RUNNER_AS_USER and cwd == instance.directory
                    for cmd, cwd, _ in host.runs
                ))
                self.assertEqual(host.write_modes, [])
                self.assertEqual(host.files, before)
                self.assert_runner_state(host, enabled=True, active=False)

    def test_runner_interrupted_repairs_stay_disabled_until_retry(self) -> None:
        instance = RUNNER_INSTANCES[0]
        archive = instance.archive(HOST_LOCK.gh_runner.version)
        superseded = instance.archive("example").name
        failures = (
            RUNNER_TOUCH, (*RUNNER_TAR, str(archive)), RUNNER_CLEAR,
            (*RUNNER_AS_USER, "rm", "-f", "--", superseded),
            RUNNER_REMOVE_ARGV, RUNNER_CONFIG_ARGV, RUNNER_RELOAD,
            RUNNER_REMOVE_WRAPPER, RUNNER_COPY, RUNNER_CHMOD,
            ("systemctl", "show", "-p", "NeedDaemonReload", "--value", RUNNER_UNIT),
            ("systemctl", "enable", RUNNER_UNIT),
        )
        for fault in failures:
            with self.subTest(command=fault):
                host = self._runner_host(registered=True, service=True, token=True, installed_version="0.0.0")
                host.files[str(instance.directory / superseded)] = "example superseded archive"
                if fault == RUNNER_RELOAD:
                    host.files[str(instance.unit_file)] = "example old unit\n"
                wrapper = str(instance.directory / "runsvc.sh")
                host.files[wrapper] = "example old wrapper\n"
                if fault == RUNNER_REMOVE_WRAPPER:
                    host.stats[wrapper] = os.stat_result(
                        (stat.S_IFLNK | 0o777, 0, 0, 1, host.account.uid, host.account.gid, 0, 0, 0, 0)
                    )
                else:
                    host.stats[wrapper] = file_stat(0o644, host.account.uid, host.account.gid)
                success = host.commands.get(fault, completed(fault))
                host.commands[fault] = subprocess.CompletedProcess(fault, 1, "", "example interruption")
                step = GhRunnerStep()
                with self.assertRaises(StepFailure) as raised:
                    step.apply(context(host))
                self.assertIn("provision", raised.exception.fix)
                commands = [argv for argv, _, _ in host.runs]
                self.assertLess(commands.index(("systemctl", "disable", RUNNER_UNIT)), commands.index(fault))
                self.assertNotIn(("systemctl", "start", RUNNER_UNIT), commands)
                self.assert_runner_state(host, enabled=False, active=False)

                host.commands[fault] = success
                step.apply(context(host))
                self.assert_runner_state(host, enabled=True, active=True)
                self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_interrupted_unit_file_repairs_leave_it_stopped_and_disabled(self) -> None:
        path = str(RUNNER_INSTANCES[0].unit_file)
        for operation in ("write_text", "chmod", "chown"):
            with self.subTest(operation=operation):
                host = self._runner_host(registered="off", service=True)
                host.files[path] = "example old unit\n"
                step = GhRunnerStep()
                with (
                    patch.object(host, operation, side_effect=PermissionError("example interruption")) as fault,
                    self.assertRaises(StepFailure) as raised,
                ):
                    step.apply(context(host))
                self.assertEqual(str(fault.call_args.args[0]), path)
                self.assertIn(path, raised.exception.detail)
                self.assertIn("provision", raised.exception.fix)
                self.assert_runner_state(host, enabled=False, active=False)

                step.apply(context(host))
                self.assert_runner_state(host, enabled=True, active=True)
                self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_retries_the_reload_after_an_interrupted_unit_write(self) -> None:
        host = self._runner_host(registered="off", service=True)
        instance = RUNNER_INSTANCES[0]
        path = str(instance.unit_file)
        host.files[path] = "example old unit\n"
        host.commands[RUNNER_RELOAD] = subprocess.CompletedProcess(RUNNER_RELOAD, 1, "", "example refusal")
        step = GhRunnerStep()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertIn("daemon-reload", raised.exception.detail)
        self.assertIn("provision", raised.exception.fix)
        expected = (RUNNER_FIXTURES / RUNNER_UNIT).read_text(encoding="utf-8")
        self.assertEqual(host.files[path], expected)
        self.assert_runner_order(host, ("write_text", (path, expected)), RUNNER_RELOAD)
        self.assert_runner_state(host, enabled=False, active=False)

        # A loaded definition can still owe a reload even when disk now matches.
        host.set_reload_owed(RUNNER_UNIT, True)
        host.commands[RUNNER_RELOAD] = completed(RUNNER_RELOAD)
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("daemon-reload", result.detail)
        before = len(host.runs)
        step.apply(context(host))
        commands = [cmd for cmd, _, _ in host.runs[before:]]
        query = ("systemctl", "show", "-p", "NeedDaemonReload", "--value", RUNNER_UNIT)
        self.assertLess(commands.index(query), commands.index(RUNNER_RELOAD))
        self.assertLess(commands.index(RUNNER_RELOAD), commands.index(("systemctl", "start", RUNNER_UNIT)))
        self.assertEqual(commands.count(RUNNER_RELOAD), 1)
        self.assertEqual(host.write_modes, [(path, 0o644)])
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_rewrites_an_idle_unit_only_after_stop_and_disable(self) -> None:
        host = self._runner_host(registered="off", service=True)
        path = str(RUNNER_INSTANCES[0].unit_file)
        host.files[path] = "example old unit\n"
        expected = (RUNNER_FIXTURES / RUNNER_UNIT).read_text(encoding="utf-8")
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assert_runner_order(
            host,
            ("systemctl", "stop", RUNNER_UNIT),
            ("systemctl", "disable", RUNNER_UNIT),
            ("write_text", (path, expected)),
            RUNNER_RELOAD,
            ("systemctl", "enable", RUNNER_UNIT),
            ("systemctl", "start", RUNNER_UNIT),
        )
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_refuses_a_text_rewrite_while_busy(self) -> None:
        host = self._runner_host(registered="off", service=True, busy=True)
        path = str(RUNNER_INSTANCES[0].unit_file)
        host.files[path] = "example busy unit\n"
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertIn("job is running", raised.exception.detail)
        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
        self.assertEqual(host.files[path], "example busy unit\n")
        self.assertEqual(host.write_modes, [])
        self.assertFalse(any(cmd[:2] in RUNNER_UNIT_ACTIONS or cmd == RUNNER_RELOAD for cmd, _, _ in host.runs))
        self.assert_runner_state(host, enabled=True, active=True)

    def test_runner_unit_reload_read(self) -> None:
        query = ("systemctl", "show", "-p", "NeedDaemonReload", "--value", RUNNER_UNIT)
        for code, answer in ((0, "yes"), (0, "unknown"), (1, "no"), (127, "")):
            with self.subTest(code=code, answer=answer):
                host = self._runner_host(registered="off", service=True)
                host.commands[query] = subprocess.CompletedProcess(query, code, answer, "")
                result = GhRunnerStep().check(context(host))
                expected = Disposition.DRIFT if answer == "yes" else Disposition.UNFIXABLE
                self.assertEqual(result.disposition, expected)
                self.assertIn(RUNNER_UNIT, result.detail)
                self.assertNotIn(("systemctl", "is-enabled", RUNNER_UNIT), [argv for argv, _, _ in host.runs])

    def test_daemon_failure_refuses_before_group_removal_or_runner_writes(self) -> None:
        host = self._runner_host(registered="off", service=True, docker_member=True)
        host.daemon.info["Driver"] = "native"
        host.files[RUNNER_SUDOERS] = "fictitious old rules\n"
        host.hold_docker_group(host.manager)
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        self.assertIn("Driver", raised.exception.detail)
        self.assertEqual(host.files[RUNNER_SUDOERS], "fictitious old rules\n")
        self.assertFalse(any(command[0] == "gpasswd" or command[:2] in RUNNER_UNIT_ACTIONS for command, _, _ in host.runs))

    def test_cutover_stops_both_and_confirms_manager_and_daemon_before_starting(self) -> None:
        from test_runner_daemon import INFO, MANAGER

        host = self._runner_host(registered="off", service=True, docker_member=True)
        for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT, host.manager):
            host.hold_docker_group(unit)
        host.files[RUNNER_SUDOERS] = "fictitious old rules\n"
        host.manager_request_time = 4.0
        host.manager_delay = 2
        host.daemon.show_delay = 2
        old_pid = host.pids[host.manager]
        old_daemon = host.daemon.pid
        GhRunnerStep().apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        commands = [command for command, _, _ in host.runs]
        restart = ("systemctl", "--no-block", "restart", host.manager)
        removal = ("gpasswd", "-d", "gh-runner", "docker")
        stops = [("systemctl", "stop", unit) for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT)]
        starts = [("systemctl", "start", unit) for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT)]
        expected = [*stops, removal, restart, *starts]
        self.assertEqual([command for command in commands if command in expected], expected)
        self.assertLess(commands.index(INFO), commands.index(("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE)))
        self.assertLess(commands.index(("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS)), commands.index(stops[0]))
        new_pid = host.pids[host.manager]
        self.assertNotEqual(new_pid, old_pid)
        self.assertNotEqual(host.daemon.pid, old_daemon)
        group_read = host.calls.index(("read_text", f"/proc/{new_pid}/status"))
        daemon_read = host.calls.index(("run", (INFO, False)), group_read)
        self.assertLess(daemon_read, host.calls.index(("run", (starts[0], False))))
        self.assertFalse(any(command[:2] in (("systemctl", "enable"), ("systemctl", "disable")) for command in commands))
        deadline = next(bound for command, bound in host.daemon.timeouts if command == restart)
        after = host.daemon.timeouts[host.daemon.timeouts.index((restart, deadline)) + 1:]
        first_daemon_bound = next(bound for command, bound in after if command[:len(MANAGER)] == MANAGER)
        assert deadline is not None and first_daemon_bound is not None
        self.assertLess(first_daemon_bound, deadline - host.manager_request_time)
        self.assertEqual(GhRunnerStep().check(context(host)).disposition, Disposition.CONVERGED)

    def test_cutover_retry_after_group_removed_and_both_services_stopped(self) -> None:
        from test_runner_daemon import INFO

        host = self._runner_host(registered="off", service=True, service_active=False, checks_service_active=False)
        host.hold_docker_group(host.manager)
        old_pid = host.pids[host.manager]
        host.manager_delay = 2
        host.daemon.show_delay = 2
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        commands = [command for command, _, _ in host.runs]
        self.assertFalse(any(
            command[0] == "gpasswd" or command[:2] in (("systemctl", "stop"), ("systemctl", "disable"))
            for command in commands
        ))
        restart = ("systemctl", "--no-block", "restart", host.manager)
        self.assertIn(restart, commands)
        new_pid = host.pids[host.manager]
        self.assertNotEqual(old_pid, new_pid)
        group_read = host.calls.index(("read_text", f"/proc/{new_pid}/status"))
        daemon_read = host.calls.index(("run", (INFO, False)), group_read)
        for unit in (RUNNER_UNIT, RUNNER_CHECKS_UNIT):
            self.assertLess(daemon_read, host.calls.index(("run", (("systemctl", "start", unit), False))))
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_cutover_old_manager_still_answering_starts_no_instance(self) -> None:
        from test_runner_daemon import INFO

        host = self._runner_host(registered="off", service=True, service_active=False, checks_service_active=False)
        host.hold_docker_group(host.manager)
        host.manager_stall = True
        host.manager_request_time = 3.0
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        self.assertIn(host.manager, raised.exception.detail)
        self.assertIn("deadline", raised.exception.detail)
        commands = [command for command, _, _ in host.runs]
        restart = ("systemctl", "--no-block", "restart", host.manager)
        self.assertNotIn(INFO, commands[commands.index(restart) + 1:])
        self.assertFalse(any(command[:2] in (("systemctl", "start"), ("systemctl", "enable")) for command in commands))
        self.assertEqual(host.daemon.clock.now, runnerdaemon.START_TIMEOUT)

    def test_cutover_manager_restart_request_deadline_starts_nothing(self) -> None:
        host = self._runner_host(registered="off", service=True, service_active=False, checks_service_active=False)
        host.hold_docker_group(host.manager)
        host.manager_request_stall = True
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        self.assertIn(host.manager, raised.exception.detail)
        self.assertIn("deadline", raised.exception.detail)
        self.assertFalse(any(command[:2] == ("systemctl", "start") for command, _, _ in host.runs))
        self.assertEqual(host.daemon.clock.now, runnerdaemon.START_TIMEOUT)

    def test_cutover_new_manager_still_holding_group_starts_nothing(self) -> None:
        host = self._runner_host(registered="off", service=True, service_active=False, checks_service_active=False)
        host.hold_docker_group(host.manager)
        host.manager_new_has_group = True
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
        self.assertIn("new main process still holds the docker group", raised.exception.detail)
        self.assertFalse(any(command[:2] == ("systemctl", "start") for command, _, _ in host.runs))

    def test_fresh_account_and_converged_runner_never_restart(self) -> None:
        from test_runner_daemon import START

        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                host = self._runner_host(
                    registered=False if fresh else "off", service=not fresh,
                    checks_registered=False if fresh else "off", checks_service=not fresh,
                    token=fresh, fresh_account=fresh,
                )
                step = GhRunnerStep()
                step.apply(context(host), clock=host.daemon.clock, sleep=host.daemon.clock.sleep)
                commands = [command for command, _, _ in host.runs]
                self.assertEqual(commands.count(START), int(fresh))
                self.assertFalse(any("restart" in command for command in commands))
                self.assertFalse(any(command[0] in ("usermod", "gpasswd") and "docker" in command for command in commands))
                self.assertFalse(any(command[:2] in (("systemctl", "stop"), ("systemctl", "disable")) for command in commands))
                self.assertEqual(sum(command[0] == "useradd" for command in commands), int(fresh))
                self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_store_is_outside_the_purged_disk_layout(self) -> None:
        store_root = Path(runnerdaemon.STORE_DIRECTORY).relative_to(DATA_MOUNT).parts[0]
        self.assertNotIn(store_root, data_directories())

    def test_gh_runner_without_token_is_pending_input(self) -> None:
        result = GhRunnerStep().check(context(self._runner_host()))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn("gh_runner_token", result.fix)

    def test_fresh_runner_hands_over_the_folder_before_installing_and_starting(self) -> None:
        host = self._runner_host(token=True)
        instance = RUNNER_INSTANCES[0]
        directory = str(instance.directory)
        del host.stats[directory]
        for entries in (host.files, host.stats):
            for name in list(entries):
                if name.startswith(directory + "/"):
                    del entries[name]
        version = HOST_LOCK.gh_runner.version
        archive = instance.archive(version)
        checksum = ("sha256sum", str(archive))
        del host.commands[checksum]
        url = f"https://github.com/actions/runner/releases/download/v{version}/{archive.name}"
        download = (*RUNNER_AS_USER, "wget", "-qO", str(archive), url)
        path = str(instance.unit_file)
        expected = (RUNNER_FIXTURES / RUNNER_UNIT).read_text(encoding="utf-8")
        step = GhRunnerStep()
        ctx = context(host, no_site=True)
        self.assertEqual(step.check(ctx).disposition, Disposition.DRIFT)
        self.assertIsNone(step.apply(ctx))

        self.assert_runner_order(
            host,
            ("mkdir", (directory, 0o755, False, False)),
            ("chown", (directory, host.account.uid, host.account.gid)),
            RUNNER_TOUCH, download, checksum, (*RUNNER_TAR, str(archive)), RUNNER_CLEAR,
            RUNNER_CONFIG_ARGV,
            ("write_text", (path, expected)),
            ("chmod", (path, 0o644)),
            ("chown", (path, 0, 0)),
            RUNNER_RELOAD, RUNNER_COPY,
            ("systemctl", "enable", RUNNER_UNIT), ("systemctl", "start", RUNNER_UNIT),
        )
        self.assertEqual(host.write_modes, [(path, 0o644)])
        details = host.stats[path]
        self.assertEqual((stat.S_IMODE(details.st_mode), details.st_uid, details.st_gid), (0o644, 0, 0))
        self.assertEqual(host.files[path], expected)
        self.assertEqual(host.files[str(instance.directory / "runsvc.sh")], RUNNER_RELEASE_WRAPPER)
        for cmd, cwd, _ in host.runs:
            if cmd[:len(RUNNER_AS_USER)] == RUNNER_AS_USER and cwd is not None:
                self.assertEqual(cwd, instance.directory)
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_runner_download_carries_the_site_proxy_as_the_account(self) -> None:
        host = self._runner_host(registered="off", service=True)
        instance = RUNNER_INSTANCES[0]
        version = HOST_LOCK.gh_runner.version
        archive = instance.archive(version)
        host.files.pop(str(archive))
        proxy = "http://proxy.example:3128"
        current_site = context(host).site
        assert current_site is not None
        ctx = context(host, site=replace(current_site, egress_proxy=proxy))
        step = GhRunnerStep()
        step.apply(ctx)
        expected = (
            *RUNNER_AS_USER, "wget", "-e", f"https_proxy={proxy}", "-e", f"http_proxy={proxy}",
            "-qO", str(archive), f"https://github.com/actions/runner/releases/download/v{version}/{archive.name}",
        )
        downloads = [(cmd, cwd) for cmd, cwd, _ in host.runs if "wget" in cmd]
        self.assertEqual(downloads, [(expected, instance.directory)])
        self.assert_runner_order(
            host, ("systemctl", "stop", RUNNER_UNIT), ("systemctl", "disable", RUNNER_UNIT),
            expected, ("sha256sum", str(archive)), (*RUNNER_TAR, str(archive)),
        )
        self.assertEqual(step.check(ctx).disposition, Disposition.CONVERGED)

    def test_busy_runner_with_a_missing_archive_downloads_nothing_until_idle(self) -> None:
        host = self._runner_host(registered="off", service=True, busy=True)
        instance = RUNNER_INSTANCES[0]
        archive = instance.archive(HOST_LOCK.gh_runner.version)
        host.files.pop(str(archive))
        step = GhRunnerStep()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
        self.assertFalse(any("wget" in cmd or cmd[:2] in RUNNER_UNIT_ACTIONS for cmd, _, _ in host.runs))
        self.assertNotIn(str(archive), host.files)

        host.commands[RUNNER_PGREP] = subprocess.CompletedProcess(list(RUNNER_PGREP), 1, "", "")
        step.apply(context(host))
        self.assert_runner_order(
            host, ("systemctl", "stop", RUNNER_UNIT), ("systemctl", "disable", RUNNER_UNIT),
            RUNNER_TOUCH, (*RUNNER_AS_USER, "wget", "-qO", str(archive),
             f"https://github.com/actions/runner/releases/download/v{HOST_LOCK.gh_runner.version}/{archive.name}"),
            (*RUNNER_TAR, str(archive)), ("systemctl", "enable", RUNNER_UNIT), ("systemctl", "start", RUNNER_UNIT),
        )
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_marks_the_extraction_owed_before_its_download(self) -> None:
        host = self._runner_host(registered="off", service=True)
        instance = RUNNER_INSTANCES[0]
        version = HOST_LOCK.gh_runner.version
        archive = instance.archive(version)
        host.files.pop(str(archive))
        download = (
            *RUNNER_AS_USER, "wget", "-qO", str(archive),
            f"https://github.com/actions/runner/releases/download/v{version}/{archive.name}",
        )
        host.commands[download] = subprocess.CompletedProcess(download, 1, "", "example interruption")
        step = GhRunnerStep()
        with self.assertRaises(StepFailure):
            step.apply(context(host))
        mark = str(instance.directory / _RUNNER_EXTRACT_PENDING)
        self.assertIn(mark, host.files)
        self.assertNotIn((*RUNNER_TAR, str(archive)), [cmd for cmd, _, _ in host.runs])
        self.assert_runner_state(host, enabled=False, active=False)

        host.commands[download] = completed(download)
        step.apply(context(host))
        self.assertNotIn(mark, host.files)
        self.assertIn((*RUNNER_TAR, str(archive)), [cmd for cmd, _, _ in host.runs])
        self.assert_runner_state(host, enabled=True, active=True)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_unit_owned_by_another_account_is_replaced_by_a_new_file(self) -> None:
        host = self._runner_host(registered="off", service=True)
        instance = RUNNER_INSTANCES[0]
        path = str(instance.unit_file)
        host.stats[path] = file_stat(0o644, host.account.uid, host.account.gid)
        pids = host.pids.copy()
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assertEqual(host.write_modes, [(path, 0o644)])
        details = host.stats[path]
        self.assertEqual((stat.S_IMODE(details.st_mode), details.st_uid, details.st_gid), (0o644, 0, 0))
        commands = [cmd for cmd, _, _ in host.runs]
        self.assertIn(RUNNER_RELOAD, commands)
        self.assertFalse(any(cmd[:2] in RUNNER_UNIT_ACTIONS for cmd in commands))
        self.assertEqual(host.pids, pids)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_unregistered_runner_registers_with_token_in_child_environment(self) -> None:
        host = self._runner_host(token=True)
        step = GhRunnerStep()

        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        self.assertIsNone(step.apply(context(host)))

        config_runs = [run for run in host.runs if run[0] == RUNNER_CONFIG_ARGV]
        self.assertEqual(len(config_runs), 1)
        config, cwd, env = config_runs[0]
        self.assertIn("--replace", config)
        self.assertIn("--disableupdate", config)
        self.assertFalse(any("token" in argv for argv, _, _ in host.runs))
        self.assertEqual(cwd, Path("/opt/gh-runner"))
        assert env is not None
        self.assertEqual(env[_RUNNER_TOKEN_VARIABLE], "token")
        self.assertIn("PATH", env)
        self.assertNotIn("/etc/gideon/secrets/gh_runner_token", host.files)

    def test_registered_runner_reregisters_in_order_and_announces(self) -> None:
        host = self._runner_host(registered=True, token=True, service=True)
        step = GhRunnerStep()

        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        self.assertEqual(step.apply(context(host)), _RUNNER_REREGISTERED_ANNOUNCEMENT)

        expected = [
            ("systemctl", "stop", RUNNER_UNIT),
            ("systemctl", "disable", RUNNER_UNIT),
            RUNNER_REMOVE_ARGV,
            RUNNER_CONFIG_ARGV,
            ("systemctl", "enable", RUNNER_UNIT),
            ("systemctl", "start", RUNNER_UNIT),
        ]
        actual = [command for command, _, _ in host.runs if command in expected]
        self.assertNotIn(RUNNER_RELOAD, [command for command, _, _ in host.runs])
        self.assertNotIn(str(RUNNER_INSTANCES[0].unit_file), [path for path, _ in host.write_modes])
        self.assertNotIn(("unlink", str(RUNNER_INSTANCES[0].unit_file)), host.calls)
        self.assertEqual(actual, expected)
        self.assertNotIn("/etc/gideon/secrets/gh_runner_token", host.files)

    def test_registered_busy_runner_is_not_stopped(self) -> None:
        host = self._runner_host(registered=True, token=True, service=True, busy=True)
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
        self.assertFalse(any(cmd[:2] in (("systemctl", "stop"), ("systemctl", "disable")) for cmd, _, _ in host.runs))

    def test_refused_registration_after_removal_keeps_the_unit_stopped_and_disabled(self) -> None:
        host = self._runner_host(registered=True, token=True, service=True)
        instance = RUNNER_INSTANCES[0]
        path = str(instance.unit_file)
        original = host.files[path]
        host.commands[RUNNER_CONFIG_ARGV] = subprocess.CompletedProcess(
            RUNNER_CONFIG_ARGV, 1, "", "example registration refusal\n"
        )
        step = GhRunnerStep()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertIn("example registration refusal", raised.exception.detail)
        self.assertEqual(raised.exception.fix, _RUNNER_FRESH_TOKEN_FIX)
        self.assert_runner_order(
            host, ("systemctl", "stop", RUNNER_UNIT), ("systemctl", "disable", RUNNER_UNIT),
            RUNNER_REMOVE_ARGV, RUNNER_CONFIG_ARGV,
        )
        self.assertNotIn(str(instance.settings_file), host.files)
        self.assertEqual(host.files[path], original)
        self.assertNotIn(("unlink", path), host.calls)
        self.assertNotIn(path, [name for name, _ in host.write_modes])
        self.assert_runner_state(host, enabled=False, active=False)
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)

    def test_runner_pending_mark_survives_failed_tar_and_forces_another_extraction(self) -> None:
        host = self._runner_host(registered="off", service=True, installed_version="0.0.0")
        instance = RUNNER_INSTANCES[0]
        mark = str(instance.directory / _RUNNER_EXTRACT_PENDING)
        extract = (*RUNNER_TAR, str(instance.archive(HOST_LOCK.gh_runner.version)))
        host.commands[extract] = subprocess.CompletedProcess(extract, 2, "", "example partial extraction")
        step = GhRunnerStep()
        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))
        self.assertIn("tar", raised.exception.detail)
        self.assertIn("hand them back to gh-runner", raised.exception.fix)
        self.assert_runner_order(host, RUNNER_TOUCH, extract)
        self.assertEqual(host.files[mark], "")
        self.assertNotIn(RUNNER_CLEAR, [cmd for cmd, _, _ in host.runs])
        self.assertFalse(any(cmd[:2] == ("systemctl", "start") for cmd, _, _ in host.runs))
        self.assert_runner_state(host, enabled=False, active=False)

        # tar wrote the new manifest before failing, so its version alone would pass.
        host.files[str(instance.manifest)] = runner_manifest(HOST_LOCK.gh_runner.version)
        host.commands[extract] = completed(extract)
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("extraction did not finish", result.detail)
        self.assertIn("extract", result.fix)
        step.apply(context(host))
        self.assert_runner_order(
            host, RUNNER_TOUCH, extract, RUNNER_TOUCH, extract, RUNNER_CLEAR,
            ("systemctl", "enable", RUNNER_UNIT), ("systemctl", "start", RUNNER_UNIT),
        )
        self.assertNotIn(mark, host.files)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_removes_a_wrapper_link_as_its_account_before_copying(self) -> None:
        host = self._runner_host(registered="off", service=True, service_active=False)
        folder = RUNNER_INSTANCES[0].directory
        wrapper = str(folder / "runsvc.sh")
        host.stats[wrapper] = os.stat_result(
            (stat.S_IFLNK | 0o777, 0, 0, 1, host.account.uid, host.account.gid, 0, 0, 0, 0)
        )
        host.files[wrapper] = "example link target"
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        step.apply(context(host))
        self.assert_runner_order(host, RUNNER_REMOVE_WRAPPER, RUNNER_COPY, ("systemctl", "start", RUNNER_UNIT))
        commands = [cmd for cmd, _, _ in host.runs]
        self.assertNotIn(RUNNER_CHMOD, commands[:commands.index(RUNNER_REMOVE_WRAPPER)])
        self.assertNotIn(("read_text", wrapper), host.calls)
        self.assertEqual(host.files[wrapper], host.files[str(folder / "bin/runsvc.sh")])
        self.assertTrue(stat.S_ISREG(host.stats[wrapper].st_mode))
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_directory_at_wrapper_refuses_without_a_start(self) -> None:
        host = self._runner_host(registered="off", service=True, service_active=False)
        wrapper = str(RUNNER_INSTANCES[0].directory / "runsvc.sh")
        host.files.pop(wrapper)
        host.stats[wrapper] = directory_stat(0o755, host.account.uid, host.account.gid)
        host.commands[RUNNER_REMOVE_WRAPPER] = subprocess.CompletedProcess(
            RUNNER_REMOVE_WRAPPER, 1, "", "example directory"
        )
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertIn("rm", raised.exception.detail)
        self.assertIn("runner unit", raised.exception.fix)
        commands = [cmd for cmd, _, _ in host.runs]
        self.assertIn(RUNNER_REMOVE_WRAPPER, commands)
        self.assertNotIn(RUNNER_COPY, commands)
        self.assertNotIn(RUNNER_CHMOD, commands)
        self.assertNotIn(("systemctl", "start", RUNNER_UNIT), commands)
        self.assertTrue(stat.S_ISDIR(host.stats[wrapper].st_mode))

    def test_runner_repairs_equal_wrapper_mode_without_copying(self) -> None:
        host = self._runner_host(registered="off", service=True)
        folder = RUNNER_INSTANCES[0].directory
        wrapper = str(folder / "runsvc.sh")
        host.stats[wrapper] = file_stat(0o644, host.account.uid, host.account.gid)
        step = GhRunnerStep()
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn(wrapper, result.detail)
        step.apply(context(host))
        self.assertIn((RUNNER_CHMOD, folder, None), host.runs)
        self.assertNotIn(RUNNER_COPY, [cmd for cmd, _, _ in host.runs])
        self.assertEqual(stat.S_IMODE(host.stats[wrapper].st_mode), 0o755)
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_folder_link_refuses_before_hand_over(self) -> None:
        host = self._runner_host(registered="off", service=True)
        folder = str(RUNNER_INSTANCES[0].directory)
        host.stats[folder] = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertIn("not a directory", raised.exception.detail)
        self.assertIn(folder, raised.exception.fix)
        self.assertIn(("lstat", folder), host.calls)
        self.assertFalse(any(operation == "chown" for operation, _ in host.calls))
        self.assertFalse(any(cwd == Path(folder) for _, cwd, _ in host.runs))

    def test_registration_refusal_keeps_token_and_carries_diagnostic(self) -> None:
        host = self._runner_host(token=True)
        host.commands[RUNNER_CONFIG_ARGV] = subprocess.CompletedProcess(
            list(RUNNER_CONFIG_ARGV), 1, "", "registration token expired\n"
        )
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertEqual(raised.exception.fix, _RUNNER_FRESH_TOKEN_FIX)
        self.assertIn("registration token expired", raised.exception.detail)
        self.assertIn("/etc/gideon/secrets/gh_runner_token", host.files)

    def test_version_drift_extracts_and_restarts_without_configure(self) -> None:
        host = self._runner_host(
            registered="off", installed_version="0.0.0", service=True
        )
        image = f"/opt/gh-runner/actions-runner-linux-x64-{HOST_LOCK.gh_runner.version}.tar.gz"
        old_archive = "/opt/gh-runner/actions-runner-linux-x64-old.tar.gz"
        host.files[old_archive] = "old archive"
        host.files["/opt/gh-runner/bin/runsvc.sh"] = "new wrapper"
        host.files["/opt/gh-runner/runsvc.sh"] = "old wrapper"
        before = host.files.get("/opt/gh-runner/.runner", None)

        self.assertIsNone(GhRunnerStep().apply(context(host)))
        expected = [
            ("systemctl", "stop", RUNNER_UNIT),
            ("systemctl", "disable", RUNNER_UNIT),
            RUNNER_TOUCH,
            (*RUNNER_TAR, image),
            RUNNER_CLEAR,
            (*RUNNER_AS_USER, "rm", "-f", "--", Path(old_archive).name),
            RUNNER_COPY,
            ("systemctl", "enable", RUNNER_UNIT),
            ("systemctl", "start", RUNNER_UNIT),
        ]
        actual = [
            command for command, _, _ in host.runs if command in expected
        ]
        self.assertEqual(actual, expected)
        self.assertEqual(host.files["/opt/gh-runner/runsvc.sh"], host.files["/opt/gh-runner/bin/runsvc.sh"])
        self.assertNotIn(old_archive, host.files)
        self.assertIn(image, host.files)
        self.assertEqual(host.files.get("/opt/gh-runner/.runner"), before)
        self.assertFalse(any("config.sh" in command or "./config.sh" in command for command, _, _ in host.runs))

    def test_release_moves_and_service_restarts_without_a_token(self) -> None:
        # A new release on a runner still registered with updates on, no token on
        # disk: the release is installed and the service comes back; the
        # re-registration waits for the token (the re-check reports pending-input).
        host = self._runner_host(registered=True, installed_version="0.0.0", service=True)
        image = f"/opt/gh-runner/actions-runner-linux-x64-{HOST_LOCK.gh_runner.version}.tar.gz"
        self.assertIsNone(GhRunnerStep().apply(context(host)))
        commands = [command for command, _, _ in host.runs]
        self.assertEqual(
            [cmd for cmd in commands if cmd[:2] in RUNNER_UNIT_ACTIONS or cmd[:len(RUNNER_TAR)] == RUNNER_TAR],
            [
                ("systemctl", "stop", RUNNER_UNIT),
                ("systemctl", "disable", RUNNER_UNIT),
                (*RUNNER_TAR, image),
                ("systemctl", "enable", RUNNER_UNIT),
                ("systemctl", "start", RUNNER_UNIT),
            ],
        )
        self.assertIn(str(RUNNER_INSTANCES[0].unit_file), host.files)
        self.assertNotIn(("unlink", str(RUNNER_INSTANCES[0].unit_file)), host.calls)
        self.assertNotIn(RUNNER_REMOVE_ARGV, commands)
        self.assertFalse(any("config.sh" in command or "./config.sh" in command for command in commands))
        self.assertEqual(
            GhRunnerStep().check(context(host)).disposition, Disposition.PENDING_INPUT
        )

    def test_busy_runner_at_extract_refuses_before_stop(self) -> None:
        host = self._runner_host(installed_version="0.0.0", service=True, busy=True)
        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))
        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
        self.assertFalse(any(cmd[:2] in (("systemctl", "stop"), ("systemctl", "disable")) for cmd, _, _ in host.runs))

    def test_inactive_or_disabled_service_is_enabled_then_started(self) -> None:
        for enabled, active in ((False, True), (True, False)):
            with self.subTest(enabled=enabled, active=active):
                host = self._runner_host(
                    registered="off", service=True,
                    service_enabled=enabled, service_active=active,
                )
                step = GhRunnerStep()
                self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
                before = len(host.runs)
                self.assertIsNone(step.apply(context(host)))
                commands = [command for command, _, _ in host.runs[before:]]
                enable = ("systemctl", "enable", RUNNER_UNIT)
                start = ("systemctl", "start", RUNNER_UNIT)
                self.assertEqual([cmd for cmd in commands if cmd in (enable, start)], [start] if enabled else [enable])
                active_query = ("systemctl", "is-active", RUNNER_UNIT)
                if enabled:
                    self.assertLess(commands.index(("systemctl", "is-enabled", RUNNER_UNIT)), commands.index(start))
                    self.assertIn(active_query, commands[commands.index(start) + 1:])
                else:
                    self.assertIn(active_query, commands[commands.index(enable) + 1:])
                self.assertNotIn(RUNNER_RELOAD, commands)
                self.assertNotIn(str(RUNNER_INSTANCES[0].unit_file), [path for path, _ in host.write_modes])
                self.assertFalse(any("config.sh" in command or "./config.sh" in command for command in commands))
                self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)

    def test_unregistered_runner_with_token_is_drift(self) -> None:
        result = GhRunnerStep().check(context(self._runner_host(token=True)))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("registration token is available", result.detail)

    def test_registered_runner_without_flag_needs_a_token(self) -> None:
        result = GhRunnerStep().check(context(self._runner_host(registered=True)))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn("registered with automatic updates on", result.detail)
        self.assertIn("gh_runner_token", result.fix)

    def test_registered_runner_without_flag_waits_for_a_job(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(registered=True, token=True, busy=True))
        )
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn("a job is running", result.detail)
        self.assertIn("running job", result.fix)

    def test_registered_runner_without_flag_is_drift_when_idle(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(registered=True, token=True))
        )
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("registered with automatic updates on", result.detail)

    def test_registered_runner_with_flag_and_active_service_converges(self) -> None:
        host = self._runner_host(
            registered="off", service=True, service_enabled=True, service_active=True
        )
        result = GhRunnerStep().check(context(host))
        self.assertEqual(
            result,
            CheckResult(
                Disposition.CONVERGED,
                "runners gideon and gideon-checks registered with updates disabled and active",
                "",
            ),
        )
        self.assertIn(
            (("systemctl", "is-enabled", RUNNER_UNIT), None, None),
            host.runs,
        )

    def test_runner_without_python_venv_drifts_with_install_fix(self) -> None:
        for registered in (False, "off"):
            with self.subTest(registered=registered):
                host = self._runner_host(registered=registered, service=bool(registered))
                host.commands.pop(RUNNER_VENV_QUERY)

                result = GhRunnerStep().check(context(host))

                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertIn("python3-venv", result.detail)
                self.assertIn("apt-get install -y python3-venv", result.fix)
                self.assertIn("re-run provision", result.fix)

    def test_runner_installs_python_venv_before_sudoers(self) -> None:
        host = self._runner_host(registered="off", service=True)
        host.commands.pop(RUNNER_VENV_QUERY)
        host.files[RUNNER_SUDOERS] = "old rules\n"

        self.assertIsNone(GhRunnerStep().apply(context(host)))

        commands = [command for command, _, _ in host.runs]
        self.assertLess(commands.index(("apt-get", "update")), commands.index(RUNNER_VENV_INSTALL))
        self.assertLess(
            commands.index(RUNNER_VENV_INSTALL),
            commands.index(("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE)),
        )
        self.assertEqual(host.files[RUNNER_SUDOERS], RUNNER_SUDOERS_TEXT)
        self.assertEqual(GhRunnerStep().check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_sudoers_truth_table_reports_each_kind_of_drift(self) -> None:
        cases = ("absent", "content", "mode", "owner")
        for case in cases:
            with self.subTest(case=case):
                host = self._runner_host(
                    registered="off", service=True, service_enabled=True, service_active=True
                )
                if case == "absent":
                    del host.files[RUNNER_SUDOERS]
                    del host.stats[RUNNER_SUDOERS]
                elif case == "content":
                    host.files[RUNNER_SUDOERS] = "wrong rule\n"
                elif case == "mode":
                    host.stats[RUNNER_SUDOERS] = file_stat(0o644, 0, 0)
                else:
                    host.stats[RUNNER_SUDOERS] = file_stat(0o440, 1000, 0)

                result = GhRunnerStep().check(context(host))

                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertIn(RUNNER_SUDOERS, result.detail)

    def test_runner_sudoers_names_the_smoke_and_mask_commands(self) -> None:
        rules = GhRunnerStep._sudoers_text().splitlines()
        self.assertEqual(
            rules,
            [
                "gh-runner ALL=(root) NOPASSWD: /usr/local/sbin/gideon-ci-smoke",
                "gh-runner ALL=(root) NOPASSWD: /usr/local/sbin/gideon-mask",
            ],
        )
        for rule in rules:
            self.assertNotIn("*", rule)
            self.assertNotIn("sh -c", rule)

    def test_runner_wrapper_truth_table_reports_each_kind_of_drift(self) -> None:
        details = {
            "absent": "is missing",
            "content": "differs from the release's wrapper",
            "mode": "has mode 0644, expected 0755",
            "owner": "is owned by 1000:0, expected root:root",
            "group": "is owned by 0:1000, expected root:root",
        }
        for wrapper_path in (MASK_WRAPPER_PATH, SMOKE_WRAPPER_PATH):
            path = str(wrapper_path)
            for case, detail in details.items():
                with self.subTest(path=path, case=case):
                    host = self._runner_host(registered="off", service=True)
                    if case == "absent":
                        del host.files[path]
                        del host.stats[path]
                    elif case == "content":
                        host.files[path] = "fictitious wrong wrapper\n"
                    elif case == "mode":
                        host.stats[path] = file_stat(0o644, 0, 0)
                    elif case == "owner":
                        host.stats[path] = file_stat(0o755, 1000, 0)
                    else:
                        host.stats[path] = file_stat(0o755, 0, 1000)

                    result = GhRunnerStep().check(context(host))

                    self.assertEqual(result.disposition, Disposition.DRIFT)
                    self.assertIn(path, result.detail)
                    self.assertIn(path, result.fix)
                    self.assertIn(f"{wrapper_path.name}: {path} {detail}", result.detail)

    def test_runner_unreadable_wrapper_is_unfixable(self) -> None:
        for wrapper_path in (MASK_WRAPPER_PATH, SMOKE_WRAPPER_PATH):
            with self.subTest(path=wrapper_path):
                host = self._runner_host(registered="off", service=True)
                original_read = host.read_text

                def read_text(
                    path: PathLike, *, encoding: str = "utf-8",
                    wrapper_path: Path = wrapper_path, original_read=original_read,
                ) -> str:
                    if os.fspath(path) == str(wrapper_path):
                        raise PermissionError("fictitious unreadable wrapper")
                    return original_read(path, encoding=encoding)

                with patch.object(host, "read_text", side_effect=read_text):
                    result = GhRunnerStep().check(context(host))

                self.assertEqual(result.disposition, Disposition.UNFIXABLE)
                self.assertIn(str(wrapper_path), result.detail)
                self.assertIn(str(wrapper_path), result.fix)

    def test_runner_unreadable_sibling_source_prevents_wrapper_and_sudoers_writes(self) -> None:
        host = self._runner_host(registered="off", service=True)
        for path in (str(MASK_WRAPPER_PATH), str(SMOKE_WRAPPER_PATH), RUNNER_SUDOERS):
            del host.files[path]
            del host.stats[path]
        ctx = context(host)
        step = GhRunnerStep()
        source = ROOT / "gideon/host/siblingtree.py"
        original_read = Path.read_text

        def unreadable(path: Path, *, encoding: str | None = None) -> str:
            if path == source:
                raise PermissionError("fictitious unreadable sibling wrapper source")
            return original_read(path, encoding=encoding)

        with patch.object(Path, "read_text", autospec=True, side_effect=unreadable):
            result = step.check(ctx)
            self.assertEqual(result.disposition, Disposition.UNFIXABLE)
            self.assertIn(str(source), result.detail)
            self.assertEqual(result.fix, "Restore the sibling wrapper source in the release checkout, then re-run provision.")
            with self.assertRaises(StepFailure) as refused:
                step.apply(ctx)
        self.assertEqual(refused.exception.detail, result.detail)
        self.assertEqual(refused.exception.fix, result.fix)
        self.assertEqual(host.write_modes, [])
        self.assertFalse(any(path in host.files for path in (
            str(MASK_WRAPPER_PATH), str(SMOKE_WRAPPER_PATH), RUNNER_SUDOERS, RUNNER_SUDOERS_CANDIDATE,
        )))

    def test_runner_services_import_reads_no_file(self) -> None:
        program = (
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "with patch.object(Path, 'read_text', side_effect=AssertionError('unexpected file read')) as read:\n"
            "    import gideon.host.steps.services\n"
            "    read.assert_not_called()\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", program], cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_runner_mask_wrapper_constants_match_the_mask(self) -> None:
        from tools.mask import MASK_PATHS, SETUP_FAILURE_CODE

        self.assertEqual(MASK_WRAPPER_PATHS, MASK_PATHS)
        self.assertEqual(MASK_SETUP_FAILURE_CODE, SETUP_FAILURE_CODE)

    def test_runner_wrappers_are_root_owned_before_sudoers_and_extraction(self) -> None:
        host = self._runner_host(
            registered="off", service=True, installed_version="0.0.0",
            checks_installed_version="0.0.0",
        )
        wrappers = (
            (MASK_WRAPPER_PATH, mask_wrapper_text()),
            (SMOKE_WRAPPER_PATH, smoke_wrapper_text()),
        )
        for missing in (str(MASK_WRAPPER_PATH), str(SMOKE_WRAPPER_PATH), RUNNER_SUDOERS):
            del host.files[missing]
            del host.stats[missing]

        self.assertIsNone(GhRunnerStep().apply(context(host)))

        validation = host.calls.index((
            "run", (("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE), False)
        ))
        promotion = host.calls.index((
            "run", (("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS), True)
        ))
        self.assertLess(validation, promotion)
        for wrapper_path, expected in wrappers:
            with self.subTest(path=wrapper_path):
                path = str(wrapper_path)
                self.assertEqual(host.files[path], expected)
                self.assertIn((path, 0o755), host.write_modes)
                ordered = [
                    ("mkdir", (str(wrapper_path.parent), 0o755, True, True)),
                    ("write_text", (path, expected)),
                    ("chmod", (path, 0o755)),
                    ("chown", (path, 0, 0)),
                ]
                positions = [host.calls.index(operation) for operation in ordered]
                self.assertEqual(positions, sorted(positions))
                self.assertLess(positions[-1], validation)
        extractions = [
            index for index, call in enumerate(host.calls)
            if call[0] == "run" and isinstance(call[1], tuple) and call[1][0][:len(RUNNER_TAR)] == RUNNER_TAR
        ]
        self.assertEqual(len(extractions), 2)
        for extraction in extractions:
            self.assertLess(promotion, extraction)

    def test_runner_converged_wrappers_are_not_rewritten(self) -> None:
        for wrapper_path in (MASK_WRAPPER_PATH, SMOKE_WRAPPER_PATH):
            with self.subTest(path=wrapper_path):
                host = self._runner_host(registered="off", service=True)

                self.assertIsNone(GhRunnerStep().apply(context(host)))

                mutations = [
                    call for call in host.calls
                    if call[0] in {"write_text", "chmod", "chown"}
                    and isinstance(call[1], tuple) and call[1][0] == str(wrapper_path)
                ]
                self.assertEqual(mutations, [])

    def test_runner_sudoers_detects_drift_on_each_command_line(self) -> None:
        expected = RUNNER_SUDOERS_TEXT.splitlines()
        step = GhRunnerStep()
        for index in range(len(expected)):
            with self.subTest(line=index):
                host = self._runner_host(
                    registered="off", service=True, service_enabled=True, service_active=True
                )
                changed = expected.copy()
                changed[index] += " altered"
                host.files[RUNNER_SUDOERS] = "\n".join(changed) + "\n"

                result = step.check(context(host))

                self.assertEqual(result.disposition, Disposition.DRIFT)
                self.assertIn("differs from the runner's rules", result.detail)

    def test_workflow_sudo_commands_are_named_by_runner_sudoers(self) -> None:
        rules = [line.split("NOPASSWD: ", 1)[1] for line in RUNNER_SUDOERS_TEXT.splitlines()]
        relative = ".github/workflows/ci.yml"
        seen = 0
        for line in (ROOT / relative).read_text(encoding="utf-8").splitlines():
            if "sudo " not in line or line.lstrip().startswith("#"):
                continue
            command = re.split(r" (?:[12]?>|\|)", line.split("sudo ", 1)[1], maxsplit=1)[0]
            command = command.strip()
            seen += 1
            self.assertIn(command, rules, f"{relative} command has no exact sudoers rule: {command}")
        self.assertGreaterEqual(seen, 1)

        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        smoke = next(step for step in workflow["jobs"]["smoke"]["steps"] if step.get("name") == "Smoke on the sibling")
        self.assertEqual(smoke["run"].splitlines()[0], f'sudo {SMOKE_WRAPPER_PATH} 2>&1 | tee "$RUNNER_TEMP/smoke.txt"')

    def test_mask_wrapper_is_admitted_by_runner_sudoers(self) -> None:
        wrapped = wrap(
            (".venv/bin/pytest", "tests/test_host_import_boundary.py"),
            paths=("/etc/gideon",),
        )
        self.assertEqual(wrapped.argv, ("sudo", "-n", WRAPPER_PATH))
        self.assertEqual(WRAPPER_PATH, str(MASK_WRAPPER_PATH))
        rules = [line.split("NOPASSWD: ", 1)[1] for line in RUNNER_SUDOERS_TEXT.splitlines()]
        self.assertIn(WRAPPER_PATH, rules)
        self.assertNotIn("*", WRAPPER_PATH)

    def test_runner_sudoers_apply_validates_and_promotes_last(self) -> None:
        host = self._runner_host(
            registered="off", service=True, service_enabled=True, service_active=True
        )
        del host.files[RUNNER_SUDOERS]
        del host.stats[RUNNER_SUDOERS]
        step = GhRunnerStep()

        self.assertIsNone(step.apply(context(host)))

        operations = [
            call
            for call in host.calls
            if call[0] in {"write_text", "run", "chmod", "chown"}
            and (
                call[1] == (RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS_TEXT)
                or call[1] == (("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE), False)
                or call[1] == (("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS), True)
                or call[1] == (RUNNER_SUDOERS, 0o440)
                or call[1] == (RUNNER_SUDOERS, 0, 0)
            )
        ]
        self.assertEqual(
            [call[0] for call in operations],
            ["write_text", "run", "run", "chmod", "chown"],
        )
        self.assertEqual(host.files[RUNNER_SUDOERS], RUNNER_SUDOERS_TEXT)

    def test_runner_sudoers_visudo_failure_removes_candidate(self) -> None:
        host = self._runner_host(
            registered="off", service=True, service_enabled=True, service_active=True
        )
        del host.files[RUNNER_SUDOERS]
        del host.stats[RUNNER_SUDOERS]
        visudo = ("visudo", "-c", "-f", RUNNER_SUDOERS_CANDIDATE)
        host.commands[visudo] = subprocess.CompletedProcess(
            list(visudo), 1, "", "syntax error\n"
        )

        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))

        self.assertIn(RUNNER_SUDOERS_CANDIDATE, raised.exception.detail)
        self.assertIn("syntax error", raised.exception.detail)
        self.assertNotIn(RUNNER_SUDOERS_CANDIDATE, host.files)
        self.assertNotIn(
            ("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS),
            [command for command, _cwd, _env in host.runs],
        )

    def test_registered_runner_with_flag_but_inactive_service_drifts(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(registered="off", service=True, service_active=False))
        )
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("not enabled and active", result.detail)

    def test_registered_runner_without_a_service_drifts(self) -> None:
        result = GhRunnerStep().check(context(self._runner_host(registered="off")))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn(f"gideon: {RUNNER_INSTANCES[0].unit_file} is missing; gideon-checks: converged", result.detail)
        self.assertIn("answer: rootless Docker answers with the expected settings", result.detail)

    def test_registered_runner_with_active_but_disabled_service_drifts(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(registered="off", service=True, service_enabled=False))
        )
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("not enabled and active", result.detail)

    def test_migrated_settings_without_flag_trigger_reregistration_branch(self) -> None:
        host = self._runner_host(registered="off", runner_migrated="on", token=True)
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("registered with automatic updates on", result.detail)

    def test_runner_settings_byte_order_mark_is_stripped(self) -> None:
        host = self._runner_host(registered="off", runner_migrated=True, service=True)
        for path in ("/opt/gh-runner/.runner", "/opt/gh-runner/.runner_migrated"):
            self.assertTrue(host.files[path].startswith("\ufeff"), path)
        self.assertEqual(GhRunnerStep().check(context(host)).disposition, Disposition.CONVERGED)

    def test_runner_manifest_is_required(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(manifest=False))
        )
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("/opt/gh-runner/bin/Runner.Listener.deps.json is missing", result.detail)
        self.assertIn("extract the lock-pinned GitHub runner", result.fix)
        self.assertIn("hand them back to gh-runner", result.fix)

    def test_runner_manifest_without_listener_entry_is_unfixable(self) -> None:
        host = self._runner_host()
        host.files["/opt/gh-runner/bin/Runner.Listener.deps.json"] = (
            '{"targets": {"runner": {"Other.Library/1.0": {}}}}'
        )
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("Runner.Listener.deps.json", result.detail)
        self.assertIn("Runner.Listener --version", result.fix)

    def test_runner_version_behind_lock_drifts_naming_both_versions(self) -> None:
        result = GhRunnerStep().check(
            context(self._runner_host(installed_version="0.0.0"))
        )
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("0.0.0", result.detail)
        self.assertIn(HOST_LOCK.gh_runner.version, result.detail)

    def test_unparsable_runner_settings_are_unfixable(self) -> None:
        host = self._runner_host(registered=True)
        host.files["/opt/gh-runner/.runner"] = "not json"
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("config.sh remove --local", result.fix)

    def test_non_object_runner_settings_are_unfixable(self) -> None:
        host = self._runner_host(registered=True)
        host.files["/opt/gh-runner/.runner"] = "[]"
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("config.sh remove --local", result.fix)

    def test_busy_probe_failure_is_unfixable(self) -> None:
        host = self._runner_host(registered=True, token=True)
        pgrep = RUNNER_PGREP
        host.commands[pgrep] = subprocess.CompletedProcess(list(pgrep), 2, "", "error")
        result = GhRunnerStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.UNFIXABLE)
        self.assertIn("cannot tell whether a job is running", result.detail)
        self.assertIn("procps", result.fix)

    def test_missing_checks_folder_drifts_beside_converged_first_runner(self) -> None:
        host = self._runner_host(registered="off", service=True)
        host.stats.pop("/opt/gh-runner-checks")
        for path in list(host.files):
            if path.startswith("/opt/gh-runner-checks/"):
                del host.files[path]

        result = GhRunnerStep().check(context(host))

        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("gideon: converged", result.detail)
        self.assertIn("gideon-checks: /opt/gh-runner-checks is missing", result.detail)
        self.assertIn("Create /opt/gh-runner-checks", result.fix)

    def test_checks_registration_uses_its_name_and_leaves_first_untouched(self) -> None:
        host = self._runner_host(registered="off", service=True, checks_registered=False,
                                 checks_service=False, token=True)
        step = GhRunnerStep()

        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        self.assertIsNone(step.apply(context(host)))

        registrations = [run for run in host.runs if run[0] in (RUNNER_CONFIG_ARGV, RUNNER_CHECKS_CONFIG_ARGV)]
        self.assertEqual(len(registrations), 1)
        command, cwd, env = registrations[0]
        self.assertEqual(command, RUNNER_CHECKS_CONFIG_ARGV)
        self.assertEqual(cwd, Path("/opt/gh-runner-checks"))
        assert env is not None
        self.assertEqual(env[_RUNNER_TOKEN_VARIABLE], "token")
        self.assertFalse(any("token" in word for argv, _, _ in host.runs for word in argv))
        self.assertEqual(host.files["/opt/gh-runner-checks/.runner"], runner_settings_fixture("off"))
        self.assertNotIn("/etc/gideon/secrets/gh_runner_token", host.files)
        self.assertFalse(any(
            cwd == Path("/opt/gh-runner") for command, cwd, _ in host.runs
            if command[0] in {"chown", "tar", "runuser"}
        ))
        self.assertFalse(any(
            command[:2] in RUNNER_UNIT_ACTIONS and command[-1] == RUNNER_UNIT for command, _, _ in host.runs
        ))
        self.assertNotIn(str(RUNNER_INSTANCES[0].unit_file), [path for path, _ in host.write_modes])

    def test_two_registrations_share_one_token_until_the_last_succeeds(self) -> None:
        host = self._runner_host(token=True, checks_registered=False, checks_service=False)

        self.assertIsNone(GhRunnerStep().apply(context(host)))

        registrations = [argv for argv, _, _ in host.runs
                         if argv in (RUNNER_CONFIG_ARGV, RUNNER_CHECKS_CONFIG_ARGV)]
        self.assertEqual(registrations, [RUNNER_CONFIG_ARGV, RUNNER_CHECKS_CONFIG_ARGV])
        token_unlinks = [index for index, call in enumerate(host.calls)
                         if call == ("unlink", "/etc/gideon/secrets/gh_runner_token")]
        self.assertEqual(len(token_unlinks), 1)
        self.assertEqual(
            host.calls.count(("read_text", "/etc/gideon/secrets/gh_runner_token")), 1
        )
        second_config = host.calls.index(("run", (RUNNER_CHECKS_CONFIG_ARGV, False)))
        self.assertGreater(token_unlinks[0], second_config)
        self.assertNotIn("/etc/gideon/secrets/gh_runner_token", host.files)

    def test_refused_second_registration_keeps_first_and_the_token(self) -> None:
        host = self._runner_host(token=True, checks_registered=False, checks_service=False)
        host.commands[RUNNER_CHECKS_CONFIG_ARGV] = subprocess.CompletedProcess(
            list(RUNNER_CHECKS_CONFIG_ARGV), 1, "", "registration token expired\n"
        )

        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))

        self.assertIn("gideon-checks", raised.exception.detail)
        self.assertIn("registration token expired", raised.exception.detail)
        self.assertEqual(raised.exception.fix, _RUNNER_FRESH_TOKEN_FIX)
        self.assertIn("/opt/gh-runner/.runner", host.files)
        self.assertNotIn("/opt/gh-runner-checks/.runner", host.files)
        self.assertIn("/etc/gideon/secrets/gh_runner_token", host.files)
        self.assertNotIn(("unlink", "/etc/gideon/secrets/gh_runner_token"), host.calls)

    def test_busy_other_instance_does_not_block_extract(self) -> None:
        cases = (
            ("gideon", True, False, None, "0.0.0", "/opt/gh-runner-checks"),
            ("gideon-checks", False, True, "0.0.0", None, "/opt/gh-runner"),
        )
        for busy_name, first_busy, checks_busy, first_version, checks_version, moved_directory in cases:
            with self.subTest(busy=busy_name):
                host = self._runner_host(
                    registered="off", service=True, busy=first_busy, checks_busy=checks_busy,
                    installed_version=first_version, checks_installed_version=checks_version,
                )

                self.assertIsNone(GhRunnerStep().apply(context(host)))

                extracted = [(argv, cwd) for argv, cwd, _ in host.runs if argv[:len(RUNNER_TAR)] == RUNNER_TAR]
                self.assertEqual(len(extracted), 1)
                self.assertEqual(extracted[0][1], Path(moved_directory))
                moved = RUNNER_CHECKS_UNIT if first_busy else RUNNER_UNIT
                stops = [argv for argv, _, _ in host.runs if argv[:2] == ("systemctl", "stop")]
                self.assertEqual(stops, [("systemctl", "stop", moved)])

    def test_busy_first_runner_still_moves_stale_checks_runner(self) -> None:
        host = self._runner_host(
            registered="off", service=True, installed_version="0.0.0", busy=True,
            checks_installed_version="0.0.0",
        )

        with self.assertRaises(StepFailure) as raised:
            GhRunnerStep().apply(context(host))

        self.assertEqual(raised.exception.fix, _RUNNER_WAIT_FIX)
        self.assertIn("gideon", raised.exception.detail)
        self.assertIn("job is running", raised.exception.detail)
        commands = [argv for argv, _, _ in host.runs]
        self.assertNotIn(("systemctl", "stop", RUNNER_UNIT), commands)
        self.assertIn(("systemctl", "stop", RUNNER_CHECKS_UNIT), commands)
        self.assertTrue(any(
            argv[:len(RUNNER_TAR)] == RUNNER_TAR and cwd == Path("/opt/gh-runner-checks")
            for argv, cwd, _ in host.runs
        ))

    def test_pending_first_registration_does_not_hide_stopped_checks_service(self) -> None:
        host = self._runner_host(checks_service_active=False)
        step = GhRunnerStep()

        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)
        self.assertIsNone(step.apply(context(host)))

        starts = [argv for argv, _, _ in host.runs if argv[:2] == ("systemctl", "start")]
        self.assertEqual(starts, [("systemctl", "start", RUNNER_CHECKS_UNIT)])
        result = step.check(context(host))
        self.assertEqual(result.disposition, Disposition.PENDING_INPUT)
        self.assertIn("gideon: installed, unregistered", result.detail)
        self.assertIn("gideon-checks: converged", result.detail)
        self.assertIn("gh_runner_token", result.fix)

    def test_unreadable_checks_settings_do_not_hide_first_runner_repair(self) -> None:
        host = self._runner_host(registered="off", service=True, service_active=False)
        host.files["/opt/gh-runner-checks/.runner"] = "not json"
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.DRIFT)

        with self.assertRaises(StepFailure) as raised:
            step.apply(context(host))

        self.assertIn("gideon-checks", raised.exception.detail)
        self.assertIn("/opt/gh-runner-checks/config.sh remove --local", raised.exception.fix)
        commands = [argv for argv, _, _ in host.runs]
        self.assertIn(("systemctl", "start", RUNNER_UNIT), commands)
        self.assertNotIn(("systemctl", "start", RUNNER_CHECKS_UNIT), commands)

    def test_checks_folder_manifest_and_ownership_fixes_name_its_folder(self) -> None:
        for fault in ("folder", "manifest", "ownership"):
            with self.subTest(fault=fault):
                host = self._runner_host(registered="off", service=True)
                if fault == "folder":
                    host.stats.pop("/opt/gh-runner-checks")
                    for path in list(host.files):
                        if path.startswith("/opt/gh-runner-checks/"):
                            del host.files[path]
                elif fault == "manifest":
                    host.files["/opt/gh-runner-checks/bin/Runner.Listener.deps.json"] = "{}"
                else:
                    host.stats["/opt/gh-runner-checks"] = directory_stat(0o755, 0, 0)

                result = GhRunnerStep().check(context(host))

                self.assertIn("gideon: converged", result.detail)
                self.assertIn("gideon-checks:", result.detail)
                self.assertIn("/opt/gh-runner-checks", result.fix)

    def test_sudoers_is_promoted_before_either_runner_extracts(self) -> None:
        host = self._runner_host(
            registered="off", service=True, installed_version="0.0.0",
            checks_installed_version="0.0.0",
        )
        host.files[RUNNER_SUDOERS] = "old rules\n"

        self.assertIsNone(GhRunnerStep().apply(context(host)))

        promotion = host.calls.index((
            "run", (("mv", "-f", RUNNER_SUDOERS_CANDIDATE, RUNNER_SUDOERS), True)
        ))
        extractions = [index for index, call in enumerate(host.calls)
                       if call[0] == "run" and isinstance(call[1], tuple)
                       and call[1][0][:len(RUNNER_TAR)] == RUNNER_TAR]
        self.assertEqual(len(extractions), 2)
        self.assertLess(promotion, extractions[0])

    def test_runner_details_name_both_in_ok_and_would_apply_rows(self) -> None:
        host = self._runner_host(registered="off", service=True)
        step = GhRunnerStep()
        self.assertEqual(step.check(context(host)).disposition, Disposition.CONVERGED)
        self.assertIn("gideon and gideon-checks", step.check(context(host)).detail)
        host.files.pop(str(RUNNER_INSTANCES[1].unit_file))
        host.files["/etc/gideon/build-box"] = "build box\n"
        host.files[str(LOCK)] = LOCK.read_text(encoding="utf-8")
        host.files[str(MODELS)] = MODELS.read_text(encoding="utf-8")

        class DockerPrerequisite(Step):
            name = "docker-engine"

            def check(self, context: ProvisionContext) -> CheckResult:
                return CheckResult(Disposition.CONVERGED, "ready", "")

            def apply(self, context: ProvisionContext) -> None:
                return None

        class DiskPrerequisite(DockerPrerequisite):
            name = "disk-layout"

        args = type("Arguments", (), {"only": "gh-runner", "dry_run": True, "list": False})()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_provision(
                args, host=host, lock_path=LOCK,
                steps=[DockerPrerequisite(), DiskPrerequisite(), step],
            )
        self.assertEqual(code, 0)
        self.assertIn("gh-runner: would-apply", output.getvalue())
        self.assertIn("gideon: converged", output.getvalue())
        self.assertIn("gideon-checks:", output.getvalue())


class BaselineCheckPass(unittest.TestCase):
    def test_recorded_baseline_has_no_docker_source_and_engine_is_absent(self) -> None:
        host = baseline_host()
        site = context(host).site
        self.assertIsNotNone(site)
        assert site is not None
        self.assertEqual(site.docker_address_pool, "")
        self.assertFalse(
            any(path.startswith("/etc/apt/sources.list") for path in host.files)
        )
        result = DockerEngineStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertEqual(result.detail, "Docker is not installed")

    def test_recorded_baseline_has_expected_non_site_dispositions(self) -> None:
        # The recorded post-reinstall box still has no observability homes;
        # disk-layout's first pass therefore remains drift.
        expected = {
            "platform": Disposition.CONVERGED,
            "wait-online": Disposition.DRIFT,
            "host-tools": Disposition.DRIFT,
            "gideon-command": Disposition.DRIFT,
            "service-user": Disposition.DRIFT,
            "csa-accounts": Disposition.UNFIXABLE,
            "disk-layout": Disposition.DRIFT,
            "nvidia-driver": Disposition.DRIFT,
            "nvidia-toolkit": Disposition.PENDING_INPUT,
            "docker-engine": Disposition.DRIFT,
            # The installer's periodic triggers already meet the need.
            "unattended-upgrades": Disposition.CONVERGED,
            "secrets-dirs": Disposition.DRIFT,
            "backup-keypair": Disposition.DRIFT,
            "age-recipient": Disposition.DRIFT,
            "age-identity": Disposition.DRIFT,
            "kvm": Disposition.DRIFT,
            "registry": Disposition.DRIFT,
            "gh-runner": Disposition.DRIFT,
            "archive-tools": Disposition.DRIFT,
            "session-hook": Disposition.DRIFT,
            "browser-env": Disposition.UNFIXABLE,
            "dev-wrappers": Disposition.UNFIXABLE,
            "dev-account": Disposition.UNFIXABLE,
            "roots-wall": Disposition.CONVERGED,
        }
        host = baseline_host()
        for step in STEPS:
            if step.needs_site:
                continue
            result = step.check(context(host))
            self.assertEqual(result.disposition, expected[step.name], step.name)

    def test_recorded_baseline_disk_replay_sees_the_new_home_after_user_convergence(self) -> None:
        host = baseline_host()
        host.commands[("getent", "passwd", "gideon")] = completed(
            ("getent", "passwd", "gideon"),
            "gideon:x:998:998::/nonexistent:/usr/sbin/nologin\n",
        )
        host.stats.update(
            {
                f"/data/{name}": directory_stat(0o755, 998, 998)
                for name in (
                    "fast",
                    "bulk",
                    "work",
                    "models",
                    "registry",
                    "acceptance",
                )
            }
        )
        host.stats[OWUI_DATA_DIR] = directory_stat(0o700)
        host.stats[str(importwalk.IMPORT_HOME)] = directory_stat(0o700)
        host.stats[backupset.STAGING] = directory_stat(0o750, _GIDEON_UID, _GIDEON_GID)
        host.stats[DRILL_ROOT] = directory_stat(0o700)
        host.stats[CI_ROOT] = directory_stat(0o755)
        host.stats["/data/bulk/cas"] = directory_stat(0o2770, 998, 998)
        host.stats[str(worker.SNAPSHOTS_ROOT)] = directory_stat(worker.DIR_MODE, 998, 998)
        host.stats[str(worker.WORK_ROOT)] = directory_stat(worker.DIR_MODE, 998, 998)
        host.stats[QDRANT_DATA_ROOT] = directory_stat(0o750, 998, 998)
        host.stats[QDRANT_SNAPSHOTS_ROOT] = directory_stat(0o750, 998, 998)
        host.stats[OPENSEARCH_DATA_ROOT] = directory_stat(
            0o700, OPENSEARCH_UID, OPENSEARCH_GID
        )
        host.stats[OPENSEARCH_SNAPSHOTS_ROOT] = directory_stat(
            0o700, OPENSEARCH_UID, OPENSEARCH_GID
        )
        result = DiskLayoutStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn(str(parse.PARSE_SPOOL_ROOT), result.detail)
        host.stats[str(parse.PARSE_SPOOL_ROOT)] = directory_stat(parse.PARSE_SPOOL_ROOT_MODE)
        for directory in (*parse.parse_spool_paths(), parse.PARSE_CLIENT_DIRECTORY):
            host.stats[str(directory)] = directory_stat(parse.PARSE_PRIVATE_DIR_MODE, parse.PARSE_UID, parse.PARSE_GID)
        result = DiskLayoutStep().check(context(host))
        self.assertEqual(result.disposition, Disposition.DRIFT)
        self.assertIn("/data/observability", result.detail)

    def test_site_steps_pass_through_runner_when_site_is_missing(self) -> None:
        host = baseline_host()
        args = type("Arguments", (), {"only": None, "dry_run": True, "list": False})()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            run_provision(
                args,
                host=host,
                lock_path=LOCK,
                site_path="/etc/gideon/site.yaml",
            )
        report = stdout.getvalue()
        for name in ("egress-proxy", "firewall", "time-sync", "timezone"):
            self.assertIn(f"{name}: blocked", report)

    def test_site_steps_have_recorded_dispositions_with_example_site(self) -> None:
        host = baseline_host()
        expected = {
            "egress-proxy": Disposition.CONVERGED,
            "firewall": Disposition.DRIFT,
            "time-sync": Disposition.DRIFT,
            "timezone": Disposition.DRIFT,
        }
        for step in STEPS:
            if step.name in expected:
                result = step.check(context(host))
                self.assertEqual(result.disposition, expected[step.name], step.name)


class DevWrapperHost(FakeHost):
    """Directory entries and link text survive interrupted calls in this fake."""

    tag = "v9875.1.0"
    commit = "c" * 40
    owner = "example-owner"
    home = wrappers.SNAPSHOT_HOME
    current = home / "current"
    old = home / "old-copy"
    outside = Path("/opt/example-outside")
    head = ("rev-parse", "--verify", "HEAD^{commit}")
    tags = ("for-each-ref", "--points-at", commit, "--format=%(objecttype)%09%(refname:strip=2)", "refs/tags")
    status = ("status", "--porcelain", "--untracked-files=no")
    verify = ("-c", f"gpg.ssh.allowedSignersFile={INSTALL_HOME / releasetag.RELEASE_SIGNERS}", "verify-tag", tag)

    @classmethod
    def git(cls, *words: str) -> tuple[str, ...]:
        return ("sudo", "-u", cls.owner, "git", *words)

    def __init__(self, *, old_copy: bool = True) -> None:
        passwd = ("getent", "passwd", "12345")
        super().__init__(commands={
            passwd: completed(passwd, f"{self.owner}:x:12345:12345::/home/example:/bin/sh\n"),
            self.git(*self.head): completed(self.git(*self.head), self.commit + "\n"),
            self.git(*self.tags): completed(self.git(*self.tags), f"tag\t{self.tag}\n"),
            self.git(*self.status): completed(self.git(*self.status)),
            self.git(*self.verify): completed(self.git(*self.verify), "example verified\n"),
        }, stats={str(INSTALL_HOME): directory_stat(0o755, 12345, 12345),
                  str(self.outside): directory_stat(0o755, 12345, 12345)},
            files={str(INSTALL_HOME / releasetag.RELEASE_SIGNERS): "example signers"})
        self.links: dict[str, str] = {}
        self.operations: list[tuple[str, str]] = []
        self.fail_after: int | None = None
        self.fail_tool: str | None = None
        self.tracked_link = False
        self.without_sibling = False
        self.seed_file(self.outside / "keep", "outside survives")
        if old_copy:
            self.stats[str(self.home)] = directory_stat(0o755)
            self.stats[str(self.old)] = directory_stat(0o755)
            self.seed_file(self.old / wrappers.MARKER, "v9875.0.0\n" + "d" * 40 + "\n")
            for entry in wrappers._ENTRYPOINTS:
                for parent in entry.parents[:-1]:
                    self.stats[str(self.old / parent)] = directory_stat(0o755)
                self.seed_file(self.old / entry, "example old entry point")
            self.seed_link(self.current, self.old.name)
            leftover = self.home / "interrupted-copy"
            self.stats[str(leftover)] = directory_stat(0o700)
            self.seed_link(leftover / "outside-link", str(self.outside))
            for spec in wrappers.WRAPPERS:
                self.seed_file(wrappers.WRAPPER_HOME / spec.name, "example outdated wrapper", mode=0o755)

    def seed_file(self, path: Path, text: str, mode: int = 0o644) -> None:
        self.files[str(path)] = text
        self.stats[str(path)] = file_stat(mode, 0, 0)

    def seed_link(self, path: Path, target: str) -> None:
        self.links[str(path)] = target
        self.stats[str(path)] = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def lstat(self, path: PathLike) -> os.stat_result:
        return self.stat(path)

    def listdir(self, path: PathLike) -> list[str]:
        return sorted(Path(key).name for key in self.stats if Path(key).parent == Path(path))

    def changed(self, action: str, path: PathLike) -> None:
        self.operations.append((action, os.fspath(path)))
        if len(self.operations) == self.fail_after:
            raise InterruptedError(f"example interruption after {action}")

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        key = os.fspath(path)
        if key in self.stats:
            if exist_ok and stat.S_ISDIR(self.stats[key].st_mode):
                return
            raise FileExistsError(key)
        self.stats[key] = directory_stat(mode)
        self.changed("mkdir", path)

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        self.links.pop(os.fspath(path), None)
        self.seed_file(Path(path), text, mode)
        self.changed("write", path)

    def chmod(self, path: PathLike, mode: int) -> None:
        details = list(self.stat(path))
        details[0] = stat.S_IFMT(self.stat(path).st_mode) | mode
        self.stats[os.fspath(path)] = os.stat_result(details)
        self.changed("chmod", path)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        details = list(self.stat(path))
        details[4:6] = [uid, gid]
        self.stats[os.fspath(path)] = os.stat_result(details)
        self.changed("chown", path)

    def run(self, argv: Command, *, check: bool = False, input: str | None = None,
            cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        tool = "bundle" if command[0] == "/bin/sh" else Path(command[0]).name
        if tool in {"git", "prlimit"} and command[0] != "sudo":
            return self.private_git(command, cwd, env)
        if tool not in {"bundle", "chown", "chmod", "ln", "mv", "rm", "readlink", "find"}:
            return super().run(argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough)
        self.runs.append((command, cwd, env))
        if self.fail_tool == tool:
            return subprocess.CompletedProcess(command, 1, "", "example child failed")
        if tool == "find":
            assert command[2:] == ("(", "!", "-type", "f", "!", "-type", "d", "-o", "!", "-uid", "0", "-o",
                                   "!", "-gid", "0", "-o", "-perm", "/022", ")", "-print", "-quit")
            found = next((key for key, facts in sorted(self.stats.items())
                          if Path(command[1]) in (Path(key), *Path(key).parents)
                          and ((facts.st_uid, facts.st_gid) != (0, 0)
                               or stat.S_ISLNK(facts.st_mode) or facts.st_mode & 0o022)), "")
            return completed(command, found and found + "\n")
        path = Path(command[-1])
        if tool == "readlink":
            return completed(command, self.links[str(path)] + "\n")
        if tool == "bundle":
            path = Path(command[4])
            assert cwd == INSTALL_HOME
            assert command[5:] == ("sudo", "-u", self.owner, "/usr/bin/prlimit",
                                   f"--fsize={releasetag.MAX_BUNDLE_BYTES}:{releasetag.MAX_BUNDLE_BYTES}",
                                   "--", "git", "bundle", "create", "-", f"refs/tags/{self.tag}")
            assert command[2] == 'umask 077; bundle=$1; shift; exec "$@" > "$bundle"'
            assert env == releasetag.ROOT_GIT_ENV
            assert path.parent.parent == self.home and stat.S_IMODE(self.stat(path.parent).st_mode) == 0o700
            self.seed_file(path, "example bundle", mode=0o600)
        elif tool in {"chown", "chmod"}:
            assert command[1:-2] == (("-hR", "-P", "root:root") if tool == "chown" else ("-R", "u=rwX,go=rX"))
            for key, facts in list(self.stats.items()):
                if Path(key) == path or path in Path(key).parents:
                    values = list(facts)
                    if tool == "chown":
                        values[4:6] = [0, 0]
                    elif not stat.S_ISLNK(facts.st_mode):
                        values[0] = stat.S_IFMT(facts.st_mode) | (0o755 if stat.S_ISDIR(facts.st_mode) else 0o644)
                    self.stats[key] = os.stat_result(values)
        elif tool == "ln":
            assert command[1:3] == ("-s", "--") and "/" not in command[-2]
            self.seed_link(path, command[-2])
        elif tool == "mv":
            assert command[1:3] == ("-T", "--") and path == self.current
            source = command[-2]
            assert source in self.links
            self.seed_link(path, self.links.pop(source))
            del self.stats[source]
        elif tool == "rm":
            assert path.parent == self.home and stat.S_ISDIR(self.stat(path).st_mode)
            for key in list(self.stats):
                if Path(key) == path or path in Path(key).parents:
                    del self.stats[key]
                    self.files.pop(key, None)
                    self.links.pop(key, None)
        self.changed(tool, path)
        return completed(command)


    def private_git(self, command: tuple[str, ...], cwd: PathLike | None,
                    env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
        self.runs.append((command, cwd, env))
        assert cwd is not None and Path(cwd).is_relative_to(self.home) and cwd != INSTALL_HOME
        assert env is not None and all(env[key] == value for key, value in releasetag.ROOT_GIT_ENV.items())
        assert all(env.get(key) == value for key, value in siblingtree.NO_AUTO_MAINTENANCE.items())
        words = command[1:] if command[0] == "/usr/bin/git" else command[4:]
        tool = next(word for word in words if not word.startswith("-") and "=" not in word)
        if self.fail_tool == tool:
            return subprocess.CompletedProcess(command, 1, "", "example child failed")
        ref = f"refs/tags/{self.tag}"
        if words[:2] == ("bundle", "list-heads"):
            return completed(command, f"{self.commit} {ref}\n")
        if tool == "init":
            path = Path(words[-1])
            self.stats[str(path)] = directory_stat(0o700)
            self.changed("init", path)
        elif tool == "fetch":
            assert words[:6] == ("-c", "transfer.fsckObjects=true", "-c", "fetch.unpackLimit=1",
                                 "-c", "transfer.unpackLimit=1")
            self.changed("fetch", cwd)
        elif tool == "cat-file":
            return completed(command, "tag\n")
        elif tool == "for-each-ref":
            return completed(command, self.tag + "\0-----BEGIN SSH SIGNATURE-----\nexample\n")
        elif tool == "verify-tag":
            return completed(command)
        elif tool == "rev-parse":
            return completed(command, self.commit + "\n")
        elif tool == "read-tree":
            assert env.get("GIT_INDEX_FILE") == str(Path(cwd).parent / "index")
            self.seed_file(Path(env["GIT_INDEX_FILE"]), "example index", mode=0o600)
            self.changed("read-tree", cwd)
        elif tool == "ls-files":
            paths = [path for path in wrappers._ENTRYPOINTS
                     if not self.without_sibling or str(path) != "tools/cistack/__main__.py"]
            listing = "".join(f"100644 {self.commit} 0\t{path}\0" for path in paths)
            if self.tracked_link:
                listing += f"120000 {self.commit} 0\tgideon/example.py\0"
            return completed(command, listing)
        elif tool == "checkout-index":
            assert env.get("GIT_INDEX_FILE") == str(Path(cwd).parent / "index")
            path = Path(words[-1].removeprefix("--prefix="))
            for entry in wrappers._ENTRYPOINTS:
                for parent in reversed(entry.parents[:-1]):
                    self.stats[str(path / parent)] = directory_stat(0o700)
                self.seed_file(path / entry, "example entry point", mode=0o600)
            self.changed("checkout-index", path)
        else:
            raise AssertionError(command)
        return completed(command)


class DevWrappersStepTests(unittest.TestCase):
    step = wrappers.DevWrappersStep()

    def check(self, host: DevWrapperHost) -> CheckResult:
        return self.step.check(context(host, no_site=True))

    def apply(self, host: DevWrapperHost) -> str | None:
        return self.step.apply(context(host, no_site=True))

    def assert_converged(self, host: DevWrapperHost) -> Path:
        result = self.check(host)
        self.assertEqual(result.disposition, Disposition.CONVERGED, result)
        self.assertIn(host.tag, result.detail)
        name = host.links[str(host.current)]
        target = host.home / name
        self.assertTrue(target.name.startswith("tree-"))
        self.assertEqual(set(host.listdir(host.home)), {"current", target.name})
        self.assertEqual(host.files[str(target / wrappers.MARKER)], f"{host.tag}\n{host.commit}\n")
        for spec in wrappers.WRAPPERS:
            path = wrappers.WRAPPER_HOME / spec.name
            self.assertEqual(host.files[str(path)], wrappers.wrapper_text(spec))
            details = host.stat(path)
            self.assertEqual((stat.S_IMODE(details.st_mode), details.st_uid, details.st_gid), (0o755, 0, 0))
        self.assertEqual(host.files[str(host.outside / "keep")], "outside survives")
        self.assertEqual(host.stat(host.outside).st_uid, 12345)
        before = list(host.operations)
        self.assertIsNone(self.apply(host))
        self.assertEqual(host.operations, before)
        return target

    def test_install_and_order(self) -> None:
        self.assertEqual({spec.grammar for spec in wrappers.WRAPPERS},
                         {"tables-read", "window-show", "logs", "locks", "ci-up", "ci-smoke", "ci-down", "ci-turns", "ci-eval-run", "ci-sample-build", "ci-program", "status",
                          "apply", "render-diff", "host-provision", "upgrade",
                          "journal-starts", "nightly-rows", "containers", "log-counts", "nightly-stop", "nightly-start",
                          "rendered", "engine-verify", "eval-pair", "eval-reference", "eval-run", "eval-cross-judge",
                          "judgments-holes", "panel-packets", "panel-intake", "turns",
                          "boards", "turns-browser", "acceptance"})
        self.assertEqual(len(wrappers.WRAPPERS), 35)
        host = DevWrapperHost()
        self.assertEqual(self.check(host).disposition, Disposition.DRIFT)
        announcement = self.apply(host)
        self.assertIn(host.tag, announcement or "")
        self.assertIn(str(wrappers.WRAPPER_HOME), announcement or "")
        target = self.assert_converged(host)
        events = host.operations
        def event(action: str, path: Path) -> int:
            return events.index((action, str(path)))
        bundle = next(i for i, (action, _) in enumerate(events) if action == "bundle")
        self.assertLess(event("rm", host.home / "interrupted-copy"), bundle)
        self.assertLess(bundle, event("checkout-index", target))
        self.assertLess(event("checkout-index", target), event("write", target / wrappers.MARKER))
        self.assertLess(event("write", target / wrappers.MARKER), event("mv", host.current))
        for spec in wrappers.WRAPPERS:
            path = wrappers.WRAPPER_HOME / spec.name
            self.assertLess(event("mv", host.current), event("write", path))
            self.assertLess(event("write", path), event("rm", host.old))
        self.assertTrue(all(cwd == INSTALL_HOME for command, cwd, _ in host.runs if command[0] in {"sudo", "/bin/sh"}))

    def test_every_interrupted_write_is_repaired(self) -> None:
        finished = DevWrapperHost()
        self.apply(finished)
        for index, (action, _) in enumerate(finished.operations, 1):
            with self.subTest(index=index, action=action):
                host = DevWrapperHost()
                host.fail_after = index
                with self.assertRaises(StepFailure):
                    self.apply(host)
                if not any(kind == "mv" for kind, _ in host.operations):
                    self.assertEqual(host.links[str(host.current)], host.old.name)
                    self.assertIn(str(host.old / wrappers.MARKER), host.files)
                else:
                    target = host.home / host.links[str(host.current)]
                    self.assertEqual(host.files[str(target / wrappers.MARKER)], f"{host.tag}\n{host.commit}\n")
                host.fail_after = None
                self.apply(host)
                self.assert_converged(host)

    def test_child_failures_refuse_before_publishing_a_new_copy(self) -> None:
        for tool in ("rm", "bundle", "init", "fetch", "cat-file", "for-each-ref", "verify-tag", "rev-parse", "read-tree", "ls-files", "checkout-index", "chown", "chmod", "ln", "mv", "readlink"):
            with self.subTest(tool=tool):
                host = DevWrapperHost()
                host.fail_tool = tool
                with self.assertRaises(StepFailure) as failure:
                    self.apply(host)
                self.assertIn("example child failed", failure.exception.detail)
                self.assertIn("host provision --only dev-wrappers", failure.exception.fix)
                self.assertEqual(host.links[str(host.current)], host.old.name)
                host.fail_tool = None
                self.apply(host)
                self.assert_converged(host)

    def test_a_tracked_link_is_never_published(self) -> None:
        host = DevWrapperHost()
        host.tracked_link = True
        with self.assertRaises(StepFailure) as failure:
            self.apply(host)
        self.assertIn("unsafe entry", failure.exception.detail)
        self.assertEqual(host.links[str(host.current)], host.old.name)
        self.assertFalse(any(action == "mv" for action, _ in host.operations))

    def test_a_tree_without_the_sibling_entry_is_never_published(self) -> None:
        host = DevWrapperHost()
        host.without_sibling = True
        with self.assertRaises(StepFailure) as failure:
            self.apply(host)
        self.assertIn("required entry point", failure.exception.detail)
        self.assertEqual(host.links[str(host.current)], host.old.name)
        self.assertFalse(any(action == "mv" for action, _ in host.operations))

    def test_each_copy_or_wrapper_drift_converges(self) -> None:
        faults: list[tuple[str, Path | None]] = [
            (fault, None) for fault in ("home mode", "home owner", "missing current", "current directory", "marker", "marker missing",
                                      "copy mode", "copy owner", "entry missing", "sibling entry missing", "turns entry missing", "entry link",
                                      "inner directory writable", "inner file owner", "inner link", "leftover")
        ]
        faults.extend((fault, wrappers.WRAPPER_HOME / spec.name) for spec in wrappers.WRAPPERS
                      for fault in ("wrapper text", "wrapper mode", "wrapper owner", "wrapper missing", "wrapper link"))
        for fault, wrapper in faults:
            with self.subTest(fault=fault, wrapper=wrapper):
                host = DevWrapperHost(old_copy=False)
                self.assertEqual(self.check(host).disposition, Disposition.DRIFT)
                self.apply(host)
                target = self.assert_converged(host)
                host.operations.clear()
                if fault == "home mode":
                    host.stats[str(host.home)] = directory_stat(0o700)
                elif fault == "home owner":
                    host.stats[str(host.home)] = directory_stat(0o755, 12345, 0)
                elif fault in {"missing current", "current directory"}:
                    del host.links[str(host.current)]
                    del host.stats[str(host.current)]
                    if fault == "current directory":
                        host.stats[str(host.current)] = directory_stat(0o755)
                elif fault == "marker":
                    host.files[str(target / wrappers.MARKER)] = f"{host.tag}\n{'e' * 40}\n"
                elif fault == "marker missing":
                    del host.stats[str(target / wrappers.MARKER)]
                    del host.files[str(target / wrappers.MARKER)]
                elif fault == "copy mode":
                    host.stats[str(target)] = directory_stat(0o700)
                elif fault == "copy owner":
                    host.stats[str(target)] = directory_stat(0o755, 12345, 0)
                elif fault == "entry missing":
                    del host.stats[str(target / "gideon/__main__.py")]
                    del host.files[str(target / "gideon/__main__.py")]
                elif fault == "sibling entry missing":
                    del host.stats[str(target / "tools/cistack/__main__.py")]
                    del host.files[str(target / "tools/cistack/__main__.py")]
                elif fault == "turns entry missing":
                    del host.stats[str(target / "tools/turns/__main__.py")]
                    del host.files[str(target / "tools/turns/__main__.py")]
                elif fault == "entry link":
                    host.seed_link(target / "gideon/__main__.py", str(host.outside / "keep"))
                elif fault == "inner directory writable":
                    host.stats[str(target / "gideon")] = directory_stat(0o777)
                elif fault == "inner file owner":
                    host.stats[str(target / "gideon/__main__.py")] = file_stat(0o644, 12345, 0)
                elif fault == "inner link":
                    host.seed_link(target / "gideon/example.py", str(host.outside / "keep"))
                elif wrapper is not None:
                    if fault == "wrapper text":
                        host.files[str(wrapper)] = "changed"
                    elif fault == "wrapper mode":
                        host.stats[str(wrapper)] = file_stat(0o700, 0, 0)
                    elif fault == "wrapper owner":
                        host.stats[str(wrapper)] = file_stat(0o755, 12345, 0)
                    elif fault == "wrapper missing":
                        del host.stats[str(wrapper)]
                        del host.files[str(wrapper)]
                    else:
                        host.seed_link(wrapper, str(host.outside / "keep"))
                else:
                    host.stats[str(host.home / "leftover")] = directory_stat(0o700)
                self.assertEqual(self.check(host).disposition, Disposition.DRIFT)
                self.apply(host)
                updated = self.assert_converged(host)
                if fault.startswith(("wrapper", "home")) or fault == "leftover":
                    self.assertEqual(updated, target)
                    self.assertFalse(any(action == "bundle" for action, _ in host.operations))
                else:
                    self.assertNotEqual(updated, target)

    def test_legacy_copy_names_are_drift(self) -> None:
        for name in ("release-example", "other-copy"):
            with self.subTest(name=name):
                host = DevWrapperHost()
                self.apply(host)
                target = self.assert_converged(host)
                renamed = host.home / name
                def rename_entries[T](mapping: dict[str, T], target: Path = target, renamed: Path = renamed) -> None:
                    for key in list(mapping):
                        if Path(key).is_relative_to(target):
                            mapping[str(renamed / Path(key).relative_to(target))] = mapping.pop(key)
                rename_entries(host.stats)
                rename_entries(host.files)
                rename_entries(host.links)
                host.seed_link(host.current, name)
                self.assertEqual(self.check(host).disposition, Disposition.DRIFT)
                self.apply(host)
                self.assertNotEqual(self.assert_converged(host), renamed)

    def test_unreadable_sibling_program_is_unfixable_before_writes(self) -> None:
        host = DevWrapperHost()
        with TemporaryDirectory() as temp, patch.object(wrappers.siblingtree, "__file__", temp):
            reading = self.check(host)
            self.assertEqual(reading.disposition, Disposition.UNFIXABLE, reading)
            self.assertIn("cannot read the release's sibling wrapper source", reading.detail)
            self.assertIn("Restore the sibling wrapper source", reading.fix)
            with self.assertRaises(StepFailure) as failure:
                self.apply(host)
            self.assertEqual(failure.exception.detail, reading.detail)
            self.assertEqual(host.operations, [])

    def test_unreadable_harness_program_is_unfixable_before_writes(self) -> None:
        host = DevWrapperHost()
        with TemporaryDirectory() as temp, patch.object(wrappers.harnesswrap, "__file__", temp):
            reading = self.check(host)
            self.assertEqual(reading.disposition, Disposition.UNFIXABLE)
            self.assertIn("cannot read the release's harness wrapper source", reading.detail)
            self.assertIn("Restore the harness wrapper source", reading.fix)
            with self.assertRaises(StepFailure):
                self.apply(host)
            self.assertEqual(host.operations, [])

    def test_outside_and_noncanonical_current_links_are_replaced(self) -> None:
        for link in (str(DevWrapperHost.outside), "../example-outside", "./old-copy", str(DevWrapperHost.home / "../example-outside")):
            with self.subTest(link=link):
                host = DevWrapperHost()
                host.seed_link(host.current, link)
                self.apply(host)
                self.assert_converged(host)

    def test_absolute_current_to_a_valid_direct_directory_is_accepted(self) -> None:
        host = DevWrapperHost(old_copy=False)
        self.apply(host)
        target = self.assert_converged(host)
        host.seed_link(host.current, str(target))
        self.assertEqual(self.check(host).disposition, Disposition.CONVERGED)
        host.operations.clear()
        self.assertIsNone(self.apply(host))
        self.assertEqual(host.operations, [])

    def test_foreign_entries_and_non_directory_home_refuse_before_writes(self) -> None:
        for fault in ("file", "link", "current file", "home file", "home link"):
            with self.subTest(fault=fault):
                host = DevWrapperHost()
                path = host.home if fault.startswith("home") else host.current if fault == "current file" else host.home / "foreign"
                if fault.endswith("link"):
                    host.seed_link(path, str(host.outside))
                else:
                    host.links.pop(str(path), None)
                    host.seed_file(path, "foreign survives")
                before = (dict(host.files), dict(host.stats), dict(host.links))
                self.assertEqual(self.check(host).disposition, Disposition.UNFIXABLE)
                self.assertIn(str(path), self.check(host).detail)
                with self.assertRaises(StepFailure):
                    self.apply(host)
                self.assertEqual(host.operations, [])
                self.assertEqual((host.files, host.stats, host.links), before)

    def test_install_release_is_read_again_and_unfixable_states_refuse_before_writes(self) -> None:
        for fault in ("missing checkout", "owner", "no tag", "two tags", "head failure", "dirty", "status failure", "signature", "missing signers"):
            with self.subTest(fault=fault):
                host = DevWrapperHost()
                self.assertEqual(self.check(host).disposition, Disposition.DRIFT)
                if fault == "missing checkout":
                    del host.stats[str(INSTALL_HOME)]
                elif fault == "missing signers":
                    del host.files[str(INSTALL_HOME / releasetag.RELEASE_SIGNERS)]
                else:
                    argv, code, stdout = {
                        "owner": (("getent", "passwd", "12345"), 2, ""),
                        "no tag": (host.git(*host.tags), 0, ""),
                        "two tags": (host.git(*host.tags), 0, f"tag\t{host.tag}\ntag\tv9875.2.0\n"),
                        "head failure": (host.git(*host.head), 127, ""),
                        "dirty": (host.git(*host.status), 0, " M example.txt\n"),
                        "status failure": (host.git(*host.status), 127, ""),
                        "signature": (host.git(*host.verify), 1, ""),
                    }[fault]
                    host.commands[argv] = subprocess.CompletedProcess(argv, code, stdout, "")
                reading = self.check(host)
                self.assertEqual(reading.disposition, Disposition.UNFIXABLE, reading)
                self.assertIn("host provision --only dev-wrappers", reading.fix)
                with self.assertRaises(StepFailure):
                    self.apply(host)
                self.assertEqual(host.operations, [])
