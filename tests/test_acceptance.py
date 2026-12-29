"""Acceptance harness contracts over fake Host and Fetcher seams."""

import ast
import base64
import contextlib
import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import unittest
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import Mock, call, patch

import yaml  # type: ignore[import-untyped]

from gideon.host import (
    acceptancewrap,
    backuproots,
    backupset,
    cas,
    derivedstores,
    report,
    secrets,
    stack,
    stages,
    sysio,
)
from gideon.host import install as host_install
from gideon.host import restore as host_restore
from gideon.host import site as host_site
from gideon.host.apply import PRINT_ONCE_SUFFIX
from gideon.host.checks import Severity
from gideon.host.checks.network import NtpCheck
from gideon.host.checks.services import LdapCheck
from gideon.host.corpus.lockfile import read_lockfile_directory
from gideon.host.index import level
from gideon.host.lock import load_host_lock
from gideon.host.render.engine import MODEL_SERVERS
from gideon.host.render.pgbackrest import (
    CIPHER_REPOSITORY_ROOT,
    PLAIN_REPOSITORY_ROOT,
    REPOSITORY_PASSPHRASE_NAME,
)
from gideon.host.report import Problem, StageResult, stage_line
from gideon.host.steps.services import acceptance_image_path
from gideon.host.steps.site_dirs import AGE_IDENTITY_PATH
from gideon.host.sysio import Command, PathLike
from tools.acceptance import domain, fullrestore, image, rehearsal, seed, services, vm
from tools.acceptance.cli import main
from tools.acceptance.context import (
    DEFAULT_RESTORE_VM_NAME,
    DEFAULT_VM_NAME,
    HARNESS_ROOT,
    HarnessContext,
    RunSpec,
    ServiceMaterial,
    SinkFactory,
    SinkLike,
    StandInFactory,
)
from tools.acceptance.run import (
    COTENANT_AFTER_IDENTIFIERS,
    COTENANT_BEFORE_IDENTIFIERS,
    FULL_RESTORE_IDENTIFIERS,
    FULL_RESTORE_STAGES,
    PAIR_AFTER_IDENTIFIERS,
    PAIR_BEFORE_IDENTIFIERS,
    STAGE_IDENTIFIERS,
    STAGES,
)
from tools.pinwatch.fetch import FetchError, Response

ROOT = Path(__file__).resolve().parent.parent
WORKER_ROW = "worker-verify: ok — worker verify completed"
REHEARSAL_LEG = f"{WORKER_ROW}\nupgrade: ok — complete\n"
ENGINE_SKIP_ROW = stage_line(
    StageResult("engine-verify", True, host_install.ENGINE_VERIFY_SKIPPED_DETAIL, "")
)
STORE_ROW = next(root for root in backupset.inventory_roots("/repo") if root.kind is backupset.RootKind.STORE)
SITE = ROOT / "config/site.example.yaml"
TEMPLATE = ROOT / "tools/acceptance/domain.xml.tmpl"
LOCK = ROOT / "host.lock"
LOCK_RESULT = load_host_lock(LOCK)
assert LOCK_RESULT.lock is not None
HOST_LOCK = LOCK_RESULT.lock
IMAGE = acceptance_image_path(HOST_LOCK)
IMAGE_CHECKSUM = HOST_LOCK.acceptance_vm_image.sha256
CHECKOUT = Path("/repo")
OUT = Path("/tmp/acceptance-out")
RUN_DIR = HARNESS_ROOT / "test-vm"
TOOL_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("virsh", "--version"),
    ("qemu-img", "--version"),
    ("guestfish", "--version"),
    ("virt-customize", "--version"),
    ("cloud-localds", "--version"),
    ("openssl", "version"),
    ("ssh", "-V"),
    ("git", "--version"),
)
NETWORK = (
    "Name: default\n"
    "Active: yes\n"
    "Autostart: yes\n"
)
RESOLVED = "a" * 40
TRUST_COMMIT = "b" * 40
# Every git call on the box's checkout names it safe: the harness runs as root
# over a CSA-owned tree and never runs git as that owner.
REV_PARSE = ("git", "-c", f"safe.directory={CHECKOUT}", "rev-parse", "--verify", "HEAD^{commit}")


def completed(
    argv: Sequence[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


class FakeFetcher:
    """Return one HTTP answer, or refuse the registry transport."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        method: str = "GET",
    ) -> Response:
        del headers, method
        self.calls.append(url)
        if self.fail:
            raise FetchError(url, "connection refused")
        return Response(503, {}, b"registry is alive")


class FakeMessage:
    def __init__(self, *, user: str, tls: bool) -> None:
        self.user = user
        self.tls = tls


class FakeSink:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        requested = int(cast(int, kwargs["port"]))
        # Port 0 asks the kernel for a free port; the fake allocates one.
        self.port = requested or 3000
        self.messages: list[FakeMessage] = []
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


def fake_sink_factory(**kwargs: object) -> FakeSink:
    return FakeSink(**kwargs)


class FakeStandIn:
    def __init__(self, port: int) -> None:
        self.port = port or 32636
        self.binds_accepted = 0
        self.binds_refused = 0
        self.searches = 0
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class FakeStandInFactory:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}
        self.instances: list[FakeStandIn] = []

    def __call__(self, **kwargs: object) -> FakeStandIn:
        self.kwargs = kwargs
        standin = FakeStandIn(cast(int, kwargs["port"]))
        self.instances.append(standin)
        return standin


class FakeHost:
    """Record argv, file reads/writes, and ownership through the Host seam."""

    def __init__(
        self,
        *,
        euid: int = 0,
        commands: Mapping[
            tuple[str, ...],
            subprocess.CompletedProcess[str] | list[subprocess.CompletedProcess[str]],
        ]
        | None = None,
        files: Mapping[str, str] | None = None,
        install_stdout: str | None = None,
    ) -> None:
        self.euid = euid
        self.commands = dict(commands or {})
        self.files = dict(files or {})
        self.install_stdout = install_stdout
        self.preflight: Callable[[], str] = lambda: "preflight: ok\n"
        self.calls: list[
            tuple[tuple[str, ...], Mapping[str, str] | None, str | None, PathLike | None]
        ] = []
        self.writes: list[str] = []
        self.reads: list[str] = []
        self.directories: set[str] = set()
        self.mkdirs: list[tuple[str, int, bool]] = []
        self.chmods: list[tuple[str, int]] = []
        self.chowns: list[tuple[str, int, int]] = []
        self.domain_xml: str | None = None
        # After a reboot request the next SSH probe finds the VM down.
        self.rebooting = False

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
        del check, timeout, passthrough
        command = tuple(argv)
        self.calls.append((command, env, input, cwd))
        if command[:2] == ("ssh-keygen", "-t"):
            key_path = command[command.index("-f") + 1]
            self.files[key_path] = "FICTITIOUS PRIVATE KEY\n"
            self.files[f"{key_path}.pub"] = "ssh-ed25519 AAAA acceptance-key\n"
        if command[:1] == ("git",) and command[3:6] == ("worktree", "add", "--detach"):
            self.files[str(Path(command[6]) / "config/release-signers")] = self.files.get(
                str(CHECKOUT / "config/release-signers"), "# Fictitious release signers.\n"
            )
        if command[:2] == ("virsh", "define"):
            self.domain_xml = self.files.get(command[2], "")
        outcome = self.commands.get(command)
        if isinstance(outcome, list):
            return outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if outcome is not None:
            return outcome
        if command == ("getent", "group", domain.RUN_DIR_GROUP):
            return completed(command, stdout=f"{domain.RUN_DIR_GROUP}:x:12345:libvirt-qemu\n")
        if command[0] == "chown":
            return completed(command)
        if command[:3] == ("du", "-s", "-B1"):
            return completed(command, stdout=f"0\t{command[-1]}\n")
        if command[0] == "openssl" and len(command) > 1 and command[1] in {
            "req",
            "x509",
        }:
            for option in ("-keyout", "-out"):
                if option in command:
                    path = command[command.index(option) + 1]
                    self.files[path] = "CERTIFICATE\n" if option == "-out" else "PRIVATE KEY\n"
            return completed(command)
        if command[0] == "ufw":
            return completed(command)
        if command[:2] == ("virsh", "dumpxml") and self.domain_xml is not None:
            return completed(command, stdout=self.domain_xml)
        if command[0] == "ssh":
            # The script travels as one shell-quoted word.
            script = shlex.split(command[-1])[0]
            if script == "true" and self.rebooting:
                self.rebooting = False
                return completed(command, returncode=255)
            if "cloud-init status --wait" in script or script == "true":
                return completed(command)
            if script.startswith("sudo cat /etc/gideon/secrets/backup_ssh_key.pub"):
                return completed(command, stdout="ssh-ed25519 AAAA backup-key\n")
            if "python3 -m gideon --version" in script:
                return completed(command, stdout="gideon 1.2.3\n")
            if script.startswith("sudo sh -c "):
                return completed(command)
            if script == fullrestore.TRUST_FORWARD_SCRIPT:
                return completed(command, stdout="Docker names 127.0.0.1:5000 plain\n")
            if "sudo ./preflight.sh" in script:
                return completed(command, stdout=self.preflight())
            if "sudo ./install.sh" in script:
                output = self.install_stdout
                if output is None:
                    output = (
                        f"install: ok\n{WORKER_ROW}\n{ENGINE_SKIP_ROW}\nhttps://test-vm.acceptance.invalid\n"
                    )
                return completed(command, stdout=output)
            if "sudo python3 -m gideon alerts test" in script:
                return completed(command, stdout="alerts: ok\n")
            if "git clone --branch" in script or "sudo install -d" in script:
                return completed(command)
            if "sudo python3 -m gideon host provision" in script:
                return completed(command, stdout="provision: ok — converged\n")
            if script == vm.REBOOT_SCRIPT:
                self.rebooting = True
                return completed(command)
        if command[0] == "rm" or command[:2] in {
            ("virsh", "destroy"),
            ("virsh", "undefine"),
        }:
            return completed(command)
        return completed(command, 127, stderr="not configured")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
        try:
            return self.files[key]
        except KeyError:
            raise FileNotFoundError(key) from None

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding, mode
        key = os.fspath(path)
        self.files[key] = text
        self.writes.append(key)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        if os.fspath(path) in self.files:
            raise NotADirectoryError(os.fspath(path))
        parent = os.fspath(path).rstrip("/") + "/"
        return sorted(
            {
                candidate[len(parent) :].split("/", 1)[0]
                for candidate in (*self.files, *self.directories)
                if candidate.startswith(parent)
            }
        )

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        del path
        raise FileNotFoundError

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.directories:
            mode = stat.S_IFDIR
        elif key in self.files:
            mode = stat.S_IFREG
        else:
            raise FileNotFoundError(key)
        return os.stat_result((mode, 0, 0, 0, 0, 0, 0, 0, 0, 0))

    def chmod(self, path: PathLike, mode: int) -> None:
        self.chmods.append((os.fspath(path), mode))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chowns.append((os.fspath(path), uid, gid))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del parents
        key = os.fspath(path)
        self.mkdirs.append((key, mode, exist_ok))
        if not exist_ok and self.exists(path):
            raise FileExistsError(key)
        self.directories.add(key)

    def geteuid(self) -> int:
        return self.euid


def base_files() -> dict[str, str]:
    return {
        str(CHECKOUT / "config/release-signers"): "# Fictitious release signers.\n",
        str(CHECKOUT / "host.lock"): LOCK.read_text(),
        str(CHECKOUT / "tools/acceptance/domain.xml.tmpl"): TEMPLATE.read_text(),
        str(CHECKOUT / "tools/acceptance/site.yaml.tmpl"): (
            ROOT / "tools/acceptance/site.yaml.tmpl"
        ).read_text(),
        str(SITE): SITE.read_text(),
        str(IMAGE): "pinned image",
        "/etc/gideon/ca.pem": "OFFICE ROOT\n",
        "/etc/gideon/secrets/ldap_bind_password": "bind-password\n",
    }


def base_commands(*, checksum: str = IMAGE_CHECKSUM) -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    commands = {command: completed(command) for command in TOOL_COMMANDS}
    commands[("sha256sum", str(IMAGE))] = completed(
        ("sha256sum", str(IMAGE)), stdout=f"{checksum}  {IMAGE}\n"
    )
    commands[("virsh", "net-info", "default")] = completed(
        ("virsh", "net-info", "default"), stdout=NETWORK
    )
    commands[("virsh", "dominfo", "gideon-acceptance")] = completed(
        ("virsh", "dominfo", "gideon-acceptance"), returncode=1
    )
    commands[REV_PARSE] = completed(REV_PARSE, stdout=RESOLVED + "\n")
    commands[("virsh", "domstate", "test-vm")] = completed(
        ("virsh", "domstate", "test-vm"), stdout="running\n"
    )
    commands[("rm", "-rf", str(HARNESS_ROOT / "gideon-acceptance"))] = completed(
        ("rm", "-rf")
    )
    return commands


def phase_b_commands(name: str = "test-vm") -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    run_dir = HARNESS_ROOT / name
    commands = base_commands()
    for size, filename in ((image.OS_DISK_SIZE, "os.qcow2"), ("2T", "data.qcow2")):
        command = ("qemu-img", "create", "-f", "qcow2", str(run_dir / filename), size)
        commands[command] = completed(command)
    commands[("guestfish",)] = completed(("guestfish",))
    mirror_clone = (
        "git",
        "-c",
        f"safe.directory={CHECKOUT}",
        "clone",
        "--mirror",
        str(CHECKOUT),
        str(run_dir / "GIDEON.git"),
    )
    commands[mirror_clone] = completed(mirror_clone)
    generate = ("ssh-keygen", "-t", "ed25519", "-N", "", "-C", "gideon-acceptance", "-f", str(run_dir / "signing-key"))
    commands[generate] = completed(generate)
    fingerprint = ("ssh-keygen", "-lf", str(run_dir / "signing-key.pub"))
    commands[fingerprint] = completed(fingerprint, stdout="256 SHA256:fictitious-rehearsal gideon-acceptance (ED25519)\n")
    worktree = run_dir / "trust"
    add = ("git", "-C", str(run_dir / "GIDEON.git"), "worktree", "add", "--detach", str(worktree), RESOLVED)
    commit = (
        "git", "-C", str(worktree), "-c", "user.name=gideon-acceptance",
        "-c", "user.email=acceptance@gideon.invalid", "commit", "-qam", "acceptance: trust the rehearsal key",
    )
    remove = ("git", "-C", str(run_dir / "GIDEON.git"), "worktree", "remove", "--force", str(worktree))
    for git_command in (add, commit, remove):
        commands[git_command] = completed(git_command)
    head = ("git", "-C", str(worktree), "rev-parse", "HEAD")
    commands[head] = completed(head, stdout=TRUST_COMMIT + "\n")
    tag = ("git", "-C", str(run_dir / "GIDEON.git"), "tag", f"acceptance-{RESOLVED[:12]}", TRUST_COMMIT)
    commands[tag] = completed(tag)
    customize = (
        "virt-customize",
        "-a",
        str(run_dir / "os.qcow2"),
        "--no-network",
        "--copy-in",
        f"{run_dir / 'GIDEON.git'}:/srv",
        "--run-command",
        "grub-install --target=i386-pc /dev/sda",
        "--run-command",
        "update-grub",
        "--run-command",
        "dracut --force --no-hostonly --regenerate-all",
    )
    commands[customize] = completed(customize)
    commands[("ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(run_dir / "id_ed25519"), "-C", f"{name}-{RESOLVED[:12]}")] = completed(("ssh-keygen",))
    commands[("cloud-localds", str(run_dir / "seed.iso"), str(run_dir / "user-data"), str(run_dir / "meta-data"))] = completed(("cloud-localds",))
    commands[("virsh", "define", str(run_dir / "domain.xml"))] = completed(("virsh", "define"))
    commands[("virsh", "start", name)] = completed(("virsh", "start"))
    commands[("virsh", "domifaddr", name, "--source", "lease")] = completed(
        ("virsh", "domifaddr"), stdout="vnet0 ipv4 192.168.122.10/24\n"
    )
    commands[("virsh", "dominfo", name)] = completed(("virsh", "dominfo", name), returncode=1)
    commands[("virsh", "domstate", name)] = completed(("virsh", "domstate", name), stdout="running\n")
    commands[("virsh", "dumpxml", name)] = completed(("virsh", "dumpxml", name), stdout="")
    commands[("git", "-c", f"safe.directory={CHECKOUT}", "rev-parse", "--verify", "refs/tags/HEAD")] = completed(("git", "rev-parse"), returncode=128)
    commands[("rm", "-rf", str(run_dir))] = completed(("rm", "-rf"))
    return commands


def invoke(
    host: FakeHost,
    *,
    fetcher: FakeFetcher | None = None,
    argv: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
    sink_factory: SinkFactory | None = None,
    standin_factory: StandInFactory | None = None,
) -> tuple[int, str, str, FakeFetcher]:
    output, errors = io.StringIO(), io.StringIO()
    transport = fetcher or FakeFetcher()
    with (
        contextlib.redirect_stdout(output),
        contextlib.redirect_stderr(errors),
        patch.dict(os.environ, dict(environ or {}), clear=True),
    ):
        code = main(
            argv or ["HEAD"],
            host=host,
            fetcher=transport,
            root=CHECKOUT,
            site_path=SITE,
            sleep=lambda _seconds: None,
            sink_factory=cast(SinkFactory, sink_factory or fake_sink_factory),
            standin_factory=standin_factory or FakeStandInFactory(),
        )
    return code, output.getvalue(), errors.getvalue(), transport


def stage_index(identifier: str) -> int:
    """The 1-based position the runner stamps on the context: the transcript prefix."""

    return STAGE_IDENTIFIERS.index(identifier) + 1


def harness_context(
    host: FakeHost,
    *,
    name: str = "test-vm",
    ref: str = "HEAD",
    clone_ref: str = "acceptance-aaaaaaaaaaaa",
    address: str | None = "192.168.122.10",
    sleep: list[float] | None = None,
    stage: str = "provision",
) -> HarnessContext:
    sleeps = sleep
    spec = RunSpec(
        ref=ref,
        resolved_commit=RESOLVED,
        vm_name=name,
        run_dir=HARNESS_ROOT / name,
        out=OUT,
        keep=False,
        until=None,
        clone_ref=clone_ref,
    )
    return HarnessContext(
        host,
        FakeFetcher(),
        CHECKOUT,
        SITE,
        CHECKOUT / "tools/acceptance/domain.xml.tmpl",
        spec,
        lock=HOST_LOCK,
        run_id=f"{name}-{RESOLVED[:12]}",
        address=address,
        stage_index=stage_index(stage),
        sleep=(lambda seconds: sleeps.append(seconds)) if sleeps is not None else (lambda _seconds: None),
    )


def restore_manifest(
    label: str = "20260917T010000Z",
    *,
    recipients: tuple[str, ...] = ("age1office", "age1box"),
) -> backupset.Manifest:
    finished = datetime(2026, 9, 17, 1, tzinfo=UTC)
    return backupset.Manifest(
        1,
        label,
        backupset.Kind.NIGHTLY,
        finished - timedelta(minutes=1),
        finished,
        "v-test",
        "/opt/gideon",
        "fictitious-commit",
        "box.acceptance.invalid",
        None,
        "fictitious-backup",
        "full",
        finished,
        {
            "gideon": {
                "public.audit_log": 2,
                "public.audit_log_202609": 2,
                "public.users": 3,
            },
            "openwebui": {"main.chats": 4},
        },
        {
            "data": (
                backupset.Entry("one", "f", 7, 1000, 1000, 0o644, 1.0, "a" * 64),
                backupset.Entry("two", "f", 3, 1000, 1000, 0o644, 1.0, "b" * 64),
            )
        },
        "c" * 64,
        recipients,
        backupset.LinkVerdict(1, 1),
        "d" * 64,
        backupset.AccountIds(999, 983),
    )


def restore_host(
    *, free_space: int = 40, recipient: str = "age1box", identity: bool = True
) -> tuple[FakeHost, backupset.Manifest]:
    manifest = restore_manifest()
    files = {
        backupset.set_dir(manifest.label) + "/manifest.json": manifest.to_json()
    }
    if identity:
        files[str(AGE_IDENTITY_PATH)] = "AGE-SECRET-KEY-1" + "A" * 58
    age_keygen = ("age-keygen", "-y", str(AGE_IDENTITY_PATH))
    df = ("df", "-B1", "--output=avail", str(HARNESS_ROOT))
    host = FakeHost(
        commands={
            age_keygen: completed(age_keygen, stdout=recipient + "\n"),
            df: completed(df, stdout=f"Avail\n{free_space}\n"),
        },
        files=files,
    )
    return host, manifest


def restore_context(
    *, free_space: int = 40, recipient: str = "age1box"
) -> tuple[FakeHost, HarnessContext, backupset.Manifest]:
    host, manifest = restore_host(free_space=free_space, recipient=recipient)
    ctx = harness_context(host)
    selected = backupset.select_set(backupset.list_sets(host))
    assert isinstance(selected, backupset.SetRef)
    ctx.restore_set = selected
    return host, ctx, manifest


def restore_context_with_store(
    *, free_space: int = 200
) -> tuple[FakeHost, HarnessContext, backupset.Manifest, str]:
    host, ctx, value = restore_context(free_space=free_space)
    name = hashlib.sha256(b"fictitious object bytes").hexdigest()
    listing = f"{name}\t{len(b'fictitious object bytes')}\n"
    pin = backupset.ListingPin(
        f"{STORE_ROW.name}.listing", len(listing.encode()), hashlib.sha256(listing.encode()).hexdigest(),
        len(listing.splitlines()), len(b"fictitious object bytes"),
    )
    pinned = replace(value, listings={STORE_ROW.name: pin})
    host.files[backupset.set_dir(value.label) + "/manifest.json"] = pinned.to_json()
    assert ctx.restore_set is not None
    ctx.restore_set = replace(ctx.restore_set, manifest=pinned)
    return host, ctx, pinned, name


def vm_root_argv(ctx: HarnessContext, script: str) -> tuple[str, ...]:
    return tuple(vm.ssh_argv(ctx, f"sudo {script}"))


def vm_product_argv(
    ctx: HarnessContext,
    command: Sequence[str],
    transcript: str,
    forwards: Sequence[str] = (),
) -> tuple[str, ...]:
    script = (
        f"cd {shlex.quote(vm.VM_CHECKOUT)} && sudo {shlex.join(command)} 2>&1 | "
        f"tee {vm.VM_TRANSCRIPTS}/{transcript}"
    )
    return tuple(vm.ssh_argv(ctx, script, forwards=forwards))


def vm_sql_argv(ctx: HarnessContext, database: str) -> tuple[str, ...]:
    script = (
        f"cd {shlex.quote(vm.VM_CHECKOUT)} && sudo "
        f"{shlex.join(stages.psql_argv('/etc/gideon/rendered', database))}"
    )
    return tuple(vm.ssh_argv(ctx, script))


# A fictitious SSH wire record with a 32-byte payload.
SESSION_KEY = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"s" * 32
).decode()
SESSION_WORDS = ["--synthetic-site", "--session-key", SESSION_KEY]
FINGERPRINT_COMMAND = ("ssh-keygen", "-l", "-f", str(RUN_DIR / "known_hosts"))


class SessionContracts(unittest.TestCase):
    """The synthetic VM accepts the session on its second account."""

    def test_refusals_do_no_host_work(self) -> None:
        held = [*SESSION_WORDS, "--hold", "17"]
        cases = [
            (["--source", "/session.git"], "--source requires --synthetic-site"),
            (["--session-key", SESSION_KEY], "--session-key requires --synthetic-site"),
            (["--synthetic-site", "--source", "relative"], "--source requires an absolute path"),
            (["--synthetic-site", "--hold", "17"], "--hold requires --session-key"),
            ([*held, "--keep"], "--hold conflicts with --keep"),
        ]
        for stage in STAGE_IDENTIFIERS[: STAGE_IDENTIFIERS.index("boot")]:
            cases.append(([*held, "--until", stage], "--hold requires a running VM"))
        for seconds in ("0", "-1", "1.5", "five", "２", ""):
            cases.append(([*SESSION_WORDS, "--hold", seconds], "invalid --hold"))
        wire = base64.b64decode(SESSION_KEY)
        for key in (
            "",
            SESSION_KEY[:-1],
            SESSION_KEY + "A",
            "!" + SESSION_KEY[1:],
            SESSION_KEY[:-1] + "=",
            base64.b64encode(wire.replace(b"ed25519", b"example")).decode(),
            base64.b64encode(wire.replace(b"\x00\x00\x00\x20", b"\x00\x00\x00\x21")).decode(),
            f"ssh-ed25519 {SESSION_KEY} comment",
        ):
            cases.append((["--synthetic-site", "--session-key", key], "invalid --session-key"))
        for words, problem in cases:
            with self.subTest(words=words):
                host = FakeHost()
                code, out, err, _ = invoke(host, argv=["HEAD", *words])
                self.assertEqual((code, out), (1, ""))
                self.assertIn(problem, err)
                self.assertIn("Fix: ", err)
                self.assertEqual(host.calls, [])
                self.assertEqual(host.reads, [])
                self.assertEqual(host.writes, [])
                self.assertEqual(host.chowns, [])

    def test_dry_run_names_the_source_and_bound(self) -> None:
        host = FakeHost()
        code, out, err, _ = invoke(
            host, argv=["HEAD", *SESSION_WORDS, "--source", "/session.git", "--hold", "17", "--dry-run"]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("source: /session.git", out)
        self.assertIn("hold: 17 seconds", out)
        self.assertNotIn(SESSION_KEY, out)
        self.assertEqual(host.calls, [])

    def test_ref_and_mirror_share_the_repository_and_only_csa2_gets_the_session_key(self) -> None:
        for source in (None, Path("/session.git")):
            with self.subTest(source=source):
                commands = phase_b_commands()
                argv = ["HEAD", "--name", "test-vm", "--until", "seed"]
                repository = source or CHECKOUT
                if source:
                    argv.extend([*SESSION_WORDS, "--source", str(source)])
                resolve = ("git", "-c", f"safe.directory={repository}", *REV_PARSE[3:])
                clone = (*resolve[:3], "clone", "--mirror", str(repository), str(RUN_DIR / "GIDEON.git"))
                commands.pop(REV_PARSE)
                commands[resolve] = completed(resolve, stdout=RESOLVED + "\n")
                commands[clone] = completed(clone)
                host = FakeHost(commands=commands, files=base_files())
                code, out, err, _ = invoke(host, argv=argv)
                self.assertEqual(code, 0, out + err)
                self.assertEqual([cwd for cmd, _, _, cwd in host.calls if cmd == resolve], [repository])
                self.assertEqual([cmd for cmd, *_ in host.calls if "--mirror" in cmd], [clone])
                data = yaml.safe_load(host.files[str(RUN_DIR / "user-data")])
                users = {user["name"]: user for user in data["users"]}
                run_key = host.files[str(RUN_DIR / "id_ed25519.pub")].strip()
                self.assertEqual(users["csa1"]["ssh_authorized_keys"], [run_key])
                second = f"ssh-ed25519 {SESSION_KEY} session" if source else run_key
                self.assertEqual(users["csa2"]["ssh_authorized_keys"], [second])


class HoldContracts(unittest.TestCase):
    """The hold publishes the host keys and always yields to teardown."""

    def test_interrupt_and_expiry_close_the_hold_before_destroying_the_vm(self) -> None:
        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                self._check_hold(interrupt)

    def _check_hold(self, interrupt: bool) -> None:
        from tools.acceptance.context import Stage
        from tools.acceptance.run import run

        commands = phase_b_commands()
        commands.pop(("virsh", "dumpxml", "test-vm"))
        commands[FINGERPRINT_COMMAND] = completed(
            FINGERPRINT_COMMAND,
            stdout="256 SHA256:first lease (ED25519)\n3072 SHA256:second lease (RSA)\n",
        )
        host = FakeHost(commands=commands, files=base_files())
        spec = replace(
            harness_context(host).spec, synthetic_site=True, session_key=SESSION_KEY,
            hold_seconds=17, until="boot",
        )
        sleeps: list[float] = []

        def boot(ctx: HarnessContext) -> StageResult:
            ctx.clock = lambda: sum(sleeps)
            return vm.boot(ctx)

        def sleep(seconds: float) -> None:
            self.assertEqual(sleeps, [])
            self.assertNotIn(("virsh", "destroy", "test-vm"), [cmd for cmd, *_ in host.calls])
            sleeps.append(seconds)
            if interrupt:
                raise KeyboardInterrupt

        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.dict(os.environ, {}, clear=True):
            code = run(
                spec, host=host, fetcher=FakeFetcher(), checkout=CHECKOUT,
                site_path=SITE, template_path=CHECKOUT / "tools/acceptance/domain.xml.tmpl",
                sleep=sleep, sink_factory=cast(SinkFactory, fake_sink_factory),
                standin_factory=FakeStandInFactory(),
                stages=(*STAGES[:STAGE_IDENTIFIERS.index("boot")], Stage("boot", boot, vm.VM_FIX)),
            )
        out = output.getvalue()
        self.assertEqual(code, 0, out)
        self.assertEqual(sleeps, [17])
        first, last = [line for line in out.splitlines() if line.startswith("hold:")]
        self.assertTrue(first.startswith("hold: ok — holding VM "))
        lease = commands[("virsh", "domifaddr", "test-vm", "--source", "lease")]
        address = lease.stdout.split()[-1].split("/")[0]
        self.assertIn(f"csa2@{address}", first)
        self.assertIn("17 s", first)
        self.assertIn("SHA256:first (ED25519)", first)
        self.assertIn("SHA256:second (RSA)", first)
        ending = "by caller" if interrupt else "at the bound"
        self.assertEqual(last, f"hold: ok — hold ended {ending}")
        self.assertLess(out.index("boot: ok"), out.index(first))
        self.assertLess(out.index(last), out.index("teardown: ok"))
        self.assertIn(("virsh", "destroy", "test-vm"), [cmd for cmd, *_ in host.calls])
        self.assertIn("LDAP stand-in stopped", out)

    def test_missing_or_empty_host_keys_refuse_and_failed_boot_never_holds(self) -> None:
        for failure in ("missing", "empty", "boot"):
            with self.subTest(failure=failure):
                commands = phase_b_commands()
                commands.pop(("virsh", "dumpxml", "test-vm"))
                if failure == "boot":
                    start = ("virsh", "start", "test-vm")
                    commands[start] = completed(start, returncode=1)
                elif failure == "missing":
                    commands[FINGERPRINT_COMMAND] = completed(
                        FINGERPRINT_COMMAND, returncode=1, stderr="known_hosts: No such file"
                    )
                else:
                    commands[FINGERPRINT_COMMAND] = completed(FINGERPRINT_COMMAND)
                host = FakeHost(commands=commands, files=base_files())
                code, out, err, _ = invoke(
                    host, argv=["HEAD", *SESSION_WORDS, "--name", "test-vm", "--until", "boot", "--hold", "17"]
                )
                self.assertEqual(code, 1, out + err)
                calls = [cmd for cmd, *_ in host.calls]
                if failure == "boot":
                    self.assertIn("boot: refuse", out)
                    self.assertNotIn("hold:", out)
                    self.assertNotIn(FINGERPRINT_COMMAND, calls)
                else:
                    self.assertIn("boot: ok", out)
                    self.assertIn(FINGERPRINT_COMMAND, calls)
                    self.assertIn("hold: refuse", out)
                    self.assertIn("Fix: Check ssh-keygen", out)
                    self.assertNotIn("hold: ok", out)
                self.assertIn("teardown: ok", out)
                self.assertIn(("virsh", "destroy", "test-vm"), calls)


class HarnessCli(unittest.TestCase):
    def test_synthetic_site_dry_run_and_incompatible_forms(self) -> None:
        host = FakeHost()
        code, out, err, _ = invoke(host, argv=["HEAD", "--synthetic-site", "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("(synthetic site)", out.splitlines()[0])
        for words in (("--full-restore",), ("--cotenant", "before"), ("--pair", "before")):
            with self.subTest(form=words):
                code, out, err, _ = invoke(host, argv=["HEAD", "--synthetic-site", *words])
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    f"tools.acceptance: --synthetic-site does not apply to {words[0]}. "
                    f"Fix: omit {words[0]}, or omit --synthetic-site.\n",
                )
        self.assertEqual(host.calls, [])
        self.assertEqual(host.reads, [])
        self.assertEqual(host.writes, [])
        self.assertEqual(host.chowns, [])

    def test_dry_run_prints_the_complete_plan_without_host_io(self) -> None:
        host = FakeHost()
        code, out, err, _ = invoke(host, argv=["HEAD", "--dry-run"])

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("preconditions, image, seed, services, boot", out)
        self.assertIn("provision-2", out)
        self.assertIn(str(HARNESS_ROOT / "gideon-acceptance"), out)
        self.assertIn("8 vCPUs, 16 GiB RAM, machine pc", out)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.writes, [])
        self.assertEqual(host.chowns, [])

    def test_parser_accepts_the_wrapped_forms(self) -> None:
        for form in acceptancewrap._ACCEPTANCE_FORMS:
            with self.subTest(form=form.name):
                words = ["v9875.4.3", *form.words, "--until", "preconditions", "--out", str(OUT)]
                if form.words[:1] == ("--pair",):
                    words.extend(("--transcribe-tag", "v9876.1.2"))
                code, out, err, _ = invoke(FakeHost(), argv=[*words, "--dry-run"])
                self.assertEqual((code, err), (0, ""))
                self.assertIn(f"run directory: {HARNESS_ROOT / form.vm_name}", out)
                self.assertIn(f"output directory: {OUT}", out)

    def test_preconditions_refuse_each_missing_requirement_with_its_fix(self) -> None:
        kvm_fix = "Run sudo python3 -m gideon host provision --only kvm, then retry acceptance."
        cases: list[tuple[str, FakeHost, FakeFetcher, str]] = []
        cases.append(("root", FakeHost(euid=1000, commands=base_commands(), files=base_files()), FakeFetcher(), "sudo python3 -m tools.acceptance"))
        for command in TOOL_COMMANDS:
            commands = base_commands()
            del commands[command]
            cases.append((command[0], FakeHost(commands=commands, files=base_files()), FakeFetcher(), kvm_fix))
        bad_image = FakeHost(commands=base_commands(checksum="f" * 64), files=base_files())
        cases.append(("image", bad_image, FakeFetcher(), kvm_fix))
        cases.append(("registry", FakeHost(commands=base_commands(), files=base_files()), FakeFetcher(fail=True), "registry"))
        bad_site_files = base_files()
        bad_site_files[str(SITE)] = "not: [valid"
        cases.append(("site", FakeHost(commands=base_commands(), files=bad_site_files), FakeFetcher(), "site.yaml"))
        bad_ref_commands = base_commands()
        bad_ref_commands[REV_PARSE] = completed(REV_PARSE, returncode=128)
        cases.append(("ref", FakeHost(commands=bad_ref_commands, files=base_files()), FakeFetcher(), "checkout ref"))
        inactive_commands = base_commands()
        inactive_commands[("virsh", "net-info", "default")] = completed(("virsh", "net-info", "default"), stdout="Active: no\n")
        cases.append(("network", FakeHost(commands=inactive_commands, files=base_files()), FakeFetcher(), "default network"))

        for name, host, fetcher, expected in cases:
            with self.subTest(name=name):
                code, out, _err, _ = invoke(host, fetcher=fetcher)
                self.assertEqual(code, 1)
                self.assertIn("preconditions: refuse", out)
                if expected == kvm_fix:
                    self.assertEqual(out.splitlines()[0].partition(" Fix: ")[2], expected)
                else:
                    self.assertIn(expected, out)

    def test_a_tool_that_fails_its_version_probe_is_still_present(self) -> None:
        """Only the seam's 127 means absent (cloud-localds has no --version)."""

        commands = base_commands()
        commands[("cloud-localds", "--version")] = completed(("cloud-localds", "--version"), returncode=1, stderr="usage")
        host = FakeHost(commands=commands, files=base_files())
        code, out, _err, _ = invoke(host, argv=["HEAD", "--until", "preconditions"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines()[0], "preconditions: ok — acceptance preconditions passed")

    def test_image_failure_stops_and_teardown_runs(self) -> None:
        host = FakeHost(commands=base_commands(), files=base_files())

        code, out, _err, _ = invoke(host)

        self.assertEqual(code, 1)
        names = [line.split(":", 1)[0] for line in out.splitlines()]
        self.assertEqual(names, ["preconditions", "image", "teardown", "elapsed"])
        self.assertIn(f"image: refuse — created os.qcow2 ({image.OS_DISK_SIZE}): not configured", out)
        self.assertIn("teardown: ok — removed acceptance run directory", out)

    def test_keep_skips_teardown_and_until_stops_after_the_named_stage(self) -> None:
        kept = FakeHost(commands=base_commands(), files=base_files())
        code, out, _err, _ = invoke(kept, argv=["HEAD", "--keep"])
        self.assertEqual(code, 1)
        self.assertNotIn("teardown:", out)
        self.assertFalse(any(call[0][0] == "rm" for call in kept.calls))

        until = FakeHost(commands=base_commands(), files=base_files())
        code, out, _err, _ = invoke(until, argv=["HEAD", "--until", "preconditions"])
        self.assertEqual(code, 0, out)
        self.assertIn("preconditions: ok", out)
        self.assertNotIn("image:", out)
        with self.assertRaises(SystemExit):
            main(["HEAD", "--until", "unknown"], root=CHECKOUT)

    def test_out_ownership_is_restored_only_when_sudo_ids_exist(self) -> None:
        owned = FakeHost(commands=base_commands(), files=base_files())
        code, _out, _err, _ = invoke(owned, environ={"SUDO_UID": "1001", "SUDO_GID": "1002"})
        self.assertEqual(code, 1)
        out_dir = str(Path.cwd() / "acceptance-out/HEAD")
        self.assertIn((out_dir, 1001, 1002), owned.chowns)
        # Only the harness's own tree, file by file: never chown -R, so an
        # --out naming someone's directory can never be handed over wholesale.
        self.assertEqual(
            [call[0] for call in owned.calls if call[0][0] == "chown"],
            [("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(HARNESS_ROOT / "gideon-acceptance"))],
        )

        unowned = FakeHost(commands=base_commands(), files=base_files())
        code, _out, _err, _ = invoke(unowned)
        self.assertEqual(code, 1)
        self.assertEqual(unowned.chowns, [])
        self.assertEqual(
            [call[0] for call in unowned.calls if call[0][0] == "chown"],
            [("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(HARNESS_ROOT / "gideon-acceptance"))],
        )

    def test_out_at_or_under_the_harness_root_is_refused_before_the_plan_or_run(self) -> None:
        run_dir = HARNESS_ROOT / DEFAULT_VM_NAME
        for path in (HARNESS_ROOT, run_dir, run_dir / "transcripts"):
            for flags in ([], ["--dry-run"]):
                with self.subTest(path=path, flags=flags):
                    host = Mock(wraps=FakeHost())
                    code, out, err, _ = invoke(host, argv=["HEAD", "--out", str(path), *flags])
                    self.assertEqual(code, 1)
                    self.assertEqual(out, "")
                    self.assertIn(f"--out {path}", err)
                    self.assertIn(f"Fix: name a directory outside {HARNESS_ROOT}", err)
                    self.assertEqual(host.mock_calls, [])

    def test_default_out_linked_into_the_harness_root_is_refused_before_any_host_call(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "harness"
            root.mkdir()
            caller = base / "caller"
            caller.mkdir()
            (caller / "acceptance-out").symlink_to(root, target_is_directory=True)
            host = Mock(wraps=FakeHost())
            with contextlib.chdir(caller), patch("tools.acceptance.cli.HARNESS_ROOT", root):
                code, out, err, _ = invoke(host, argv=["HEAD", "--dry-run"])
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn(f"--out {root / 'HEAD'}", err)
            self.assertIn(f"Fix: name a directory outside {root}", err)
            self.assertEqual(host.mock_calls, [])

    def test_out_outside_the_harness_root_passes(self) -> None:
        outside = HARNESS_ROOT.with_name(f"{HARNESS_ROOT.name}-transcripts")
        host = FakeHost(commands=base_commands(), files=base_files())
        code, out, err, _ = invoke(host, argv=["HEAD", "--out", str(outside), "--until", "preconditions"])
        self.assertEqual(code, 0, err or out)
        self.assertIn("preconditions: ok", out)
        self.assertIn(str(outside), host.directories)

    def test_out_is_absolute_whatever_the_caller_typed(self) -> None:
        # libvirt opens the console log by path from its own working directory:
        # the workflow's relative --out refused the v0.1.0 tag run at boot.
        host = FakeHost(commands=base_commands(), files=base_files())
        code, out, _err, _ = invoke(host, argv=["HEAD", "--dry-run", "--out", "acceptance-out"])
        self.assertEqual(code, 0)
        self.assertIn(f"output directory: {Path.cwd() / 'acceptance-out'}", out)

    def test_bytecode_caches_root_left_under_the_checkout_are_handed_back(self) -> None:
        # Root imports the harness from a CSA's checkout or the runner's
        # workspace; a root-owned cache broke the runner's next checkout after
        # the v0.1.0 tag run. The caches go back with the transcripts, file by
        # file, never recursively.
        cache = CHECKOUT / "tools/__pycache__"
        cached = cache / "__init__.cpython-314.pyc"
        find = (
            "find",
            str(CHECKOUT / "tools"),
            str(CHECKOUT / "gideon"),
            "-type",
            "d",
            "-name",
            "__pycache__",
        )
        host = FakeHost(
            commands={**base_commands(), find: completed(find, stdout=f"{cache}\n")},
            files={**base_files(), str(cached): "bytecode"},
        )
        host.directories.add(str(cache))
        code, _out, _err, _ = invoke(host, environ={"SUDO_UID": "1001", "SUDO_GID": "1002"})
        self.assertEqual(code, 1)
        self.assertIn((str(cache), 1001, 1002), host.chowns)
        self.assertIn((str(cached), 1001, 1002), host.chowns)
        self.assertEqual(
            [call[0] for call in host.calls if call[0][0] == "chown"],
            [("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(HARNESS_ROOT / "gideon-acceptance"))],
        )

        direct = FakeHost(
            commands={**base_commands(), find: completed(find, stdout=f"{cache}\n")},
            files={**base_files(), str(cached): "bytecode"},
        )
        invoke(direct)
        self.assertFalse(any(call[0][0] == "find" for call in direct.calls))
        self.assertEqual(direct.chowns, [])

    def test_entry_point_writes_no_bytecode_before_importing_the_harness(self) -> None:
        tree = ast.parse((ROOT / "tools/acceptance/__main__.py").read_text())
        events: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Attribute) and target.attr == "dont_write_bytecode"
                for target in node.targets
            ):
                events.append((node.lineno, "dont_write_bytecode"))
            if isinstance(node, ast.ImportFrom) and node.module == "tools.acceptance.cli":
                events.append((node.lineno, "import"))
        self.assertEqual([kind for _line, kind in sorted(events)], ["dont_write_bytecode", "import"])

    def test_out_that_exists_and_is_not_empty_is_refused_before_anything_runs(self) -> None:
        host = FakeHost(commands=base_commands(), files={**base_files(), "/srv/evidence/notes.txt": "mine\n"})
        host.directories.add("/srv/evidence")
        code, out, err, _ = invoke(host, argv=["HEAD", "--out", "/srv/evidence"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--out /srv/evidence exists and is not empty", err)
        self.assertFalse(any(call[0][0] == "virsh" for call in host.calls))

    def test_out_naming_a_regular_file_is_refused_not_a_traceback(self) -> None:
        host = FakeHost(commands=base_commands(), files={**base_files(), "/srv/notes.txt": "mine\n"})
        code, out, err, _ = invoke(host, argv=["HEAD", "--out", "/srv/notes.txt"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--out /srv/notes.txt is not a usable directory", err)
        self.assertIn("Fix:", err)

    def test_default_out_carries_the_vm_name_for_a_non_default_run(self) -> None:
        from tools.acceptance.cli import default_out

        self.assertEqual(default_out("v1.2.0", "gideon-acceptance").name, "v1.2.0")
        self.assertEqual(default_out("v1.2.0", "second").name, "v1.2.0-second")

    def test_full_restore_dry_run_prints_its_complete_plan_without_host_io(self) -> None:
        host = FakeHost()
        code, out, err, _ = invoke(host, argv=["HEAD", "--full-restore", "--dry-run"])

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Acceptance dry run (full restore):", out)
        self.assertIn("stages: " + ", ".join(FULL_RESTORE_IDENTIFIERS), out)
        self.assertIn(f"run directory: {HARNESS_ROOT / DEFAULT_RESTORE_VM_NAME}", out)
        self.assertIn("VM: 8 vCPUs, 80 GiB RAM, machine pc", out)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.writes, [])

    def test_only_full_restore_places_the_passphrase_between_preflight_and_apply(self) -> None:
        index = FULL_RESTORE_IDENTIFIERS.index("passphrase")
        self.assertEqual(FULL_RESTORE_IDENTIFIERS[index - 1], "preflight")
        self.assertEqual(FULL_RESTORE_IDENTIFIERS[index + 1], "apply")
        for identifiers in (
            STAGE_IDENTIFIERS,
            COTENANT_BEFORE_IDENTIFIERS,
            COTENANT_AFTER_IDENTIFIERS,
            PAIR_BEFORE_IDENTIFIERS,
            PAIR_AFTER_IDENTIFIERS,
        ):
            with self.subTest(identifiers=identifiers):
                self.assertNotIn("passphrase", identifiers)

    def test_full_restore_stage_identifiers_are_unique_and_keep_shared_keys(self) -> None:
        self.assertEqual(len(FULL_RESTORE_IDENTIFIERS), len(set(FULL_RESTORE_IDENTIFIERS)))
        self.assertNotIn("stop", FULL_RESTORE_IDENTIFIERS)
        self.assertEqual(
            FULL_RESTORE_IDENTIFIERS.index("restore"),
            FULL_RESTORE_IDENTIFIERS.index("snapshot") + 1,
        )
        self.assertEqual(
            FULL_RESTORE_IDENTIFIERS.index("store"),
            FULL_RESTORE_IDENTIFIERS.index("counts") + 1,
        )
        self.assertEqual(FULL_RESTORE_IDENTIFIERS[1], "set")
        self.assertEqual(
            FULL_RESTORE_IDENTIFIERS[FULL_RESTORE_IDENTIFIERS.index("apply-2")],
            "apply-2",
        )
        self.assertIn("preflight-2", FULL_RESTORE_IDENTIFIERS)
        self.assertNotIn("provision-3", FULL_RESTORE_IDENTIFIERS)
        self.assertEqual(
            FULL_RESTORE_IDENTIFIERS.index("apply-2"),
            FULL_RESTORE_IDENTIFIERS.index("reinstall") + 1,
        )
        self.assertEqual(FULL_RESTORE_STAGES[-1].identifier, "teardown")

    def test_full_restore_accepts_its_until_identifiers_and_uses_its_default_name(self) -> None:
        for identifier in ("set", "apply-2", "preflight-2"):
            with self.subTest(identifier=identifier):
                host = FakeHost()
                code, out, err, _ = invoke(
                    host,
                    argv=["HEAD", "--full-restore", "--until", identifier, "--dry-run"],
                )
                self.assertEqual(code, 0)
                self.assertEqual(err, "")
                self.assertIn("Acceptance dry run (full restore):", out)
                self.assertIn(
                    f"run directory: {HARNESS_ROOT / DEFAULT_RESTORE_VM_NAME}", out
                )
                self.assertEqual(host.calls, [])

    def test_full_restore_refuses_an_install_only_until_before_host_io(self) -> None:
        host = FakeHost()
        code, out, err, _ = invoke(
            host, argv=["HEAD", "--full-restore", "--until", "rehearse"]
        )

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--until rehearse is not valid", err)
        self.assertIn("omit --full-restore", err)
        self.assertEqual(host.calls, [])

    def test_teardown_reports_allocated_run_size_before_removal_and_elapsed(self) -> None:
        from tools.acceptance import run as run_module
        from tools.acceptance.context import Stage

        host = FakeHost(commands=base_commands(), files=base_files())
        du = ("du", "-s", "-B1", str(RUN_DIR))
        host.commands[du] = completed(du, stdout=f"12345\t{RUN_DIR}\n")

        def fail_after_creating_run_dir(ctx: HarnessContext) -> StageResult:
            ctx.run_dir_created = True
            return StageResult("marker", False, "stop", "fix")

        spec = RunSpec(
            ref="HEAD",
            resolved_commit=RESOLVED,
            vm_name="test-vm",
            run_dir=RUN_DIR,
            out=OUT,
            keep=False,
            until=None,
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_module.run(
                spec,
                host=host,
                fetcher=FakeFetcher(),
                checkout=CHECKOUT,
                site_path=SITE,
                template_path=CHECKOUT / "tools/acceptance/domain.xml.tmpl",
                stages=(Stage("marker", fail_after_creating_run_dir, "fix"),),
            )

        self.assertEqual(code, 1)
        report = output.getvalue()
        self.assertIn("run directory allocated 12345 bytes", report)
        self.assertRegex(report, r"elapsed: [0-9]+ s")
        calls = [call[0] for call in host.calls]
        self.assertLess(calls.index(du), calls.index(("rm", "-rf", str(RUN_DIR))))


class FullRestoreContracts(unittest.TestCase):
    def test_set_size_includes_pinned_store_bytes(self) -> None:
        host, ctx, value, _name = restore_context_with_store()
        pin = value.listings[STORE_ROW.name]
        inventory_bytes = sum(entry.size for entries in value.inventory.values() for entry in entries)

        result = fullrestore.select_set(ctx)

        self.assertTrue(result.ok, result.detail)
        assert ctx.restore_set is not None
        self.assertEqual(fullrestore._set_size(ctx.restore_set), inventory_bytes + pin.bytes)
        self.assertIn(f"{inventory_bytes + pin.bytes} bytes", result.detail)
        self.assertIn("200 bytes free", result.detail)
        self.assertTrue(any(call[0][:2] == ("df", "-B1") for call in host.calls))

        too_small, selected, _value, _name = restore_context_with_store(
            free_space=4 * (inventory_bytes + pin.bytes) - 1
        )
        refused = fullrestore.select_set(selected)
        self.assertFalse(refused.ok)
        self.assertIn(f"at least {4 * (inventory_bytes + pin.bytes)} bytes", refused.detail)
        self.assertTrue(any(call[0][:2] == ("df", "-B1") for call in too_small.calls))

    def test_set_refuses_when_no_complete_set_exists(self) -> None:
        host = FakeHost()
        result = fullrestore.select_set(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn("No complete backup set", result.detail)
        self.assertIn("backup run", result.fix)

    def test_set_refuses_only_the_plaintext_only_inventory(self) -> None:
        for roots in (
            (PLAIN_REPOSITORY_ROOT,),
            (CIPHER_REPOSITORY_ROOT,),
            (PLAIN_REPOSITORY_ROOT, CIPHER_REPOSITORY_ROOT),
        ):
            with self.subTest(roots=roots):
                host, manifest = restore_host(free_space=100)
                inventory = dict.fromkeys(roots, manifest.inventory["data"])
                path = backupset.set_dir(manifest.label) + "/manifest.json"
                host.files[path] = replace(manifest, inventory=inventory).to_json()

                result = fullrestore.select_set(harness_context(host))

                if CIPHER_REPOSITORY_ROOT in roots:
                    self.assertTrue(result.ok, result.detail)
                else:
                    self.assertFalse(result.ok)
                    self.assertIn(manifest.label, result.detail)
                    self.assertIn(manifest.release, result.detail)
                    self.assertIn("backup run --full", result.fix)
                    commands = {call[0][0] for call in host.calls}
                    self.assertFalse(commands & {"age-keygen", "df", "virsh", "ssh", "qemu-img"})

    def test_set_refuses_when_the_box_identity_is_missing(self) -> None:
        host, manifest = restore_host(identity=False)
        result = fullrestore.select_set(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn(str(AGE_IDENTITY_PATH), result.detail)
        self.assertEqual(
            result.fix, "Run sudo python3 -m gideon host provision --only age-identity, then retry acceptance."
        )
        self.assertNotIn("age-keygen", [call[0][0] for call in host.calls])
        self.assertTrue(any(manifest.label in path for path in host.files))

    def test_set_refuses_when_the_box_recipient_is_not_in_the_manifest(self) -> None:
        host, manifest = restore_host(recipient="age1other")
        result = fullrestore.select_set(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn(manifest.label, result.detail)
        self.assertEqual(
            result.fix,
            "Run sudo python3 -m gideon backup run --full so the newest set is sealed "
            "to the box identity, then retry acceptance.",
        )
        self.assertFalse(
            any(call[0][0] in {"virsh", "ssh", "qemu-img"} for call in host.calls)
        )

    def test_set_refuses_when_four_copies_do_not_fit_under_harness_root(self) -> None:
        host, manifest = restore_host(free_space=39)
        result = fullrestore.select_set(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn(str(HARNESS_ROOT), result.detail)
        self.assertIn(manifest.label, result.detail)
        self.assertIn(str(HARNESS_ROOT), result.fix)

    def test_set_accepts_matching_identity_without_reading_or_recording_its_text(self) -> None:
        host, manifest = restore_host()
        ctx = harness_context(host)
        result = fullrestore.select_set(ctx)
        secret = host.files[str(AGE_IDENTITY_PATH)]

        self.assertTrue(result.ok, result.detail)
        self.assertIn(manifest.label, result.detail)
        self.assertIn(manifest.release, result.detail)
        self.assertIn("2 recipients", result.detail)
        self.assertIn("10 bytes", result.detail)
        self.assertIn("40 bytes free", result.detail)
        self.assertIsNotNone(ctx.restore_set)
        assert ctx.restore_set is not None
        self.assertEqual(ctx.restore_set.label, manifest.label)
        self.assertEqual(ctx.box_recipient, "age1box")
        recorded = repr(host.calls) + repr(host.writes)
        self.assertNotIn(secret, recorded)
        identity_calls = [
            call[0]
            for call in host.calls
            if str(AGE_IDENTITY_PATH) in call[0]
        ]
        self.assertEqual(identity_calls, [("age-keygen", "-y", str(AGE_IDENTITY_PATH))])

    def test_set_refuses_a_manifest_without_gideon_ids(self) -> None:
        host, manifest = restore_host()
        without_record = replace(manifest, gideon_ids=None)
        host.files[backupset.set_dir(manifest.label) + "/manifest.json"] = (
            without_record.to_json()
        )

        result = fullrestore.select_set(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn(manifest.label, result.detail)
        self.assertIn("records no gideon ids", result.detail)
        self.assertEqual(
            result.fix,
            "Run sudo python3 -m gideon backup run from the release's checkout so the "
            "newest set records them, then retry acceptance.",
        )
        self.assertFalse(any(call[0][0] == "df" for call in host.calls))

    def test_compare_counts_accepts_equal_tables_and_the_restore_audit_row(self) -> None:
        expected = {
            "gideon": {
                "public.audit_log": 2,
                "public.audit_log_202609": 2,
                "public.users": 3,
            },
            "openwebui": {"main.chats": 4},
        }
        observed = {database: dict(counts) for database, counts in expected.items()}
        observed["gideon"]["public.audit_log"] += 1
        observed["gideon"]["public.audit_log_202609"] += 1

        self.assertEqual(fullrestore.compare_counts(expected, observed), ())

    def test_compare_counts_accepts_a_new_current_audit_partition_with_one_row(self) -> None:
        expected = {
            "gideon": {
                "public.audit_log": 2,
                "public.audit_log_202609": 2,
            }
        }
        observed = {
            "gideon": {
                "public.audit_log": 3,
                "public.audit_log_202609": 2,
                "public.audit_log_202610": 1,
            }
        }

        self.assertEqual(fullrestore.compare_counts(expected, observed), ())

    def test_compare_counts_rejects_missing_unexpected_or_unequal_tables(self) -> None:
        expected: dict[str, dict[str, int]] = {"gideon": {"public.users": 3}}

        missing: dict[str, dict[str, int]] = {"gideon": {}}
        unexpected: dict[str, dict[str, int]] = {
            "gideon": {"public.users": 3, "public.extra": 1}
        }
        unequal: dict[str, dict[str, int]] = {"gideon": {"public.users": 4}}

        for observed in (missing, unexpected, unequal):
            with self.subTest(observed=observed):
                self.assertTrue(fullrestore.compare_counts(expected, observed))

    def test_compare_counts_lets_the_queue_tables_fall_short_and_never_exceed(self) -> None:
        # v0.4.0's fourth cut: one `retry_stalled_jobs` run after the copy.
        expected = {
            "gideon": {
                "public.procrastinate_events": 210912,
                "public.procrastinate_jobs": 70280,
                "public.users": 3,
            },
            "openwebui": {"main.chats": 4},
        }
        short = {database: dict(counts) for database, counts in expected.items()}
        short["gideon"]["public.procrastinate_events"] -= 3
        short["gideon"]["public.procrastinate_jobs"] -= 1

        self.assertEqual(fullrestore.compare_counts(expected, short), ())
        detail = fullrestore._counts_detail(expected, short, ())
        self.assertIn("queue short of the manifest", detail)
        self.assertIn("gideon.public.procrastinate_events 210912 -> 210909", detail)
        self.assertIn("gideon.public.procrastinate_jobs 70280 -> 70279", detail)
        self.assertNotIn("queue short", fullrestore._counts_detail(expected, expected, ()))

        for name in fullrestore.QUEUE_TABLES:
            above = {database: dict(counts) for database, counts in expected.items()}
            above["gideon"][name] += 1
            absent = {database: dict(counts) for database, counts in expected.items()}
            del absent["gideon"][name]
            for observed in (above, absent):
                with self.subTest(name=name, observed=observed["gideon"]):
                    self.assertEqual(fullrestore.compare_counts(expected, observed), (f"gideon.{name}",))
        # The rule names the product database's queue alone; elsewhere a table is exact.
        other = {"openwebui": {"public.procrastinate_jobs": 5}}
        self.assertTrue(fullrestore.compare_counts(other, {"openwebui": {"public.procrastinate_jobs": 4}}))
        self.assertTrue(
            fullrestore.compare_counts(expected, {**short, "gideon": {**short["gideon"], "public.users": 2}})
        )

    def test_compare_counts_rejects_two_audit_partitions_one_higher(self) -> None:
        expected = {
            "gideon": {
                "public.audit_log": 2,
                "public.audit_log_202609": 2,
                "public.audit_log_202610": 2,
            }
        }
        observed = {
            "gideon": {
                "public.audit_log": 3,
                "public.audit_log_202609": 3,
                "public.audit_log_202610": 3,
            }
        }

        self.assertTrue(fullrestore.compare_counts(expected, observed))

    def test_passphrase_extracts_only_the_member_and_keeps_both_streams_private(self) -> None:
        planted = "fictitious-passphrase-in-decoder-output"
        for code in (0, 7):
            with self.subTest(code=code):
                host, ctx, manifest = restore_context()
                path = secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)
                member = f"secrets/{REPOSITORY_PASSPHRASE_NAME}"
                owner = f"root:{secrets.SERVICE_GROUP}"
                inner = (
                    f'tar -x -C {path.parent.parent} "$1" && chown {owner} "$2" && '
                    'chmod 0440 "$2" && test -s "$2"'
                )
                script = shlex.join(["sudo", "sh", "-c", inner, "sh", member, str(path)])
                tarball = f"{backupset.set_dir(manifest.label)}/{backupset.TARBALL_NAME}"
                age = shlex.join(["age", "-d", "-i", str(AGE_IDENTITY_PATH), tarball])
                pipeline = age + " | " + shlex.join(vm.ssh_argv(ctx, script))
                command = ("bash", "-o", "pipefail", "-c", pipeline)
                host.commands[command] = completed(command, code, stdout=planted, stderr=planted)

                result = fullrestore.place_passphrase(ctx)

                self.assertEqual([call[0] for call in host.calls], [command])
                self.assertIsNone(host.calls[0][2])
                self.assertEqual(host.writes, [])
                self.assertNotIn(planted, repr((result, host.calls, host.writes, host.files)))
                if code:
                    self.assertFalse(result.ok)
                    self.assertIn(f"exited {code}", result.detail)
                    self.assertIn(manifest.label, result.fix)
                    self.assertIn(tarball, result.fix)
                    self.assertIn(member, result.fix)
                else:
                    self.assertTrue(result.ok, result.detail)
                    self.assertIn(manifest.label, result.detail)
                    self.assertIn(str(path), result.detail)
                    self.assertIn(f"{owner} 0440", result.detail)

    def test_passphrase_reports_the_exception_type_and_set_without_diagnostics(self) -> None:
        host, ctx, manifest = restore_context()
        with patch.object(host, "run", side_effect=OSError("fictitious decoder input")):
            result = fullrestore.place_passphrase(ctx)

        self.assertFalse(result.ok)
        self.assertIn("OSError", result.detail)
        self.assertNotIn("fictitious decoder input", repr(result))
        self.assertIn(manifest.label, result.fix)

    def test_passphrase_requires_a_selected_set_and_vm_address_before_running(self) -> None:
        for missing in ("set", "address"):
            with self.subTest(missing=missing):
                host, ctx, _manifest = restore_context()
                if missing == "set":
                    ctx.restore_set = None
                else:
                    ctx.address = None

                result = fullrestore.place_passphrase(ctx)

                self.assertFalse(result.ok)
                self.assertEqual(host.calls, [])

    def test_first_apply_requires_a_secrets_row_that_kept_the_passphrase(self) -> None:
        for detail, ok in (
            (f"created generated secrets: other, {REPOSITORY_PASSPHRASE_NAME}, third", False),
            (f"created generated secrets: other, {REPOSITORY_PASSPHRASE_NAME}_extra", True),
            ("no generated secret was missing", True),
            (None, False),
        ):
            with self.subTest(detail=detail):
                host, ctx, _manifest = restore_context()
                command = vm_product_argv(ctx, ["python3", "-m", "gideon", "apply"], "apply.txt")
                text = "apply: ok — applied\n"
                if detail is not None:
                    text = f"secrets: ok — {detail}\n" + text
                host.commands[command] = completed(command, stdout=text)

                result = fullrestore.apply_fresh(ctx)

                self.assertEqual(result.ok, ok, result.detail)
                if not ok:
                    self.assertIn("secrets" if detail is None else REPOSITORY_PASSPHRASE_NAME, result.detail)
                    self.assertIn("apply.txt", result.detail)
                    self.assertEqual(result.fix, fullrestore.FULL_RESTORE_FIX)

    def test_snapshot_copies_the_set_records_push_and_finalizes_last(self) -> None:
        host, ctx, manifest = restore_context()
        fixed = datetime(2026, 9, 17, 2, tzinfo=UTC)
        label = backupset.nightly_label(fixed)
        partial = f"{services.ACCEPTANCE_TARGET_PATH}/{label}{backupset.PARTIAL_SUFFIX}"
        final = f"{services.ACCEPTANCE_TARGET_PATH}/{label}"
        create = vm_root_argv(ctx, f"install -d -m 0750 {partial}")
        chown = vm_root_argv(
            ctx,
            f"chown -R {services.ACCEPTANCE_TARGET_USER}:{services.ACCEPTANCE_TARGET_USER} {partial}",
        )
        finalize = vm_root_argv(ctx, f"mv -- {partial} {final}")
        rsync = (
            "rsync",
            "-aH",
            "--no-owner",
            "--no-group",
            "--relative",
            "--stats",
            "-e",
            vm.ssh_option_string(ctx),
            "--rsync-path",
            "sudo rsync",
            f"{backupset.STAGING}/./sets/{manifest.label}",
            f"{backupset.STAGING}/./{CIPHER_REPOSITORY_ROOT}",
            f"{vm.CSA_ACCOUNT}@{ctx.address}:{partial}/",
        )
        host.commands[create] = completed(create)
        host.commands[rsync] = completed(
            rsync,
            stdout="Total file size: 10 bytes\nTotal transferred file size: 7 bytes\n",
        )
        host.commands[chown] = completed(chown)
        host.commands[finalize] = completed(finalize)

        with patch.object(fullrestore, "_now", return_value=fixed):
            result = fullrestore.snapshot(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertIn("-aH", rsync)
        self.assertIn("--no-owner", rsync)
        self.assertIn("--no-group", rsync)
        self.assertIn("--relative", rsync)
        self.assertIn(f"{backupset.STAGING}/./sets/{manifest.label}", rsync)
        self.assertIn(f"{backupset.STAGING}/./{CIPHER_REPOSITORY_ROOT}", rsync)
        copied = next(call[0] for call in host.calls if call[0][0] == "rsync")
        self.assertNotIn(PLAIN_REPOSITORY_ROOT, [Path(word).name for word in copied])
        self.assertIn(vm.CSA_ACCOUNT, rsync[-1])
        self.assertTrue(rsync[-1].endswith(f"{services.ACCEPTANCE_TARGET_PATH}/{label}.partial/"))
        expected_record = backupset.PushRecord(
            label, fixed, manifest.label, manifest.archive_through
        ).to_json()
        record_calls = [call for call in host.calls if call[2] == expected_record]
        self.assertEqual(len(record_calls), 1)
        ssh_calls = [call[0] for call in host.calls if call[0][0] == "ssh"]
        # Two root commands: vm.run_as_root's sudo covers the first command of a
        # script alone, so a chained `chown && mv` renamed as the CSA account.
        self.assertEqual(ssh_calls[-2:], [chown, finalize])
        self.assertIn(label, result.detail)
        self.assertIn("7 bytes", result.detail)

    def test_snapshot_copies_the_store_a_set_pins_in_staging(self) -> None:
        # v0.4.0's first full restore: a set of the staging-store form reached
        # the VM without the shared store copy, and the fetch's reown refused.
        host, ctx, pinned, _ = restore_context_with_store()
        staged = replace(pinned, version=backupset.STORE_IN_STAGING_VERSION)
        assert ctx.restore_set is not None
        ctx.restore_set = replace(ctx.restore_set, manifest=staged)
        self.assertEqual(
            fullrestore._staged_store(staged), (f"{backupset.STAGING}/./{STORE_ROW.name}",)
        )
        self.assertEqual(fullrestore._staged_store(pinned), ())
        fixed = datetime(2026, 9, 17, 2, tzinfo=UTC)
        partial = f"{services.ACCEPTANCE_TARGET_PATH}/{backupset.nightly_label(fixed)}{backupset.PARTIAL_SUFFIX}"
        create = vm_root_argv(ctx, f"install -d -m 0750 {partial}")
        rsync = (
            "rsync", "-aH", "--no-owner", "--no-group", "--relative", "--stats",
            "-e", vm.ssh_option_string(ctx), "--rsync-path", "sudo rsync",
            f"{backupset.STAGING}/./sets/{staged.label}",
            f"{backupset.STAGING}/./{CIPHER_REPOSITORY_ROOT}",
            f"{backupset.STAGING}/./{STORE_ROW.name}",
            f"{vm.CSA_ACCOUNT}@{ctx.address}:{partial}/",
        )
        host.commands[create] = completed(create)
        host.commands[rsync] = completed(rsync, returncode=23, stderr="copy failed")

        with patch.object(fullrestore, "_now", return_value=fixed):
            result = fullrestore.snapshot(ctx)

        self.assertFalse(result.ok)
        self.assertIn(rsync, [call[0] for call in host.calls])

    def test_snapshot_refuses_a_nonzero_rsync_without_finalizing(self) -> None:
        host, ctx, manifest = restore_context()
        label = backupset.nightly_label(datetime(2026, 9, 17, 2, tzinfo=UTC))
        partial = f"{services.ACCEPTANCE_TARGET_PATH}/{label}{backupset.PARTIAL_SUFFIX}"
        create = vm_root_argv(ctx, f"install -d -m 0750 {partial}")
        rsync = (
            "rsync", "-aH", "--no-owner", "--no-group", "--relative", "--stats",
            "-e", vm.ssh_option_string(ctx), "--rsync-path", "sudo rsync",
            f"{backupset.STAGING}/./sets/{manifest.label}",
            f"{backupset.STAGING}/./{CIPHER_REPOSITORY_ROOT}",
            f"{vm.CSA_ACCOUNT}@{ctx.address}:{partial}/",
        )
        host.commands[create] = completed(create)
        host.commands[rsync] = completed(rsync, returncode=23, stderr="copy failed")

        with patch.object(fullrestore, "_now", return_value=datetime(2026, 9, 17, 2, tzinfo=UTC)):
            result = fullrestore.snapshot(ctx)

        self.assertFalse(result.ok)
        self.assertIn("rsync snapshot copy failed", result.detail)
        self.assertNotIn(backupset.PUSH_RECORD_NAME, repr(host.calls))

    def test_restore_accepts_the_fresh_stack_row_without_compose_down(self) -> None:
        host, ctx, manifest = restore_context()
        ctx.snapshot_label = "20260917T020000Z"
        transcript = (
            f"select: ok — snapshot={ctx.snapshot_label}\n"
            f"pre-restore: ok — {host_restore.FRESH_STACK_SKIPPED_DETAIL}\n"
            f"fetch: ok — selected set {manifest.label}\n"
            f"files: ok — {host_restore.REOWN_MAPPED_DETAIL}\n"
            f"stores: ok — {level.level_clauses(level.LevelReport((), (), ()))[0]}\n"
            "next: ok — restored\n"
            "Secrets: a rebuilt box\n"
        )
        restore_argv = vm_product_argv(
            ctx,
            ["python3", "-m", "gideon", "restore", "--from", "target"],
            "restore.txt",
            forwards=(fullrestore.REGISTRY_FORWARD,),
        )
        host.commands[restore_argv] = completed(restore_argv, stdout=transcript)

        restored = fullrestore.restore_target(ctx)

        self.assertTrue(restored.ok, restored.detail)
        # The stack is left running: no compose down reaches the VM at all.
        down_script = shlex.join(stack.compose_argv("/etc/gideon/rendered", "down"))
        self.assertNotIn(down_script, repr(host.calls))
        # The restored build-box tree pulls from the VM's loopback registry port.
        forward = restore_argv.index("-R")
        self.assertEqual(restore_argv[forward + 1], "127.0.0.1:5000:127.0.0.1:5000")
        self.assertIn("ExitOnForwardFailure=yes", restore_argv)
        # Docker 29.10 trusts that port as plain only once it is named, so the
        # trust step runs first, its program on stdin.
        trust_argv = tuple(vm.ssh_argv(ctx, fullrestore.TRUST_FORWARD_SCRIPT))
        commands = [call[0] for call in host.calls]
        self.assertLess(commands.index(trust_argv), commands.index(restore_argv))
        trust_call = host.calls[commands.index(trust_argv)]
        self.assertEqual(trust_call[2], fullrestore.TRUST_FORWARD_PROGRAM)
        self.assertIn("127.0.0.1:5000", shlex.split(trust_argv[-1])[0])

    def test_restore_refuses_when_the_registry_forward_cannot_be_named_plain(self) -> None:
        host, ctx, _manifest = restore_context()
        ctx.snapshot_label = "20260917T020000Z"
        trust_argv = tuple(vm.ssh_argv(ctx, fullrestore.TRUST_FORWARD_SCRIPT))
        host.commands[trust_argv] = completed(
            trust_argv, returncode=1, stderr="Docker does not name 127.0.0.1:5000 plain after the reload"
        )

        restored = fullrestore.restore_target(ctx)

        self.assertFalse(restored.ok)
        self.assertEqual(restored.name, "restore")
        self.assertIn("127.0.0.1:5000", restored.detail)
        self.assertIn("/etc/docker/daemon.json", restored.detail)
        self.assertNotIn("gideon restore", repr(host.calls))

    def test_trust_forward_program_appends_once_and_reloads_only_on_change(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            calls = root / "calls"
            (bin_dir / "systemctl").write_text(f'#!/bin/sh\necho "systemctl $*" >> {calls}\n')
            (bin_dir / "docker").write_text(
                "#!/bin/sh\n"
                f'echo "docker $1" >> {calls}\n'
                """echo '{"127.0.0.1:5000":{"Secure":false},"192.0.2.1:5000":{"Secure":false}}'\n"""
            )
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            daemon = root / "daemon.json"
            daemon.write_text(
                json.dumps({"insecure-registries": ["192.0.2.1:5000"], "log-driver": "journald"})
            )
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            argv = ["python3", "-", str(daemon), fullrestore.REGISTRY_LOOPBACK]
            for _ in range(2):
                ran = subprocess.run(
                    argv, input=fullrestore.TRUST_FORWARD_PROGRAM, env=env,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(ran.stdout, "Docker names 127.0.0.1:5000 plain\n")

            settings = json.loads(daemon.read_text())
            self.assertEqual(settings["insecure-registries"], ["192.0.2.1:5000", "127.0.0.1:5000"])
            self.assertEqual(settings["log-driver"], "journald")
            self.assertEqual(daemon.stat().st_mode & 0o777, 0o644)
            self.assertEqual(
                calls.read_text().splitlines(),
                ["systemctl reload docker", "docker info", "docker info"],
            )

    def test_trust_forward_program_fails_when_docker_keeps_the_forward_secure(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
            (bin_dir / "docker").write_text("""#!/bin/sh\necho '{"127.0.0.1:5000":{"Secure":true}}'\n""")
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            daemon = root / "daemon.json"
            daemon.write_text("{}")
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
            program = fullrestore.TRUST_FORWARD_PROGRAM.replace("time.sleep(1)", "time.sleep(0)")
            ran = subprocess.run(
                ["python3", "-", str(daemon), fullrestore.REGISTRY_LOOPBACK],
                input=program, env=env, capture_output=True, text=True, check=False,
            )

            self.assertEqual(ran.returncode, 1)
            self.assertIn("Docker does not name 127.0.0.1:5000 plain after the reload", ran.stderr)

    def test_restore_requires_recovery_clauses_for_roots_in_the_set(self) -> None:
        host, ctx, manifest = restore_context()
        ctx.snapshot_label = "20260917T020000Z"
        roots = tuple(
            root for root in backupset.inventory_roots(manifest.checkout)
            if root.set_may_predate
        )
        self.assertEqual(len(roots), 2)
        clauses = tuple(
            derivedstores.recovery_clause(result)
            for result in (
                derivedstores.StoreRecovery("qdrant", ("example",), 1.2, False),
                derivedstores.StoreRecovery("opensearch", ("example",), 3.4, False),
            )
        )
        skipped = tuple(
            derivedstores.no_snapshot_clause(store)
            for store in ("qdrant", "opensearch")
        )
        command = vm_product_argv(
            ctx, ["python3", "-m", "gideon", "restore", "--from", "target"],
            "restore.txt", forwards=(fullrestore.REGISTRY_FORWARD,),
        )
        base = (
            f"select: ok — snapshot={ctx.snapshot_label}\n"
            f"pre-restore: ok — {host_restore.FRESH_STACK_SKIPPED_DETAIL}\n"
            f"fetch: ok — selected set {manifest.label}\n"
            f"files: ok — {host_restore.REOWN_MAPPED_DETAIL}\n"
        )
        ending = "next: ok — restored\nSecrets: a rebuilt box\n"
        cases = (
            ((roots[0].name, roots[1].name), clauses, True, ""),
            ((roots[0].name, roots[1].name), (clauses[0],), False, "opensearch"),
            ((roots[0].name, roots[1].name), (clauses[1],), False, "qdrant"),
            ((roots[0].name, roots[1].name), skipped, True, ""),
            ((), (), True, ""),
        )
        for held, row_clauses, expected, missing in cases:
            with self.subTest(held=held, clauses=row_clauses):
                inventory = {
                    **manifest.inventory,
                    **dict.fromkeys(held, ()),
                }
                selected = replace(manifest, inventory=inventory)
                assert ctx.restore_set is not None
                ctx.restore_set = replace(ctx.restore_set, manifest=selected)
                stores_row = "stores: ok — " + "; ".join((
                    *row_clauses, *level.level_clauses(level.LevelReport((), (), ())),
                )) + "\n"
                host.commands[command] = completed(command, stdout=base + stores_row + ending)
                result = fullrestore.restore_target(ctx)
                self.assertEqual(result.ok, expected, result.detail)
                if missing:
                    self.assertIn(missing, result.detail)

    def test_restore_requires_every_level_clause_to_match_and_at_least_one_present(self) -> None:
        host, ctx, manifest = restore_context()
        ctx.snapshot_label = "20260917T020000Z"
        command = vm_product_argv(
            ctx, ["python3", "-m", "gideon", "restore", "--from", "target"],
            "restore.txt", forwards=(fullrestore.REGISTRY_FORWARD,),
        )
        base = (
            f"select: ok — snapshot={ctx.snapshot_label}\n"
            f"pre-restore: ok — {host_restore.FRESH_STACK_SKIPPED_DETAIL}\n"
            f"fetch: ok — selected set {manifest.label}\n"
            f"files: ok — {host_restore.REOWN_MAPPED_DETAIL}\n"
        )
        ending = "next: ok — restored\nSecrets: a rebuilt box\n"
        outcome = level.LevelOutcome(
            "fictitious-generation", "caselaw", "built", "whole",
            7, 7, 11, 11, None, None, "corpus-2099-01-03",
        )
        outcomes = (
            outcome,
            replace(outcome, name="fictitious-short-generation", outcome="demoted", dense_count=0),
        )
        valid = level.level_clauses(level.LevelReport(outcomes, (), ()))
        empty = level.level_clauses(level.LevelReport((), (), ()))
        invalid = "level fictitious-generation: unrecognised outcome"
        cases = (
            (valid, True, ""), (empty, True, ""),
            ((), False, "level clause"),
            (("the store tier running",), False, "level clause"),
            ((*valid, invalid), False, invalid),
            ((valid[0] + " extra",), False, valid[0] + " extra"),
            (("levelled without a recorded outcome",), False, "levelled without a recorded outcome"),
        )
        for clauses, expected, issue in cases:
            with self.subTest(clauses=clauses):
                stores_row = f"stores: ok — {'; '.join(clauses)}\n" if clauses else ""
                host.commands[command] = completed(command, stdout=base + stores_row + ending)
                result = fullrestore.restore_target(ctx)
                self.assertEqual(result.ok, expected, result.detail)
                if not expected:
                    self.assertIn(issue, result.detail)
                    self.assertIn("restore.txt", result.detail)
                    self.assertEqual(result.fix, fullrestore.FULL_RESTORE_FIX)

    def test_restore_requires_the_pinned_store_clause_ending_with_nothing_left_out(self) -> None:
        host, ctx, value, _name = restore_context_with_store()
        ctx.snapshot_label = "20260917T020000Z"
        base = (
            f"select: ok — snapshot={ctx.snapshot_label}\n"
            f"pre-restore: ok — {host_restore.FRESH_STACK_SKIPPED_DETAIL}\n"
            f"fetch: ok — selected set {value.label}\n"
        )
        ending = (
            f"stores: ok — {level.level_clauses(level.LevelReport((), (), ()))[0]}\n"
            "next: ok — restored\nSecrets: a rebuilt box\n"
        )
        command = vm_product_argv(
            ctx, ["python3", "-m", "gideon", "restore", "--from", "target"],
            "restore.txt", forwards=(fullrestore.REGISTRY_FORWARD,),
        )
        good_clause = f"{STORE_ROW.name}: added 1 object(s), {backuproots.NOTHING_LEFT_OUT_DETAIL}"
        for clause, expected in ((good_clause, True), (f"{STORE_ROW.name}: added 0 object(s), 1 left out", False)):
            with self.subTest(clause=clause):
                host.commands[command] = completed(
                    command,
                    stdout=base + f"files: ok — {clause}; {host_restore.REOWN_MAPPED_DETAIL}\n" + ending,
                )
                result = fullrestore.restore_target(ctx)
                self.assertEqual(result.ok, expected)
                if not expected:
                    self.assertIn("store clause", result.detail)

    def test_store_stage_checks_objects_owners_group_and_modes(self) -> None:
        host, ctx, value, name = restore_context_with_store()
        pin = value.listings[STORE_ROW.name]
        root = Path(STORE_ROW.source)
        object_path = cas.object_path(name, root)
        group_command = vm_root_argv(ctx, "getent group gideon")
        find_script = shlex.join(["find", str(root), "-mindepth", "1", "-printf", r"%p\0%y\0%U\0%G\0%m\0"])
        find_command = vm_root_argv(ctx, find_script)

        def record(path: Path, kind: str, uid: int, mode: int, *, gid: int = 983) -> str:
            return "\0".join((str(path), kind, str(uid), str(gid), f"{mode:o}")) + "\0"

        records = "".join(
            record(path, kind, 0, mode)
            for path, kind, mode in (
                (object_path.parent.parent, "d", cas.DIRECTORY_MODE),
                (object_path.parent, "d", cas.DIRECTORY_MODE),
                (object_path, "f", cas.OBJECT_MODE),
            )
        )
        host.commands[group_command] = completed(group_command, stdout="gideon:x:983:\n")
        host.commands[find_command] = completed(find_command, stdout=records)

        result = fullrestore.store(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertIn(f"{pin.objects} object(s)", result.detail)
        self.assertEqual([call[0] for call in host.calls], [group_command, find_command])

        for listing, offender in (
            (record(object_path, "f", 1, cas.OBJECT_MODE), str(object_path)),
            (record(object_path, "f", 0, cas.OBJECT_MODE, gid=984), str(object_path)),
            (record(object_path.parent, "d", 0, 0o755), str(object_path.parent)),
            (record(object_path, "l", 0, cas.OBJECT_MODE), str(object_path)),
        ):
            with self.subTest(offender=offender, listing=listing):
                host.commands[find_command] = completed(find_command, stdout=listing)
                refused = fullrestore.store(ctx)
                self.assertFalse(refused.ok)
                self.assertIn(offender, refused.detail)

        host.commands[find_command] = completed(find_command, stdout="")
        missing = fullrestore.store(ctx)
        self.assertFalse(missing.ok)
        self.assertIn(f"set pins {pin.objects}", missing.detail)

    def test_store_stage_skips_a_set_without_a_pin_and_refuses_failed_vm_tools(self) -> None:
        host, ctx, _value = restore_context()
        skipped = fullrestore.store(ctx)
        self.assertTrue(skipped.ok)
        self.assertIn("skipped", skipped.detail)
        self.assertEqual(host.calls, [])

        host, ctx, _value, _name = restore_context_with_store()
        group_command = vm_root_argv(ctx, "getent group gideon")
        host.commands[group_command] = completed(group_command, returncode=1, stderr="denied")
        refused = fullrestore.store(ctx)
        self.assertFalse(refused.ok)
        self.assertIn("gideon group", refused.detail)
        self.assertIn("denied", refused.detail)

        find_script = shlex.join(["find", STORE_ROW.source, "-mindepth", "1", "-printf", r"%p\0%y\0%U\0%G\0%m\0"])
        find_command = vm_root_argv(ctx, find_script)
        host.commands[group_command] = completed(group_command, stdout="gideon:x:983:\n")
        host.commands[find_command] = completed(find_command, returncode=1, stderr="find denied")
        refused = fullrestore.store(ctx)
        self.assertFalse(refused.ok)
        self.assertIn("find denied", refused.detail)

    def test_restore_checks_the_snapshot_fetch_skip_secrets_and_refusals(self) -> None:
        cases = (
            ("select: ok — snapshot=other\n", "snapshot="),
            ("pre-restore: ok — skipped (stack not running)\n", "pre-restore row"),
            ("Secrets: the secrets on disk are the set\n", "Secrets line"),
            ("fetch: refuse — failed\n", "refusal row"),
            ("files: ok — restored\n", "files row"),
        )
        for line, expected in cases:
            with self.subTest(line=line):
                host, ctx, manifest = restore_context()
                ctx.snapshot_label = "20260917T020000Z"
                select_line = line if line.startswith("select:") else "select: ok — snapshot=20260917T020000Z"
                pre_restore_line = (
                    line
                    if line.startswith("pre-restore:")
                    else f"pre-restore: ok — {host_restore.FRESH_STACK_SKIPPED_DETAIL}"
                )
                fetch_line = line if line.startswith("fetch:") else f"fetch: ok — selected set {manifest.label}"
                files_line = (
                    line
                    if line.startswith("files:")
                    else f"files: ok — {host_restore.REOWN_MAPPED_DETAIL}"
                )
                secrets_line = line if line.startswith("Secrets:") else "Secrets: a rebuilt box"
                transcript = (
                    f"{select_line}\n{pre_restore_line}\n{fetch_line}\n{files_line}\n"
                    f"stores: ok — {level.level_clauses(level.LevelReport((), (), ()))[0]}\n"
                    f"next: ok — restored\n{secrets_line}\n"
                )
                command = vm_product_argv(
                    ctx,
                    ["python3", "-m", "gideon", "restore", "--from", "target"],
                    "restore.txt",
                    forwards=(fullrestore.REGISTRY_FORWARD,),
                )
                host.commands[command] = completed(command, stdout=transcript)
                result = fullrestore.restore_target(ctx)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.detail)
                self.assertIn("restore.txt", result.detail)

    def test_counts_put_sql_on_stdin_and_report_only_count_mismatches(self) -> None:
        host, ctx, _manifest = restore_context()
        observed = {
            "gideon": {
                "public.audit_log": 3,
                "public.audit_log_202609": 3,
                "public.users": 3,
            },
            "openwebui": {"main.chats": 4},
        }
        for database in sorted(observed):
            tables = sorted(observed[database])
            listing = "\n".join(tables) + "\n"
            counts = "".join(f"{table}|{observed[database][table]}\n" for table in tables)
            command = vm_sql_argv(ctx, database)
            host.commands[command] = [
                completed(command, stdout=listing),
                completed(command, stdout=counts),
            ]

        result = fullrestore.counts(ctx)

        self.assertTrue(result.ok, result.detail)
        sql_calls = [call for call in host.calls if call[0] in {vm_sql_argv(ctx, "gideon"), vm_sql_argv(ctx, "openwebui")}]
        self.assertTrue(all(call[2] is not None for call in sql_calls))
        self.assertTrue(all("SELECT" not in " ".join(call[0]) for call in sql_calls))

        host, ctx, manifest = restore_context()
        mismatch = {
            "gideon": {"public.audit_log": 3, "public.audit_log_202609": 3, "public.users": 4},
            "openwebui": {"main.chats": 4},
        }
        for database in sorted(mismatch):
            tables = sorted(mismatch[database])
            command = vm_sql_argv(ctx, database)
            host.commands[command] = [
                completed(command, stdout="\n".join(tables) + "\n"),
                completed(command, stdout="".join(f"{table}|{mismatch[database][table]}\n" for table in tables)),
            ]
        result = fullrestore.counts(ctx)
        self.assertFalse(result.ok)
        self.assertIn("public.users", result.detail)
        self.assertIn("3 -> 4", result.detail)
        self.assertNotIn("row content", result.detail)

    def test_decrypt_uses_one_box_pipeline_and_never_echoes_streams(self) -> None:
        host, ctx, manifest = restore_context()
        selected = fullrestore.select_set(ctx)
        self.assertTrue(selected.ok, selected.detail)
        secret = host.files[str(AGE_IDENTITY_PATH)]
        pipeline = (
            shlex.join(["age", "-d", "-i", str(AGE_IDENTITY_PATH), f"{backupset.set_dir(manifest.label)}/{backupset.TARBALL_NAME}"])
            + " | "
            + shlex.join(vm.ssh_argv(ctx, "sudo tar -xv -C /etc/gideon"))
        )
        command = ("bash", "-o", "pipefail", "-c", pipeline)
        host.commands[command] = completed(command, stdout="one\ntwo\n")

        result = fullrestore.decrypt(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertIn("2 name(s)", result.detail)
        self.assertNotIn("one", result.detail)
        self.assertNotIn("two", result.detail)
        self.assertEqual([call[0] for call in host.calls if call[0][0] == "bash"], [command])
        self.assertIsNone(next(call for call in host.calls if call[0] == command)[2])
        self.assertNotIn(secret, repr(host.calls) + repr(host.writes))
        identity_calls = [
            call[0] for call in host.calls if str(AGE_IDENTITY_PATH) in " ".join(call[0])
        ]
        self.assertEqual(
            identity_calls,
            [("age-keygen", "-y", str(AGE_IDENTITY_PATH)), command],
        )
        self.assertIn("age -d", pipeline)
        self.assertIn("sudo tar -xv -C /etc/gideon", pipeline)

        host, ctx, manifest = restore_context()
        pipeline = (
            shlex.join(["age", "-d", "-i", str(AGE_IDENTITY_PATH), f"{backupset.set_dir(manifest.label)}/{backupset.TARBALL_NAME}"])
            + " | " + shlex.join(vm.ssh_argv(ctx, "sudo tar -xv -C /etc/gideon"))
        )
        command = ("bash", "-o", "pipefail", "-c", pipeline)
        host.commands[command] = completed(command, returncode=1, stdout="secret name\n", stderr="decoder quoted input")
        result = fullrestore.decrypt(ctx)
        self.assertFalse(result.ok)
        self.assertIn("exited 1", result.detail)
        self.assertNotIn("secret name", result.detail)
        self.assertNotIn("decoder quoted input", result.detail)

    def test_decrypt_reinstall_and_apply_again_keep_the_required_order(self) -> None:
        host, ctx, manifest = restore_context()
        decrypt_pipeline = (
            shlex.join(["age", "-d", "-i", str(AGE_IDENTITY_PATH), f"{backupset.set_dir(manifest.label)}/{backupset.TARBALL_NAME}"])
            + " | " + shlex.join(vm.ssh_argv(ctx, "sudo tar -xv -C /etc/gideon"))
        )
        decrypt_argv = ("bash", "-o", "pipefail", "-c", decrypt_pipeline)
        apply_argv = vm_product_argv(ctx, ["python3", "-m", "gideon", "apply"], "apply-2.txt")
        host.commands[decrypt_argv] = completed(decrypt_argv, stdout="/etc/gideon/site.yaml\n")
        host.commands[apply_argv] = completed(apply_argv, stdout="apply: ok — applied\n")
        ctx.services = ServiceMaterial("site\n", "ca\n", "cert\n", "key\n", "ldap\n", "smtp\n", "user")

        decrypted = fullrestore.decrypt(ctx)
        reinstalled = fullrestore.reinstall(ctx)
        applied = fullrestore.apply_again(ctx)

        self.assertTrue(decrypted.ok, decrypted.detail)
        self.assertTrue(reinstalled.ok, reinstalled.detail)
        self.assertTrue(applied.ok, applied.detail)
        calls = [call[0] for call in host.calls]
        decrypt_index = calls.index(decrypt_argv)
        apply_index = calls.index(apply_argv)
        site_writes = [
            index for index, call in enumerate(host.calls)
            if call[2] is not None and index > decrypt_index
        ]
        self.assertTrue(site_writes)
        self.assertLess(decrypt_index, site_writes[0])
        self.assertLess(max(site_writes), apply_index)

    def test_health_and_mode_check_release_services_and_no_gpu_model_servers(self) -> None:
        record = {
            "release": "v-test",
            "inputs": {"no_gpu": True},
            "services": {"postgres": "digest", "openwebui": "digest"},
        }
        listing = json.dumps([
            {"Service": "postgres", "State": "running", "Health": "healthy"},
            {"Service": "openwebui", "State": "running", "Health": "healthy"},
        ])

        def run_health(value: Mapping[str, object], ps: str | None) -> tuple[StageResult, FakeHost, HarnessContext]:
            host, ctx, manifest = restore_context()
            ctx.base_version = manifest.release
            cat = vm_root_argv(ctx, f"cat {rehearsal.APPLIED_RECORD}")
            host.commands[cat] = completed(cat, stdout=yaml.safe_dump(value))
            if ps is not None:
                ps_argv = vm_root_argv(ctx, shlex.join(stack.compose_argv("/etc/gideon/rendered", "ps", "--all", "--format", "json")))
                host.commands[ps_argv] = completed(ps_argv, stdout=ps)
            return fullrestore.health(ctx), host, ctx

        healthy, host, ctx = run_health(record, listing)
        self.assertTrue(healthy.ok, healthy.detail)
        self.assertEqual(ctx.services_listing, listing)
        marker = vm_root_argv(ctx, f"test -e {fullrestore.nogpu.NO_GPU_PATH}")
        host.commands[marker] = completed(marker)
        mode_result = fullrestore.mode(ctx)
        self.assertTrue(mode_result.ok, mode_result.detail)

        cases = (
            ({**record, "release": "v-other"}, listing, "release"),
            (record, json.dumps([{"Service": "postgres", "State": "exited", "Health": ""}]), "not running"),
        )
        for value, ps, expected in cases:
            with self.subTest(expected=expected):
                result, _host, _ctx = run_health(value, ps)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.detail)

        for member in MODEL_SERVERS:
            for value, ps, expected in (
                (
                    {
                        **record,
                        "services": {
                            **cast(dict[str, str], record["services"]),
                            member.service_name: "digest",
                        },
                    },
                    listing,
                    f"the applied record declares {member.service_name}",
                ),
                (
                    record,
                    json.dumps(
                        json.loads(listing)
                        + [{"Service": member.service_name, "State": "running", "Health": "healthy"}]
                    ),
                    f"the running project contains {member.service_name}",
                ),
            ):
                with self.subTest(expected=expected, ps=ps):
                    host, ctx, _manifest = restore_context()
                    ctx.applied_record = value
                    ctx.services_listing = ps
                    marker = vm_root_argv(ctx, f"test -e {fullrestore.nogpu.NO_GPU_PATH}")
                    host.commands[marker] = completed(marker)
                    result = fullrestore.mode(ctx)
                    self.assertFalse(result.ok)
                    self.assertIn(expected, result.detail)

    def test_users_program_prints_only_the_manifest_count_without_a_secret(self) -> None:
        def run_users(stdout: str) -> tuple[StageResult, tuple[str, ...]]:
            host, ctx, manifest = restore_context()
            selected = ctx.restore_set
            assert selected is not None
            row_counts = dict(manifest.row_counts)
            row_counts["openwebui"] = {"public.user": 3}
            ctx.restore_set = replace(
                selected, manifest=replace(manifest, row_counts=row_counts)
            )
            fullrestore.users(ctx)
            command = host.calls[-1][0]
            host.commands[command] = completed(command, stdout=stdout)
            result = fullrestore.users(ctx)
            return result, command

        result, command = run_users("3\n")
        self.assertTrue(result.ok, result.detail)
        program = command[-1]
        self.assertIn("print(len(", program)
        self.assertEqual(program.count("print("), 1)
        self.assertNotIn("AGE-SECRET-KEY-1", program)
        self.assertNotIn("A" * 58, program)
        self.assertIn("gideon_admin_api_key", program)
        self.assertIn("users_all()", program)

        for stdout, expected in (("4\n", "users 4"), ("not an integer\n", "did not print one integer")):
            with self.subTest(stdout=stdout):
                result, _command = run_users(stdout)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.detail)
                if not stdout.strip().isdigit():
                    self.assertNotIn(stdout.strip(), result.detail)

    def test_backup_requires_two_recipients_and_the_restored_first_recipient(self) -> None:
        def run_backup(recipients: tuple[str, ...]) -> StageResult:
            host, ctx, manifest = restore_context()
            new_label = "20260917T020000Z"
            new_manifest = restore_manifest(new_label, recipients=recipients)
            product = vm_product_argv(ctx, ["python3", "-m", "gideon", "backup", "run", "--full"], "backup.txt")
            listed = vm_root_argv(ctx, f"ls -1 {backupset.SETS_DIR}")
            manifest_argv = vm_root_argv(ctx, f"cat {backupset.set_dir(new_label)}/{backupset.MANIFEST_NAME}")
            host.commands[product] = completed(product, stdout="backup: ok — complete\n")
            host.commands[listed] = completed(listed, stdout=f"{manifest.label}\n{new_label}\n")
            host.commands[manifest_argv] = completed(manifest_argv, stdout=new_manifest.to_json())
            return fullrestore.backup(ctx)

        result = run_backup(("age1office", "age1box"))
        self.assertTrue(result.ok, result.detail)
        self.assertIn("20260917T020000Z", result.detail)
        self.assertIn("2 recipients", result.detail)
        for recipients, expected in ((("age1office",), "not 2"), (("age1other", "age1box"), "wrong first recipient")):
            with self.subTest(recipients=recipients):
                result = run_backup(recipients)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.detail)

    def test_audit_requires_one_restore_and_two_post_restore_backup_runs(self) -> None:
        label = restore_manifest().label
        restore_sql = f"SELECT count(*) FROM audit_log WHERE kind = 'restore' AND detail->>'set_label' = '{label}';\n"
        backup_sql = f"SELECT count(*) FROM audit_log WHERE kind = 'backup_run' AND at > (SELECT max(at) FROM audit_log WHERE kind = 'restore' AND detail->>'set_label' = '{label}');\n"

        def run_audit(restore_count: int, backup_count: int) -> tuple[StageResult, FakeHost]:
            host, ctx, _manifest = restore_context()
            command = vm_sql_argv(ctx, "gideon")
            host.commands[command] = [
                completed(command, stdout=f"{restore_count}\n"),
                completed(command, stdout=f"{backup_count}\n"),
            ]
            return fullrestore.audit(ctx), host

        result, host = run_audit(1, 2)
        self.assertTrue(result.ok, result.detail)
        inputs = [call[2] for call in host.calls if call[2] is not None]
        self.assertEqual(inputs, [restore_sql, backup_sql])
        self.assertTrue(all(label in cast(str, value) for value in inputs))
        for restore_count, backup_count in ((0, 2), (1, 1)):
            with self.subTest(restore_count=restore_count, backup_count=backup_count):
                result, _host = run_audit(restore_count, backup_count)
                self.assertFalse(result.ok)

    def test_run_product_redacts_the_box_site_value_in_the_transcript(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        loaded = host_site.load_site(SITE)
        assert loaded.config is not None
        ctx.site = loaded.config
        script = "cd /opt/gideon && sudo print-site 2>&1 | tee ~/acceptance/site.txt"
        command = tuple(vm.ssh_argv(ctx, script))
        host.commands[command] = completed(command, stdout=f"https://{ctx.site.hostname}/health\n")

        result, text = vm.run_product(ctx, "restore", "site.txt", ["print-site"])

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(text, "https://<hostname>/health\n")
        self.assertEqual(host.files[str(OUT / "07-site.txt")], text)

    def test_services_prepares_the_sink_and_site_before_boot(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        code, out, _err, _ = invoke(
            host, argv=["HEAD", "--name", "test-vm", "--until", "services"]
        )

        self.assertEqual(code, 0, out)
        self.assertIn("services: ok — prepared the acceptance CA, site, secrets, and SMTP sink", out)
        self.assertNotIn("boot:", out)

    def test_phase_two_runs_through_reboot_and_keep_reports_the_vm_address(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        code, out, _err, _ = invoke(
            host,
            argv=["HEAD", "--name", "test-vm", "--until", "reboot", "--keep"],
        )

        self.assertEqual(code, 0, out)
        self.assertIn("reboot: ok", out)
        self.assertIn("VM test-vm kept at 192.168.122.10", out)
        commands = [call[0] for call in host.calls]
        self.assertNotIn(("virsh", "destroy", "test-vm"), commands)
        self.assertNotIn(("virsh", "undefine", "test-vm", "--remove-all-storage"), commands)


class SyntheticSiteContracts(unittest.TestCase):
    def _prepared(
        self, name: str = "test-vm", *, box: str | None = None
    ) -> tuple[FakeHost, HarnessContext, FakeStandInFactory]:
        host = FakeHost(files=base_files())
        ctx = harness_context(host, name=name, stage="preflight")
        ctx.spec = replace(ctx.spec, synthetic_site=True)
        if box is not None:
            loaded = host_site.load_site_text(box)
            self.assertFalse(loaded.errors, loaded.errors)
            assert loaded.config is not None
            ctx.site = loaded.config
        factory = FakeStandInFactory()
        ctx.standin_factory = factory
        ctx.sink_factory = cast(SinkFactory, fake_sink_factory)
        result = services.prepare(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(len(factory.instances), 1)
        self.assertTrue(factory.instances[0].started)
        self.assertIs(ctx.standin, factory.instances[0])
        return host, ctx, factory

    def test_run_credentials_leaf_and_bound_listener_ports(self) -> None:
        for name, requested in ((DEFAULT_VM_NAME, 2636), ("test-vm", 0)):
            with self.subTest(name=name):
                host, ctx, factory = self._prepared(name)
                material = ctx.services
                assert material is not None and ctx.sink is not None
                self.assertNotIn(services.OFFICE_CA_PATH, host.reads)
                self.assertNotIn(services.LDAP_BIND_PASSWORD_PATH, host.reads)
                ca = ctx.spec.run_dir / services.CA_DIR_NAME
                root = host.files[str(ca / "root.pem")]
                self.assertEqual(material.ca_bundle_text, root)
                self.assertEqual(host.files[str(ca / "bundle.pem")], root)
                commands = [argv for argv, *_ in host.calls if argv[0] == "openssl"]
                self.assertEqual(len(commands), 7)
                self.assertIn(f"subjectAltName=IP:{services.ACCEPTANCE_BRIDGE_ADDRESS}", commands[5])
                self.assertIn(str(ca / "standin.key"), commands[5])
                self.assertIn(str(ca / "standin.csr"), commands[5])
                self.assertIn(str(ca / "standin.csr"), commands[6])
                self.assertEqual(
                    [word for word in commands[5] if word.startswith("/CN=")],
                    ["/CN=gideon-acceptance-standin"],
                )
                for extension in ("basicConstraints=", "keyUsage=", "extendedKeyUsage="):
                    expected = next(word for word in commands[3] if word.startswith(extension))
                    self.assertIn(expected, commands[5])
                self.assertIn(str(ca / "standin.pem"), commands[6])
                self.assertIn(str(ca / "root.pem"), commands[6])
                self.assertTrue(material.ldap_bind_password)
                self.assertNotEqual(material.ldap_bind_password, material.smtp_password)
                self.assertEqual(factory.kwargs, {
                    "address": services.ACCEPTANCE_BRIDGE_ADDRESS,
                    "port": requested,
                    "certfile": str(ca / "standin.pem"),
                    "keyfile": str(ca / "standin.key"),
                    "tree": services.SYNTHETIC_TREE,
                    "password": material.ldap_bind_password,
                })
                loaded = host_site.load_site_text(material.site_text)
                self.assertFalse(loaded.errors, loaded.errors)
                site = loaded.config
                assert site is not None
                self.assertEqual(site, ctx.vm_site)
                self.assertEqual(site.alerts.smtp.port, ctx.sink.port)
                ldap = site.auth.ldap
                self.assertEqual(ldap.host, services.ACCEPTANCE_BRIDGE_ADDRESS)
                self.assertEqual(ldap.port, factory.instances[0].port)
                tree = services.SYNTHETIC_TREE
                self.assertEqual(ldap.search_base, tree.base)
                self.assertEqual(ldap.bind_user, tree.bind_identity)
                self.assertEqual(tree.groups[ldap.users_group_dn], tuple(u.dn for u in tree.users))
                self.assertEqual(tree.groups[ldap.admins_group_dn], (tree.users[1].dn,))
                (mirror,) = ldap.mirror_group_dns
                self.assertEqual(tree.groups[mirror], (tree.users[2].dn,))
                self.assertEqual(site.office.timezone, services.SYNTHETIC_TIMEZONE)
                self.assertEqual(asdict(site.jurisdiction), services.SYNTHETIC_JURISDICTION)

    def test_constants_follow_example_and_default_line_carries_the_circuit(self) -> None:
        loaded = host_site.load_site_text(SITE.read_text())
        self.assertFalse(loaded.errors, loaded.errors)
        assert loaded.config is not None
        self.assertEqual(services.SYNTHETIC_TIMEZONE, loaded.config.office.timezone)
        self.assertEqual(services.SYNTHETIC_JURISDICTION, asdict(loaded.config.jurisdiction))
        directory = read_lockfile_directory(ROOT / "corpus/lockfiles")
        self.assertFalse(directory.errors, directory.errors)
        newest = directory.newest_on(None)
        assert newest is not None
        self.assertIn(services.SYNTHETIC_JURISDICTION["circuit"], newest.courts)

    def test_office_values_and_secrets_never_reach_the_vm(self) -> None:
        box = yaml.load((ROOT / "tests/fixtures/site/second-office.yaml").read_text(), Loader=host_site.SiteLoader)
        box["https_only_cidrs"] = ["192.0.2.0/27"]
        box["ssh_only_cidrs"] = ["192.0.2.32/27"]
        box["docker_address_pool"] = "198.18.0.0/20"
        box["auth"]["ldap"].update(users_group="FixtureReaders", admins_group="FixtureAdmins")
        host, ctx, _ = self._prepared(box=yaml.safe_dump(box))
        assert ctx.site is not None and ctx.vm_site is not None and ctx.services is not None
        self.assertNotIn(services.OFFICE_CA_PATH, host.reads)
        self.assertNotIn(services.LDAP_BIND_PASSWORD_PATH, host.reads)
        self.assertNotEqual(ctx.site.office, ctx.vm_site.office)
        self.assertNotEqual(ctx.site.jurisdiction, ctx.vm_site.jurisdiction)
        host.calls.clear()
        result = services.install_site(ctx)
        self.assertTrue(result.ok, result.detail)
        sent = [ctx.services.site_text]
        password = ctx.services.ldap_bind_password
        self.assertNotIn(password, ctx.services.site_text)
        self.assertNotIn(password, ctx.services.ca_bundle_text)
        destinations = []
        for command, env, stdin, _cwd in host.calls:
            self.assertEqual(command[0], "ssh")
            self.assertNotIn(password, shlex.join(command))
            self.assertNotIn(password, str(env))
            sent.extend(command)
            if env:
                sent.extend(env.values())
            if stdin is not None:
                sent.append(stdin)
                if password in stdin:
                    self.assertEqual(stdin, password)
                    destinations.append(command[-1])
        self.assertEqual(len(destinations), 1)
        self.assertIn(Path(services.LDAP_BIND_PASSWORD_PATH).name, destinations[0])
        rendered = "\n".join(sent)
        for path in (services.OFFICE_CA_PATH, services.LDAP_BIND_PASSWORD_PATH):
            self.assertNotIn(host.files[path].strip(), rendered)
        for spec in host_site.FIELD_REGISTRY:
            if not spec.office_value:
                continue
            value: object = ctx.site
            for segment in spec.path.split("."):
                value = getattr(value, "from_" if segment == "from" else segment)
            self.assertTrue(value, f"the box fixture must exercise {spec.path}")
            for leaf in value if isinstance(value, list) else [value]:
                with self.subTest(path=spec.path):
                    self.assertIsInstance(leaf, str)
                    self.assertNotIn(str(leaf), rendered)

    def test_preflight_judges_the_directory_row_before_redaction(self) -> None:
        box = yaml.load((ROOT / "tests/fixtures/site/second-office.yaml").read_text(), Loader=host_site.SiteLoader)
        box["auth"]["ldap"]["bind_user"] = LdapCheck.name
        host, ctx, factory = self._prepared(box=yaml.safe_dump(box))
        standin = factory.instances[0]
        sink = cast(FakeSink, ctx.sink)
        row = f"{LdapCheck.name}: {Severity.PASS.value} — groups resolved"
        assert ctx.site is not None
        self.assertNotEqual(vm.redact(row, ctx.site), row)

        def preflight() -> str:
            standin.binds_accepted += 1
            sink.messages.append(FakeMessage(user=services.ACCEPTANCE_SINK_USER, tls=True))
            return f"{row}\n"

        host.preflight = preflight
        stage = next(stage for stage in STAGES if stage.identifier == "preflight")
        result = stage.callable(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertNotIn(row, host.files[str(ctx.transcripts[-1])])

    def test_preflight_needs_a_fresh_bind_and_a_passing_directory_row(self) -> None:
        for rise, severity, problem in (
            (False, Severity.PASS, "bind"),
            (True, Severity.WARN, "ldap"),
            (True, Severity.PASS, ""),
        ):
            with self.subTest(rise=rise, severity=severity):
                self._check_preflight(rise, severity, problem)

    def _check_preflight(self, rise: bool, severity: Severity, problem: str) -> None:
        stage = next(stage for stage in STAGES if stage.identifier == "preflight")
        opening = f"{LdapCheck.name}: {Severity.PASS.value} — "
        host, ctx, factory = self._prepared()
        standin = factory.instances[0]
        standin.binds_accepted = 4
        sink = cast(FakeSink, ctx.sink)
        assert ctx.vm_site is not None and ctx.services is not None
        row = f"{LdapCheck.name}: {severity.value} — group {ctx.vm_site.auth.ldap.users_group_dn}"
        if severity == Severity.PASS:
            masked = vm.redact(row, ctx.vm_site)
            self.assertTrue(masked.startswith(opening), masked)
            self.assertNotIn(ctx.vm_site.auth.ldap.users_group_dn, masked)

        def preflight() -> str:
            if rise:
                standin.binds_accepted += 1
            sink.messages.append(FakeMessage(user=services.ACCEPTANCE_SINK_USER, tls=True))
            return f"{NtpCheck.name}: {Severity.WARN.value} — no reply\n{row}\n"

        host.preflight = preflight
        result = stage.callable(ctx)
        self.assertEqual(result.ok, not problem, result.detail)
        if problem:
            self.assertIn(problem, result.detail)
            self.assertIn(str(ctx.transcripts[-1]), result.detail)
        else:
            self.assertIn(f"{standin.binds_accepted} accepted bind", result.detail)

    def test_both_rules_and_directory_are_cleaned_up_on_every_exit(self) -> None:
        for outcome in ("normal", "failure", "interrupt", "keep"):
            with self.subTest(outcome=outcome):
                responses = phase_b_commands()
                # Let FakeHost return the XML recorded at define for the ownership guard.
                responses.pop(("virsh", "dumpxml", "test-vm"))
                host = FakeHost(commands=responses, files=base_files())
                factory = FakeStandInFactory()
                argv = ["HEAD", "--synthetic-site", "--name", "test-vm", "--until", "boot"]
                if outcome == "keep":
                    argv.append("--keep")
                if outcome == "failure":
                    start = ("virsh", "start", "test-vm")
                    host.commands[start] = completed(start, returncode=1, stderr="boot failed")
                if outcome == "interrupt":
                    with (
                        patch.object(domain, "start", side_effect=KeyboardInterrupt),
                        self.assertRaises(KeyboardInterrupt),
                    ):
                        invoke(host, argv=argv, standin_factory=factory)
                else:
                    code, out, err, _ = invoke(host, argv=argv, standin_factory=factory)
                    self.assertEqual(code, int(outcome == "failure"), out + err)
                    if outcome == "failure":
                        self.assertIn("boot: refuse", out)
                    if outcome == "normal":
                        self.assertIn("LDAP stand-in stopped", out)
                        self.assertIn("binds accepted", out)
                        self.assertIn("binds refused", out)
                        self.assertIn("searches", out)
                (standin,) = factory.instances
                self.assertTrue(standin.started)
                self.assertTrue(standin.stopped)
                if outcome in ("normal", "keep"):
                    self.assertIn(
                        f"LDAP stand-in on {services.ACCEPTANCE_BRIDGE_ADDRESS}:{standin.port}", out
                    )
                commands = [call[0] for call in host.calls]
                rules = [cmd for cmd in commands if cmd[:2] == ("ufw", "allow")]
                self.assertEqual(len(rules), 2)
                self.assertEqual(
                    {int(rule[rule.index("port") + 1]) for rule in rules}, {3000, standin.port}
                )
                for rule in rules:
                    self.assertEqual(rule[-2:], ("comment", services.ufw_comment("test-vm")))
                    self.assertEqual(commands.count(("ufw", "delete", *rule[1:])), 1)

    def test_sweep_removes_both_stale_rules_only_for_this_name(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        ours = [services.ufw_rule(ctx.spec.vm_name, port) for port in (31991, 31992)]
        other = services.ufw_rule("another-vm", 31993)
        listing = "".join(shlex.join(rule) + "\n" for rule in (*ours, other))
        show = ("ufw", "show", "added")
        host.commands[show] = completed(show, stdout=listing)
        self.assertIsNone(services.sweep_ufw(ctx))
        self.assertCountEqual(
            [cmd for cmd, *_ in host.calls if cmd[:2] == ("ufw", "delete")],
            [("ufw", "delete", *rule[1:]) for rule in ours],
        )


class ServicesContracts(unittest.TestCase):
    def _context(self, host: FakeHost) -> HarnessContext:
        ctx = harness_context(host)
        loaded = host_site.load_site(SITE, host=host)
        assert loaded.config is not None
        ctx.site = loaded.config
        ctx.sink_factory = cast(SinkFactory, fake_sink_factory)
        return ctx

    def _prepared(self) -> tuple[FakeHost, HarnessContext]:
        host = FakeHost(files=base_files())
        ctx = self._context(host)
        result = services.prepare(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertIsNotNone(ctx.services)
        return host, ctx

    def test_pair_forms_issue_certificates_past_the_fourteen_day_page(self) -> None:
        for pair_form, days in (("", services.CA_DAYS), ("before", services.PAIR_CA_DAYS)):
            with self.subTest(pair=pair_form):
                host = FakeHost(files=base_files())
                ctx = self._context(host)
                ctx.spec = replace(ctx.spec, pair=pair_form)
                result = services.prepare(ctx)
                self.assertTrue(result.ok, result.detail)
                issued = [
                    call[0][call[0].index("-days") + 1]
                    for call in host.calls
                    if call[0][:1] == ("openssl",) and "-days" in call[0]
                ]
                self.assertEqual(len(issued), 3)
                self.assertEqual(set(issued), {days})
        self.assertGreater(int(services.PAIR_CA_DAYS), 14)

    def test_services_loads_the_rendered_vm_site_and_binds_the_sink_redactor(self) -> None:
        """The harness keeps the VM site and the sink redactor aligned."""

        _host, ctx = self._prepared()
        self.assertIsNotNone(ctx.vm_site)
        assert ctx.vm_site is not None
        assert ctx.sink is not None
        redactor = cast(Callable[[str], str], cast(FakeSink, ctx.sink).kwargs["redact"])
        self.assertEqual(
            redactor(f"https://{ctx.vm_site.hostname}"), "https://<hostname>"
        )
        self.assertEqual(
            redactor(f"base {ctx.vm_site.auth.ldap.search_base}"),
            "base <auth.ldap.search_base>",
        )

    def test_stored_message_sidecar_and_body_use_the_vm_site_redactor(self) -> None:
        """Both stored message records go through the sink callable."""

        _host, ctx = self._prepared()
        assert ctx.vm_site is not None
        assert ctx.sink is not None
        redactor = cast(Callable[[str], str], cast(FakeSink, ctx.sink).kwargs["redact"])
        sidecar = json.dumps({"sender": ctx.vm_site.alerts.smtp.from_})
        body = f"Subject: {ctx.vm_site.hostname}\n\n{ctx.vm_site.hostname}\n"

        self.assertEqual(redactor(sidecar), '{"sender": "<alerts.smtp.from>"}')
        self.assertEqual(redactor(body), "Subject: <hostname>\n\n<hostname>\n")

    def test_services_refuses_when_the_rendered_site_does_not_load(self) -> None:
        """A rendered-site loader refusal is reported as a services row."""

        files = base_files()
        files[str(CHECKOUT / "tools/acceptance/site.yaml.tmpl")] = "not: [valid\n"
        host = FakeHost(files=files)
        ctx = self._context(host)

        result = services.prepare(ctx)

        self.assertFalse(result.ok)
        self.assertEqual(result.name, "services")
        self.assertIn("YAML parse error", result.detail)
        self.assertEqual(result.fix, services.SERVICE_FIX)
        self.assertIsNone(ctx.vm_site)

    def test_ca_commands_have_ordered_subjects_and_sans_and_never_touch_the_pinned_image(self) -> None:
        host, ctx = self._prepared()
        openssl = [call[0] for call in host.calls if call[0][0] == "openssl"]

        self.assertEqual(len(openssl), 5)
        self.assertEqual(openssl[0][0:7], ("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"))
        self.assertEqual(openssl[0][openssl[0].index("-subj") + 1], f"/O=GIDEON acceptance CA/CN={ctx.run_id}")
        self.assertIn("basicConstraints=critical,CA:TRUE", openssl[0])
        # Strict X.509 (Python 3.13+'s default context): the CA carries key usage
        # and a subject key id, each leaf its usages and the server-auth purpose.
        self.assertIn("keyUsage=critical,keyCertSign,cRLSign", openssl[0])
        self.assertIn("subjectKeyIdentifier=hash", openssl[0])
        for leaf in (openssl[1], openssl[3]):
            self.assertIn("basicConstraints=CA:FALSE", leaf)
            self.assertIn("keyUsage=critical,digitalSignature,keyEncipherment", leaf)
            self.assertIn("extendedKeyUsage=serverAuth", leaf)
        self.assertEqual(openssl[1][openssl[1].index("-subj") + 1], "/CN=test-vm.acceptance.invalid")
        self.assertIn("subjectAltName=DNS:test-vm.acceptance.invalid", openssl[1])
        self.assertIn("-CAcreateserial", openssl[2])
        self.assertIn("subjectAltName=IP:192.168.122.1", openssl[3])
        self.assertIn("-CAcreateserial", openssl[4])
        self.assertFalse(any(str(IMAGE) in word for command in openssl for word in command))

    def test_bundle_and_rendered_site_load_with_box_values(self) -> None:
        host, ctx = self._prepared()
        assert ctx.services is not None
        self.assertEqual(ctx.services.ca_bundle_text, "OFFICE ROOT\nCERTIFICATE\n")

        generated = OUT / "site.yaml"
        host.files[str(generated)] = ctx.services.site_text
        loaded = host_site.load_site(generated, host=host)
        self.assertFalse(loaded.errors, loaded.errors)
        assert loaded.config is not None
        box = host_site.load_site(SITE).config
        assert box is not None
        self.assertEqual(loaded.config.hostname, "test-vm.acceptance.invalid")
        self.assertEqual(loaded.config.lan_cidrs, ["192.168.122.0/24"])
        self.assertEqual(loaded.config.registry, "192.168.122.1:5000")
        self.assertEqual(loaded.config.alerts.smtp.host, "192.168.122.1")
        # The named run's site names the port the sink actually bound (the fake allocates 3000).
        self.assertEqual(loaded.config.alerts.smtp.port, 3000)
        self.assertEqual(loaded.config.alerts.smtp.user, "gideon-acceptance")
        self.assertEqual(loaded.config.backup.target.host, "127.0.0.1")
        self.assertEqual(loaded.config.backup.target.path, "/srv/gideon-backup")
        self.assertEqual(loaded.config.auth.ldap.host, box.auth.ldap.host)
        self.assertEqual(loaded.config.auth.ldap.search_base, box.auth.ldap.search_base)
        self.assertEqual(loaded.config.auth.ldap.users_group_dn, box.auth.ldap.users_group_dn)
        self.assertEqual(loaded.config.auth.ldap.admins_group_dn, box.auth.ldap.admins_group_dn)
        self.assertEqual(loaded.config.auth.ldap.mirror_group_dns, box.auth.ldap.mirror_group_dns)

    def test_site_secrets_cross_ssh_on_stdin_and_root_copy_has_owner_script(self) -> None:
        host, ctx = self._prepared()
        result = services.install_site(ctx)
        self.assertTrue(result.ok, result.detail)
        assert ctx.services is not None
        material_values = {
            ctx.services.site_text,
            ctx.services.ca_bundle_text,
            ctx.services.vm_certificate_text,
            ctx.services.ldap_bind_password,
            ctx.services.smtp_password,
            ctx.services.vm_key_text,
        }
        secret_values = {
            ctx.services.ldap_bind_password,
            ctx.services.smtp_password,
            ctx.services.vm_key_text,
        }
        copied_inputs = {call[2] for call in host.calls if call[0][0] == "ssh" and call[2] is not None}
        self.assertTrue(secret_values <= copied_inputs)
        for command, _env, input_text, _cwd in host.calls:
            self.assertFalse(any(value in command for value in material_values))
            if input_text is not None:
                self.assertNotIn(input_text, command)

        root_copy = vm.copy_in(
            ctx,
            "/etc/gideon/secrets/example",
            "private-value",
            0o440,
            as_root=True,
            owner="root:gideon",
        )
        self.assertTrue(root_copy.ok, root_copy.detail)
        script = shlex.split(host.calls[-1][0][-1])[0]
        self.assertIn("sudo sh -c", script)
        self.assertIn('umask 077 && cat > "$1" && chmod 0440 "$1" && chown root:gideon "$1"', script)
        self.assertNotIn("private-value", host.calls[-1][0])
        self.assertEqual(host.calls[-1][2], "private-value")

    def test_ufw_rule_is_removed_and_a_leftover_is_swept(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        sinks: list[FakeSink] = []

        def factory(**kwargs: object) -> FakeSink:
            sink = FakeSink(**kwargs)
            sinks.append(sink)
            return sink

        code, out, _err, _ = invoke(
            host,
            argv=["HEAD", "--name", "test-vm", "--until", "services"],
            sink_factory=cast(SinkFactory, factory),
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(len(sinks), 1)
        self.assertTrue(sinks[0].started)
        self.assertTrue(sinks[0].stopped)
        calls = [call[0] for call in host.calls]
        rules = [call for call in calls if call[:2] == ("ufw", "allow")]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        # A named run (--name test-vm) has its own listener and its own
        # comment, so two harnesses at once never share a rule or a port.
        self.assertEqual(rule[:9], ("ufw", "allow", "proto", "tcp", "from", "192.168.122.0/24", "to", "any", "port"))
        self.assertEqual(rule[9], "3000")
        self.assertEqual(rule[10:], ("comment", "gideon-acceptance-test-vm"))
        self.assertEqual(sinks[0].port, int(rule[9]))
        self.assertEqual(sinks[0].kwargs["port"], 0)
        self.assertIn(("ufw", "delete", *rule[1:]), calls)

        # The sweep deletes only this run's leftover; another run's rule stays.
        leftover = FakeHost(commands=base_commands(), files=base_files())
        listed = (
            f"ufw allow proto tcp from 192.168.122.0/24 to any port {rule[9]} comment 'gideon-acceptance-test-vm'\n"
            "ufw allow proto tcp from 192.168.122.0/24 to any port 2525 comment 'gideon-acceptance'\n"
        )
        leftover.commands[("ufw", "show", "added")] = completed(("ufw", "show", "added"), stdout=listed)
        leftover.commands[("virsh", "dominfo", "test-vm")] = completed(("virsh", "dominfo", "test-vm"), returncode=1)
        code, out, _err, _ = invoke(leftover, argv=["HEAD", "--name", "test-vm", "--until", "preconditions"])
        self.assertEqual(code, 0, out)
        deletes = [call for call in (c[0] for c in leftover.calls) if call[:2] == ("ufw", "delete")]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][-1], "gideon-acceptance-test-vm")

    def test_the_default_run_keeps_the_documented_port_and_a_named_run_binds_a_free_one(self) -> None:
        from tools.acceptance import services

        self.assertEqual(services.sink_port("gideon-acceptance"), 2525)
        self.assertEqual(services.ufw_comment("gideon-acceptance"), "gideon-acceptance")
        # No name-derived number is collision-free: a named run asks for port 0
        # and the site file and rule are written from the port actually bound.
        self.assertEqual(services.sink_port("second"), 0)
        self.assertEqual(services.ufw_comment("second"), "gideon-acceptance-second")

    def test_authorize_reads_and_installs_the_backup_key(self) -> None:
        host, ctx = self._prepared()
        result = services.authorize(ctx)
        self.assertTrue(result.ok, result.detail)
        scripts = [shlex.split(call[0][-1])[0] for call in host.calls if call[0][0] == "ssh"]
        self.assertEqual(scripts[0], "sudo cat /etc/gideon/secrets/backup_ssh_key.pub")
        self.assertIn(
            "sudo install -d -m 0700 -o gideon-backup -g gideon-backup /srv/gideon-backup/.ssh",
            scripts,
        )
        self.assertEqual(host.calls[-1][2], "ssh-ed25519 AAAA backup-key\n")

    def test_preflight_requires_an_authenticated_sink_message(self) -> None:
        _host, ctx = self._prepared()
        assert ctx.sink is not None
        sink = cast(FakeSink, ctx.sink)
        stage = next(stage for stage in STAGES if stage.identifier == "preflight")
        result = stage.callable(ctx)
        self.assertFalse(result.ok)
        # A message already in the sink is the earlier run's: preflight-2 needs its own.
        sink.messages.append(FakeMessage(user="gideon-acceptance", tls=True))
        result = stage.callable(ctx)
        self.assertFalse(result.ok)
        ctx.sleep = lambda _seconds: sink.messages.append(
            FakeMessage(user="gideon-acceptance", tls=True)
        )
        result = stage.callable(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertIn("2 authenticated TLS", result.detail)

    def test_install_captures_the_last_nonempty_url(self) -> None:
        _host, ctx = self._prepared()
        stage = next(stage for stage in STAGES if stage.identifier == "install")
        result = stage.callable(ctx)
        self.assertTrue(result.ok, result.detail)
        # The transcript is redacted against the VM's site before the URL is read.
        self.assertEqual(ctx.install_url, "https://<hostname>")
        self.assertIn(ctx.install_url or "", result.detail)
        self.assertIn("worker-verify ok", result.detail)
        self.assertIn(host_install.ENGINE_VERIFY_SKIPPED_DETAIL, result.detail)

    def test_install_requires_the_exact_engine_verify_skip_row(self) -> None:
        variants = (
            "install: ok\nhttps://test-vm.acceptance.invalid\n",
            "install: ok\nengine-verify: refuse — bad Fix: fix\nhttps://test-vm.acceptance.invalid\n",
            "install: ok\nengine-verify: ok — inert — ships with slice 1 (§6.7)\nhttps://test-vm.acceptance.invalid\n",
            "install: ok\nengine-verify: ok — another detail\nhttps://test-vm.acceptance.invalid\n",
        )
        for transcript in variants:
            with self.subTest(transcript=transcript):
                host, ctx = self._prepared()
                host.install_stdout = f"{WORKER_ROW}\n{transcript}"
                stage = next(stage for stage in STAGES if stage.identifier == "install")
                result = stage.callable(ctx)
                self.assertFalse(result.ok)
                self.assertIn("transcript", result.detail)
                self.assertIn(str(ctx.spec.out), result.detail)
                self.assertEqual(
                    result.fix,
                    f"Inspect {ctx.spec.out / f'{ctx.stage_index:02d}-install.txt'}, then retry acceptance.",
                )

    def test_install_requires_worker_verify_ok(self) -> None:
        for row in ("", "worker-verify: refuse — worker verify refused (exit 1) Fix: retry"):
            with self.subTest(row=row):
                host, ctx = self._prepared()
                host.install_stdout = f"{row}\n{ENGINE_SKIP_ROW}\nhttps://test-vm.acceptance.invalid\n"
                stage = next(stage for stage in STAGES if stage.identifier == "install")
                result = stage.callable(ctx)
                transcript = ctx.spec.out / f"{ctx.stage_index:02d}-install.txt"
                self.assertFalse(result.ok)
                self.assertIn("worker-verify", result.detail)
                self.assertIn(str(transcript), result.detail)
                self.assertEqual(result.fix, f"Inspect {transcript}, then retry acceptance.")

    def test_alerts_waits_for_a_new_authenticated_message(self) -> None:
        host, ctx = self._prepared()
        assert ctx.sink is not None
        sink = cast(FakeSink, ctx.sink)
        sink.messages.append(FakeMessage(user="gideon-acceptance", tls=True))

        class AlertHost(FakeHost):
            def run(self, argv: Command, **kwargs: object) -> subprocess.CompletedProcess[str]:
                result = super().run(argv, **kwargs)  # type: ignore[arg-type]
                if argv and argv[0] == "ssh" and "alerts test" in shlex.split(argv[-1])[0]:
                    sink.messages.append(FakeMessage(user="gideon-acceptance", tls=True))
                return result

        alert_host = AlertHost(commands=host.commands, files=host.files)
        ctx.host = alert_host
        stage = next(stage for stage in STAGES if stage.identifier == "alerts")
        result = stage.callable(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertIn("2 authenticated TLS", result.detail)

    def test_probe_compares_served_and_run_leaf_fingerprints(self) -> None:
        host, ctx = self._prepared()
        ctx.address = "192.168.122.10"
        served_command = (
            "openssl",
            "s_client",
            "-connect",
            "192.168.122.10:443",
            "-servername",
            "test-vm.acceptance.invalid",
            "-verify_hostname",
            "test-vm.acceptance.invalid",
            "-CAfile",
            str(RUN_DIR / "ca/bundle.pem"),
            "-verify_return_error",
        )
        served_x509 = ("openssl", "x509", "-noout", "-fingerprint", "-sha256")
        leaf_x509 = ("openssl", "x509", "-in", str(RUN_DIR / "ca/vm.pem"), "-noout", "-fingerprint", "-sha256")
        host.commands[served_command] = completed(
            served_command,
            stdout="-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----\n",
        )
        host.commands[served_x509] = completed(served_x509, stdout="sha256 Fingerprint=AA:BB\n")
        host.commands[leaf_x509] = completed(leaf_x509, stdout="sha256 Fingerprint=AA:BB\n")
        stage = next(stage for stage in STAGES if stage.identifier == "probe")
        result = stage.callable(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertIn(served_command, [call[0] for call in host.calls])

        host.commands[leaf_x509] = completed(leaf_x509, stdout="sha256 Fingerprint=CC:DD\n")
        result = stage.callable(ctx)
        self.assertFalse(result.ok)
        self.assertIn("aabb", result.detail)
        self.assertIn("ccdd", result.detail)

    def test_stage_table_runs_the_receiving_office_legs_in_order(self) -> None:
        identifiers = [stage.identifier for stage in STAGES]
        self.assertEqual(
            identifiers[8:15],
            [
                "site",
                "provision-2",
                "authorize",
                "preflight",
                "install",
                "alerts",
                "probe",
            ],
        )


class RunDirectory(unittest.TestCase):
    def test_qemu_traverses_through_kvm_and_others_get_nothing(self) -> None:
        self.assertEqual(domain.RUN_DIR_MODE, 0o710)
        self.assertEqual(domain.RUN_DIR_GROUP, "kvm")

    def test_image_closes_new_and_leftover_directories_before_writing_and_boot_keeps_them_closed(self) -> None:
        for leftover in (False, True):
            with self.subTest(leftover=leftover):
                host = FakeHost(commands=phase_b_commands(), files=base_files())
                if leftover:
                    host.mkdir(RUN_DIR, mode=0o755)
                ctx = harness_context(host)
                recorded = Mock(wraps=host)
                ctx.host = recorded

                result = image.build(ctx)

                self.assertTrue(result.ok, result.detail)
                self.assertTrue(ctx.run_dir_created)
                lookup = call.run(["getent", "group", domain.RUN_DIR_GROUP])
                make = call.mkdir(RUN_DIR, mode=0o700, parents=True, exist_ok=False)
                close = call.chmod(RUN_DIR, domain.RUN_DIR_MODE)
                own = call.run(["chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(RUN_DIR)])
                existing = [lookup, make, call.lstat(RUN_DIR), close, own]
                expected = existing if leftover else [lookup, make, close, own]
                self.assertEqual(recorded.method_calls[: len(expected)], expected)
                self.assertEqual(host.chmods, [(str(RUN_DIR), domain.RUN_DIR_MODE)])
                self.assertEqual(host.calls[2][0][:2], ("qemu-img", "create"))

                recorded.reset_mock()
                result = vm.boot(ctx)

                self.assertTrue(result.ok, result.detail)
                self.assertEqual(recorded.method_calls[: len(existing)], existing)
                self.assertEqual(host.chmods, [(str(RUN_DIR), domain.RUN_DIR_MODE)] * 2)
                self.assertIn(str(RUN_DIR / "domain.xml"), host.writes)

    def test_real_directory_mode_is_independent_of_umask(self) -> None:
        host = sysio.RealHost()
        with TemporaryDirectory() as directory, patch.object(host, "run", side_effect=FakeHost().run):
            root = Path(directory)
            for mask in (0o000, 0o077):
                with self.subTest(mask=mask):
                    path = root / f"run-{mask:o}"
                    previous = os.umask(mask)
                    try:
                        result = domain.make_run_dir(host, path, root, "image")
                    finally:
                        os.umask(previous)
                    self.assertIsNone(result.failure)
                    self.assertTrue(result.stands)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), domain.RUN_DIR_MODE)

    def test_image_refuses_a_link_or_file_without_touching_it_or_creating_disks(self) -> None:
        with TemporaryDirectory() as directory, patch.object(image, "HARNESS_ROOT", Path(directory)):
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target)
            regular = root / "file"
            regular.write_text("keep me")
            for path in (link, regular):
                with self.subTest(path=path):
                    host = FakeHost()
                    ctx = harness_context(host)
                    ctx.spec = replace(ctx.spec, run_dir=path)
                    before = path.lstat(), target.stat()
                    with (
                        patch.object(host, "mkdir", side_effect=sysio.RealHost().mkdir),
                        patch.object(host, "lstat", side_effect=os.lstat),
                    ):
                        result = image.build(ctx)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.name, "image")
                    self.assertIn(f"{path} is not a directory", result.detail)
                    self.assertIn(f"Remove the entry at {path}", result.fix)
                    self.assertFalse(ctx.run_dir_created)
                    self.assertEqual(host.chmods, [])
                    self.assertEqual([row[0] for row in host.calls], [("getent", "group", domain.RUN_DIR_GROUP)])
                    self.assertEqual((path.lstat(), target.stat()), before)
                    self.assertEqual(list(target.iterdir()), [])
            self.assertEqual(link.readlink(), target)
            self.assertEqual(regular.read_text(), "keep me")

    def test_group_lookup_fails_before_mkdir_with_the_matching_repair(self) -> None:
        lookup = ("getent", "group", domain.RUN_DIR_GROUP)
        for status in (2, 1, 127, None):
            with self.subTest(status=status):
                host = FakeHost()
                ctx = harness_context(host)
                if status is None:
                    with patch.object(host, "run", side_effect=OSError("lookup unavailable")):
                        result = image.build(ctx)
                else:
                    host.commands[lookup] = completed(lookup, status)
                    result = image.build(ctx)
                    self.assertEqual([row[0] for row in host.calls], [lookup])
                self.assertFalse(result.ok)
                self.assertEqual(result.name, "image")
                self.assertIn(domain.RUN_DIR_GROUP, result.detail)
                self.assertNotIn("provision", result.fix)
                self.assertIn("retry acceptance", result.fix)
                if status == 2:
                    self.assertIn("missing", result.detail)
                    self.assertIn(f"sudo groupadd --system {domain.RUN_DIR_GROUP}", result.fix)
                    self.assertIn(f"sudo usermod -aG {domain.RUN_DIR_GROUP} libvirt-qemu", result.fix)
                else:
                    self.assertIn("could not read", result.detail)
                    self.assertIn("lookup unavailable" if status is None else f"exited {status}", result.detail)
                    self.assertIn("group lookup", result.fix)
                    self.assertNotIn("groupadd", result.fix)
                self.assertEqual(host.mkdirs, [])
                self.assertEqual(host.chmods, [])
                self.assertFalse(ctx.run_dir_created)

    def test_directory_failures_name_the_operation_and_the_path_repair(self) -> None:
        for operation in ("mkdir", "chmod", "chown"):
            with self.subTest(operation=operation):
                host = FakeHost()
                ctx = harness_context(host)
                if operation == "chown":
                    command = ("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(RUN_DIR))
                    host.commands[command] = completed(command, 1, stderr="ownership denied")
                    result = image.build(ctx)
                else:
                    with patch.object(host, operation, side_effect=OSError("disk unavailable")):
                        result = image.build(ctx)
                self.assertFalse(result.ok)
                self.assertEqual(result.name, "image")
                self.assertIn(f"{operation} {RUN_DIR}", result.detail)
                self.assertIn("ownership denied" if operation == "chown" else "disk unavailable", result.detail)
                self.assertIn(str(HARNESS_ROOT), result.fix)
                self.assertIn("mounted, writable", result.fix)
                self.assertIn("space", result.fix)
                self.assertNotIn("group", result.fix)
                self.assertEqual(ctx.run_dir_created, operation != "mkdir")
                self.assertFalse(any(argv[0] == "qemu-img" for argv, *_ in host.calls))

    def test_teardown_removes_the_directory_even_when_ownership_failed(self) -> None:
        path = HARNESS_ROOT / DEFAULT_VM_NAME
        owner = ("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(path))
        remove = ("rm", "-rf", str(path))
        for status in (0, 1):
            with self.subTest(status=status):
                commands = phase_b_commands(DEFAULT_VM_NAME)
                commands[owner] = completed(owner, status, stderr="ownership denied" if status else "")
                host = FakeHost(commands=commands, files=base_files())
                code, out, err, _ = invoke(host, argv=["HEAD", "--until", "image"])
                self.assertEqual(code, status, err or out)
                self.assertIn("image: refuse — chown" if status else "image: ok", out)
                self.assertIn("teardown: ok — removed acceptance run directory", out)
                calls = [row[0] for row in host.calls]
                self.assertLess(calls.index(owner), calls.index(remove))

    def test_runner_leaves_a_regular_file_at_the_run_path_in_place(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "harness"
            root.mkdir()
            path = root / DEFAULT_VM_NAME
            path.write_text("keep me")
            host = FakeHost(commands=base_commands(), files=base_files())
            with (
                patch("tools.acceptance.cli.HARNESS_ROOT", root),
                patch("tools.acceptance.run.HARNESS_ROOT", root),
                patch.object(image, "HARNESS_ROOT", root),
                patch.object(host, "mkdir", side_effect=sysio.RealHost().mkdir),
                patch.object(host, "lstat", side_effect=os.lstat),
            ):
                code, out, err, _ = invoke(host, argv=["HEAD", "--out", str(root.parent / "out")])
            self.assertEqual(code, 1, err or out)
            self.assertIn(f"image: refuse — {path} is not a directory", out)
            self.assertIn("teardown: ok — nothing to tear down", out)
            self.assertFalse(any(argv[0] == "rm" or argv[:2] == ("qemu-img", "create") for argv, *_ in host.calls))
            self.assertEqual(path.read_text(), "keep me")


class PhaseBBuild(unittest.TestCase):
    def test_os_disk_fits_its_volumes_and_the_root_lv_holds_the_loopback_target(self) -> None:
        # The loopback target lives on the root LV; the v0.1.77 run's 36 GB set
        # filled the 24 GiB root LV at the full restore's snapshot stage.
        lvm_start, lvm_end = image._partition_sectors()[-1]
        lvm_mib = (lvm_end - lvm_start + 1) // image.SECTORS_PER_MIB
        volumes_mib = image.ROOT_LV_MIB + image.DOCKER_LV_MIB + image.SWAP_LV_MIB
        self.assertLess(volumes_mib, lvm_mib)
        self.assertEqual(image.OS_DISK_SIZE, f"{image.OS_DISK_GIB}G")
        self.assertGreaterEqual(image.ROOT_LV_MIB, 2 * 36 * 1024)  # the snapshot, twice over
        # v0.4.0's set, 234,334,115,559 bytes, filled the 128 GiB root LV; half again.
        self.assertGreaterEqual(image.ROOT_LV_MIB * 1024 * 1024, 234_334_115_559 * 3 // 2)
        script = image._guestfish_script(RUN_DIR / "os.qcow2", IMAGE)
        self.assertIn(f"lvcreate root ubuntu-vg {image.ROOT_LV_MIB}", script.splitlines())
        self.assertIn(f"part-add /dev/sda p {lvm_start} {lvm_end}", script.splitlines())

    def test_image_conversion_keeps_source_read_only_and_records_the_mirror_tag(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        ctx = harness_context(host)

        result = image.build(ctx)

        self.assertTrue(result.ok, result.detail)
        commands = [call[0] for call in host.calls]
        self.assertEqual(
            commands[:4],
            [
                ("getent", "group", domain.RUN_DIR_GROUP),
                ("chown", "--no-dereference", f"root:{domain.RUN_DIR_GROUP}", str(RUN_DIR)),
                ("qemu-img", "create", "-f", "qcow2", str(RUN_DIR / "os.qcow2"), image.OS_DISK_SIZE),
                ("qemu-img", "create", "-f", "qcow2", str(RUN_DIR / "data.qcow2"), "2T"),
            ],
        )
        guestfish_call = next(call for call in host.calls if call[0] == ("guestfish",))
        script = guestfish_call[2]
        assert script is not None
        lines = script.splitlines()
        self.assertEqual(lines[0], f"add-drive {RUN_DIR / 'os.qcow2'}")
        self.assertEqual(lines[1], f"add-drive-ro {IMAGE}")
        self.assertEqual(lines[2], "run")
        self.assertIn("part-set-gpt-type /dev/sda 1 21686148-6449-6E6F-744E-656564454649", lines)
        self.assertIn("part-set-gpt-type /dev/sda 2 C12A7328-F81F-11D2-BA4B-00A0C93EC93B", lines)
        self.assertIn("part-set-gpt-type /dev/sda 4 E6D6D379-F507-44C2-A23C-238F2A3DF928", lines)
        self.assertIn("copy-device-to-device /dev/sdb15 /dev/sda2", lines)
        self.assertIn("copy-device-to-device /dev/sdb13 /dev/sda3", lines)
        self.assertIn("copy-device-to-device /dev/sdb1 /dev/ubuntu-vg/root", lines)
        self.assertIn("write /etc/fstab", script)
        self.assertIn("umount-all", lines)
        self.assertEqual([line for line in lines if str(IMAGE) in line], [f"add-drive-ro {IMAGE}"])
        self.assertIn(
            (
                "git",
                "-c",
                f"safe.directory={CHECKOUT}",
                "clone",
                "--mirror",
                str(CHECKOUT),
                str(RUN_DIR / "GIDEON.git"),
            ),
            commands,
        )
        self.assertIn(
            ("git", "-C", str(RUN_DIR / "GIDEON.git"), "tag", f"acceptance-{RESOLVED[:12]}", TRUST_COMMIT),
            commands,
        )
        self.assertEqual(ctx.spec.clone_ref, f"acceptance-{RESOLVED[:12]}")
        self.assertIn(f"trust commit {TRUST_COMMIT}", result.detail)
        self.assertIn("SHA256:fictitious-rehearsal", result.detail)
        self.assertIn(
            ("ssh-keygen", "-t", "ed25519", "-N", "", "-C", "gideon-acceptance", "-f", str(RUN_DIR / "signing-key")),
            commands,
        )
        self.assertEqual(
            host.files[str(RUN_DIR / "trust/config/release-signers")],
            host.files[str(CHECKOUT / "config/release-signers")]
            + 'gideon-acceptance namespaces="git" ssh-ed25519 AAAA acceptance-key\n',
        )
        self.assertNotIn(str(RUN_DIR / "signing-key"), host.reads)
        self.assertIn(str(RUN_DIR / "signing-key.pub"), host.reads)
        self.assertIn(
            ("git", "-C", str(RUN_DIR / "trust"), "-c", "user.name=gideon-acceptance", "-c", "user.email=acceptance@gideon.invalid", "commit", "-qam", "acceptance: trust the rehearsal key"),
            commands,
        )
        self.assertIn(
            ("git", "-C", str(RUN_DIR / "GIDEON.git"), "worktree", "remove", "--force", str(RUN_DIR / "trust")),
            commands,
        )
        customize = next(command for command in commands if command[:1] == ("virt-customize",))
        self.assertIn("--no-network", customize)
        self.assertIn("--copy-in", customize)
        self.assertIn("dracut --force --no-hostonly --regenerate-all", customize)

    def test_tag_ref_receives_the_trust_commit_and_mirror_only_tag(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        tag_ref = replace(harness_context(host).spec, ref="v9.8.7")
        ctx = harness_context(host)
        ctx.spec = tag_ref
        result = image.build(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(ctx.spec.clone_ref, f"acceptance-{RESOLVED[:12]}")
        self.assertIn(f"trust commit {TRUST_COMMIT}", result.detail)
        self.assertIn(
            ("git", "-C", str(RUN_DIR / "GIDEON.git"), "tag", ctx.spec.clone_ref, TRUST_COMMIT),
            [call[0] for call in host.calls],
        )

    def test_kept_run_reuses_its_signing_key(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        key = str(RUN_DIR / "signing-key")
        host.files[key] = "FICTITIOUS EXISTING PRIVATE KEY\n"
        host.files[key + ".pub"] = "ssh-ed25519 AAAA existing-run-key\n"
        ctx = harness_context(host)
        ctx.spec = replace(ctx.spec, keep=True)

        result = image.build(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertFalse(any(call[0][:2] == ("ssh-keygen", "-t") for call in host.calls))
        self.assertEqual(host.files[key], "FICTITIOUS EXISTING PRIVATE KEY\n")
        self.assertIn("existing-run-key", host.files[str(RUN_DIR / "trust/config/release-signers")])
        self.assertNotIn(key, host.reads)

    def test_failed_fingerprint_refuses_even_when_it_prints_a_fingerprint(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        command = ("ssh-keygen", "-lf", str(RUN_DIR / "signing-key.pub"))
        host.commands[command] = completed(command, 1, "SHA256:fictitious-rehearsal", "cannot fingerprint")

        result = image.build(harness_context(host))

        self.assertFalse(result.ok)
        self.assertIn("cannot fingerprint", result.detail)
        self.assertTrue(result.fix)
        self.assertEqual(host.writes, [])

    def test_trust_failure_removes_its_worktree_and_refuses(self) -> None:
        for operation in ("commit", "remove"):
            with self.subTest(operation=operation):
                commands = phase_b_commands()
                command = next(command for command in commands if operation in command)
                commands[command] = completed(command, 1, stderr=f"{operation} refused")
                host = FakeHost(commands=commands, files=base_files())

                result = image.build(harness_context(host))

                self.assertFalse(result.ok)
                self.assertIn(f"{operation} refused", result.detail)
                self.assertTrue(result.fix)
                self.assertIn(
                    ("git", "-C", str(RUN_DIR / "GIDEON.git"), "worktree", "remove", "--force", str(RUN_DIR / "trust")),
                    [call[0] for call in host.calls],
                )
                self.assertFalse(any(call[0][0] == "virt-customize" for call in host.calls))

    def test_seed_contains_the_two_csas_and_unprivileged_backup_account(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        ctx = harness_context(host)

        result = seed.build(ctx)

        self.assertTrue(result.ok, result.detail)
        user_data = yaml.safe_load(host.files[str(RUN_DIR / "user-data")].split("\n", 1)[1])
        self.assertEqual(user_data["hostname"], "test-vm")
        self.assertEqual(user_data["fqdn"], "test-vm.acceptance.invalid")
        self.assertTrue(user_data["manage_etc_hosts"])
        self.assertFalse(user_data["ssh_pwauth"])
        users = {user["name"]: user for user in user_data["users"]}
        self.assertEqual(set(users), {"csa1", "csa2", "gideon-backup"})
        for name in ("csa1", "csa2"):
            self.assertEqual(users[name]["groups"], ["sudo"])
            self.assertEqual(users[name]["sudo"], "ALL=(ALL) NOPASSWD:ALL")
            self.assertEqual(users[name]["shell"], "/bin/bash")
            self.assertEqual(users[name]["ssh_authorized_keys"], ["ssh-ed25519 AAAA acceptance-key"])
        self.assertEqual(users["gideon-backup"]["shell"], "/bin/sh")
        self.assertEqual(users["gideon-backup"]["homedir"], "/srv/gideon-backup")
        self.assertNotIn("sudo", users["gideon-backup"])
        self.assertNotIn("ssh_authorized_keys", users["gideon-backup"])
        self.assertEqual(user_data["runcmd"], ["chown -R csa1:csa1 /srv/GIDEON.git"])
        metadata = yaml.safe_load(host.files[str(RUN_DIR / "meta-data")])
        self.assertEqual(metadata, {"instance-id": ctx.run_id, "local-hostname": "test-vm.acceptance.invalid"})
        commands = [call[0] for call in host.calls]
        self.assertIn(("ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(RUN_DIR / "id_ed25519"), "-C", ctx.run_id), commands)
        self.assertIn(("cloud-localds", str(RUN_DIR / "seed.iso"), str(RUN_DIR / "user-data"), str(RUN_DIR / "meta-data")), commands)


@unittest.skipUnless(shutil.which("git") and shutil.which("ssh-keygen"), "git and ssh-keygen are required")
class RealRehearsalSigning(unittest.TestCase):
    def test_trust_commit_and_signed_rc_with_no_global_git_configuration(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        checkout = root / "checkout"
        checkout.mkdir()
        run_dir = root / "run"
        run_dir.mkdir()
        global_config = root / "gitconfig"
        global_config.write_text("", encoding="utf-8")
        environment = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        host = sysio.RealHost()

        def git(repository: Path, *arguments: str) -> str:
            result = host.run(["git", "-C", str(repository), *arguments])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.strip()

        version = checkout / "gideon/__init__.py"
        version.parent.mkdir()
        version.write_text('__version__ = "1.2.3"\n', encoding="utf-8")
        signers = checkout / "config/release-signers"
        signers.parent.mkdir()
        original_signers = "# Fictitious release signers.\n"
        signers.write_text(original_signers, encoding="utf-8")
        git(checkout, "init", "-q")
        git(checkout, "add", ".")
        git(checkout, "-c", "user.name=Fictitious Maintainer", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fictitious release")
        resolved = git(checkout, "rev-parse", "HEAD")
        git(checkout, "tag", "v1.2.3")
        spec = RunSpec("v1.2.3", resolved, "test-vm", run_dir, root / "out", False, None)
        ctx = HarnessContext(host, FakeFetcher(), checkout, SITE, TEMPLATE, spec, address="192.0.2.1")
        mirror = run_dir / "GIDEON.git"

        row = image._mirror(ctx, mirror)

        self.assertTrue(row.ok, row.detail)
        trust_commit = git(mirror, "rev-parse", ctx.spec.clone_ref)
        self.assertEqual(ctx.spec.clone_ref, f"acceptance-{resolved[:12]}")
        self.assertNotEqual(trust_commit, resolved)
        self.assertIn(f"trust commit {trust_commit}", row.detail)
        self.assertIn("SHA256:", row.detail)
        self.assertEqual(git(mirror, "diff", "--name-only", resolved, trust_commit), "config/release-signers")
        trusted = git(mirror, "show", f"{trust_commit}:config/release-signers")
        public_key = (run_dir / "signing-key.pub").read_text(encoding="utf-8").strip()
        self.assertEqual(trusted, original_signers + f'gideon-acceptance namespaces="git" {public_key}')
        self.assertEqual(git(checkout, "status", "--porcelain"), "")
        self.assertFalse((run_dir / "trust").exists())
        destination = root / "vm.git"
        git(root, "clone", "--mirror", str(mirror), str(destination))

        def local_git(
            io: sysio.Host, argv: Sequence[str], *, env: Mapping[str, str] | None = None
        ) -> subprocess.CompletedProcess[str]:
            command = list(argv)
            if "push" in command:
                command[command.index("push") + 1] = str(destination)
            return io.run(command, env=env)

        with patch.object(rehearsal, "_git", side_effect=local_git):
            made = rehearsal.make_tag(ctx, "1.2.3", "v1.2.4-rc.1")

        self.assertIsNone(made, made)
        self.assertEqual(git(destination, "cat-file", "-t", "v1.2.4-rc.1"), "tag")
        self.assertEqual(git(destination, "show", "v1.2.4-rc.1:config/release-signers"), trusted)
        self.assertEqual(git(destination, "rev-parse", "v1.2.4-rc.1^"), trust_commit)
        self.assertEqual(git(destination, "show", "v1.2.4-rc.1:gideon/__init__.py"), '__version__ = "1.2.4-rc.1"')
        trusted_path = root / "release-signers"
        trusted_path.write_text(trusted + "\n", encoding="utf-8")
        git(destination, "-c", f"gpg.ssh.allowedSignersFile={trusted_path}", "verify-tag", "v1.2.4-rc.1")
        self.assertFalse((run_dir / "rehearsal").exists())


class VmContracts(unittest.TestCase):
    def test_redact_masks_print_once_lines_and_age_keys_only(self) -> None:
        complete_key = "AGE-SECRET-KEY-1" + "a" * 58
        short_key = "AGE-SECRET-KEY-1abc"
        transcript = (
            "before\n"
            f"gideon_admin_password (break-glass administrator): secret{PRINT_ONCE_SUFFIX}\n"
            f"age identity (store it in the office password manager now): {complete_key}\n"
            f"short key: {short_key}\n"
            "after\n"
        )

        redacted = vm.redact(transcript)

        self.assertEqual(
            redacted,
            "before\n"
            f"gideon_admin_password (break-glass administrator): <redacted>{PRINT_ONCE_SUFFIX}\n"
            "age identity (store it in the office password manager now): "
            "<redacted>\n"
            "short key: AGE-SECRET-KEY-1<redacted>\n"
            "after\n",
        )

    def test_run_product_writes_a_redacted_print_once_transcript(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        secret_line = f"gideon_admin_password (break-glass administrator): secret{PRINT_ONCE_SUFFIX}\n"
        script = "cd /opt/gideon && sudo print-secrets 2>&1 | tee ~/acceptance/secrets.txt"
        command = tuple(vm.ssh_argv(ctx, script))
        host.commands[command] = completed(command, stdout="before\n" + secret_line + "after\n")

        result, text = vm.run_product(ctx, "provision", "secrets.txt", ["print-secrets"])

        expected = (
            "before\n"
            f"gideon_admin_password (break-glass administrator): <redacted>{PRINT_ONCE_SUFFIX}\n"
            "after\n"
        )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(text, expected)
        self.assertEqual(host.files[str(OUT / "07-secrets.txt")], expected)

    def test_run_product_writes_vm_site_values_as_placeholders(self) -> None:
        """Product transcripts go through the rendered VM site."""

        host = FakeHost()
        ctx = harness_context(host)
        loaded = host_site.load_site(SITE)
        assert loaded.config is not None
        ctx.vm_site = loaded.config
        script = "cd /opt/gideon && sudo print-site 2>&1 | tee ~/acceptance/site.txt"
        command = tuple(vm.ssh_argv(ctx, script))
        host.commands[command] = completed(
            command, stdout=f"https://{ctx.vm_site.hostname}/health\n"
        )

        result, text = vm.run_product(ctx, "provision", "site.txt", ["print-site"])

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(text, "https://<hostname>/health\n")
        self.assertEqual(host.files[str(OUT / "07-site.txt")], text)

    def test_boot_defines_starts_polls_a_lease_and_waits_for_cloud_init(self) -> None:
        host = FakeHost(commands=phase_b_commands(), files=base_files())
        ctx = harness_context(host, address=None)
        ctx.spec = replace(ctx.spec, vcpus=14, memory_mib=20 * 1024)

        result = vm.boot(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(ctx.address, "192.168.122.10")
        commands = [call[0] for call in host.calls]
        self.assertLess(commands.index(("virsh", "define", str(RUN_DIR / "domain.xml"))), commands.index(("virsh", "start", "test-vm")))
        domain_xml = ET.fromstring(host.domain_xml or "")
        self.assertEqual(domain_xml.findtext("./vcpu"), "14")
        self.assertEqual(domain_xml.findtext("./memory"), str(20 * 1024))
        self.assertLess(commands.index(("virsh", "start", "test-vm")), commands.index(("virsh", "domifaddr", "test-vm", "--source", "lease")))
        self.assertTrue(any(command[0] == "ssh" and "cloud-init status --wait" in command[-1] for command in commands))

    def test_lease_timeout_names_the_console_log_and_uses_injected_sleep(self) -> None:
        host = FakeHost()
        sleeps: list[float] = []

        result, address = vm.wait_for_address(
            host,
            "test-vm",
            timeout=2,
            sleep=sleeps.append,
            console_path=OUT / "console.log",
        )

        self.assertFalse(result.ok)
        self.assertIsNone(address)
        self.assertIn(str(OUT / "console.log"), result.detail)
        self.assertEqual(sleeps, [1, 1])

    def test_product_and_copy_in_keep_secret_text_out_of_argv(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        product_script = "cd /opt/gideon && sudo python3 -m gideon host provision --no-gpu 2>&1 | tee ~/acceptance/provision.txt"
        product_command = tuple(vm.ssh_argv(ctx, product_script))
        host.commands[product_command] = completed(product_command, stdout="provision output\n")
        copy_script = "cat > /tmp/secret && chmod 600 /tmp/secret"
        copy_command = tuple(vm.ssh_argv(ctx, copy_script))
        host.commands[copy_command] = completed(copy_command)

        product, text = vm.run_product(
            ctx,
            "provision",
            "provision.txt",
            ["python3", "-m", "gideon", "host", "provision", "--no-gpu"],
        )
        copied = vm.copy_in(ctx, "/tmp/secret", "super-secret", 0o600)
        self.assertEqual(text, "provision output\n")

        self.assertTrue(product.ok, product.detail)
        self.assertTrue(copied.ok, copied.detail)
        self.assertEqual(host.calls[-1][2], "super-secret")
        self.assertNotIn("super-secret", host.calls[-1][0])
        self.assertEqual(host.files[str(OUT / "07-provision.txt")], "provision output\n")

    def test_failed_product_command_names_the_host_transcript(self) -> None:
        host = FakeHost()
        ctx = harness_context(host, stage="alerts")
        script = "cd /opt/gideon && sudo alerts test 2>&1 | tee ~/acceptance/alerts.txt"
        command = tuple(vm.ssh_argv(ctx, script))
        host.commands[command] = completed(command, returncode=1, stdout="alert failed\n")

        result, _ = vm.run_product(ctx, "alerts", "alerts.txt", ["alerts", "test"])

        transcript = OUT / "14-alerts.txt"
        self.assertFalse(result.ok)
        self.assertIn(str(transcript), result.detail)
        self.assertIn(str(transcript), result.fix)
        self.assertEqual(host.files[str(transcript)], "alert failed\n")

    def test_degraded_cloud_init_is_reported_but_not_fatal(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        script = "cloud-init status --wait"
        command = tuple(vm.ssh_argv(ctx, script))
        host.commands[command] = completed(command, returncode=2, stdout="status: degraded\n")

        result = vm.wait_for_cloud_init(ctx)

        self.assertTrue(result.ok)
        self.assertIn("degraded", result.detail)

    def test_clone_creates_owned_checkout_then_uses_the_selected_mirror_tag(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)

        result = vm.clone(ctx)

        self.assertTrue(result.ok, result.detail)
        scripts = [shlex.split(call[0][-1])[0] for call in host.calls if call[0][0] == "ssh"]
        self.assertEqual(scripts[0], "sudo install -d -o csa1 -g csa1 /opt/gideon /home/csa1/acceptance")
        self.assertEqual(scripts[1], "git clone --branch acceptance-aaaaaaaaaaaa /srv/GIDEON.git /opt/gideon")

    def test_reboot_tolerates_disconnect_then_reconnects_and_waits_for_cloud_init(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        reboot_command = tuple(vm.ssh_argv(ctx, vm.REBOOT_SCRIPT))
        true_command = tuple(vm.ssh_argv(ctx, "true"))
        cloud_command = tuple(vm.ssh_argv(ctx, "cloud-init status --wait"))
        host.commands[reboot_command] = completed(reboot_command)
        # Down for two probes, then back.
        host.commands[true_command] = [
            completed(true_command, returncode=255),
            completed(true_command, returncode=255),
            completed(true_command),
        ]
        host.commands[cloud_command] = completed(cloud_command)
        sleeps: list[float] = []
        ctx.sleep = sleeps.append

        result = vm.reboot_and_wait(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(sleeps, [1, 1])
        self.assertEqual(sum(call[0] == true_command for call in host.calls), 3)

    def test_an_ssh_timeout_is_final_and_never_retried_as_a_disconnect(self) -> None:
        """A 900 s wait that times out must not be retried hundreds of times."""

        host = FakeHost()
        ctx = harness_context(host)
        command = tuple(vm.ssh_argv(ctx, "cloud-init status --wait"))

        def timing_out(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(list(command), vm.CLOUD_INIT_TIMEOUT_SECONDS)

        original = host.run

        def run(argv: Command, **kwargs: object) -> subprocess.CompletedProcess[str]:
            if tuple(argv) == command:
                host.calls.append((tuple(argv), None, None, None))
                return timing_out()
            return original(argv, **kwargs)  # type: ignore[arg-type]

        host.run = run  # type: ignore[method-assign]
        ctx.sleep = lambda _seconds: None
        result = vm.wait_for_cloud_init(ctx)
        self.assertFalse(result.ok)
        self.assertIn("did not finish within", result.detail)
        self.assertEqual(sum(call[0] == command for call in host.calls), 1)

    def test_reboot_gives_up_at_its_deadline(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        reboot_command = tuple(vm.ssh_argv(ctx, vm.REBOOT_SCRIPT))
        true_command = tuple(vm.ssh_argv(ctx, "true"))
        host.commands[reboot_command] = completed(reboot_command)
        host.commands[true_command] = completed(true_command, returncode=255)
        ticks = iter(range(0, 10_000, 100))
        ctx.clock = lambda: float(next(ticks))
        ctx.sleep = lambda _seconds: None

        result = vm.reboot_and_wait(ctx)

        self.assertFalse(result.ok)
        self.assertIn("did not come back", result.detail)
        probes = sum(call[0] == true_command for call in host.calls)
        self.assertLessEqual(probes, vm.RECONNECT_TIMEOUT_SECONDS // 100 + 2)

    def test_reboot_waits_for_the_vm_to_go_down_before_trusting_an_answer(self) -> None:
        """A probe answered by the old boot is not the reboot; the VM must drop first."""

        host = FakeHost()
        ctx = harness_context(host)
        reboot_command = tuple(vm.ssh_argv(ctx, vm.REBOOT_SCRIPT))
        true_command = tuple(vm.ssh_argv(ctx, "true"))
        cloud_command = tuple(vm.ssh_argv(ctx, "cloud-init status --wait"))
        host.commands[reboot_command] = completed(reboot_command)
        host.commands[true_command] = [
            completed(true_command),
            completed(true_command, returncode=255),
            completed(true_command),
        ]
        host.commands[cloud_command] = completed(cloud_command)
        ctx.sleep = lambda _seconds: None

        result = vm.reboot_and_wait(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(sum(call[0] == true_command for call in host.calls), 3)

    def test_ssh_script_travels_as_one_quoted_word(self) -> None:
        """ssh joins remote words with spaces; an unquoted -c script would be split."""

        ctx = harness_context(FakeHost())
        argv = vm.ssh_argv(ctx, "cd /opt/gideon && sudo true 2>&1 | tee ~/acceptance/x.txt")
        self.assertEqual(argv[-4:-1], ["-o", "pipefail", "-c"])
        self.assertEqual(shlex.split(argv[-1]), ["cd /opt/gideon && sudo true 2>&1 | tee ~/acceptance/x.txt"])
        self.assertEqual(vm.ssh_argv(ctx, "true")[-1], "true")

    def test_blocked_rows_pass_the_first_provision_and_fail_the_second(self) -> None:
        """Before the site file the site steps are blocked by design; after it none may be."""

        output = "platform: ok — supported platform\nfirewall: blocked — site file is required by this step Fix: write it\n"
        for allow_blocked, expected in ((True, True), (False, False)):
            with self.subTest(allow_blocked=allow_blocked):
                host = FakeHost()
                ctx = harness_context(host)
                script = "cd /opt/gideon && sudo python3 -m gideon host provision --no-gpu 2>&1 | tee ~/acceptance/provision.txt"
                command = tuple(vm.ssh_argv(ctx, script))
                host.commands[command] = completed(command, stdout=output)
                result = vm.provision(ctx, allow_blocked=allow_blocked)
                self.assertEqual(result.ok, expected, result.detail)
                if not expected:
                    self.assertIn("firewall", result.detail)

    def test_provision_retries_reboot_required_at_most_twice(self) -> None:
        host = FakeHost()
        ctx = harness_context(host)
        outputs = (
            "provision: reboot-required — reboot\n",
            "provision: ok — converged\n",
        )
        for suffix, output in (("", outputs[0]), ("-2", outputs[1])):
            script = f"cd /opt/gideon && sudo python3 -m gideon host provision --no-gpu 2>&1 | tee ~/acceptance/provision{suffix}.txt"
            command = tuple(vm.ssh_argv(ctx, script))
            host.commands[command] = completed(command, stdout=output)
        cloud_command = tuple(vm.ssh_argv(ctx, "cloud-init status --wait"))
        host.commands[cloud_command] = completed(cloud_command)
        ctx.sleep = lambda _seconds: None
        reboot_command = tuple(vm.ssh_argv(ctx, vm.REBOOT_SCRIPT))

        result = vm.provision(ctx, allow_blocked=True)

        self.assertTrue(result.ok, result.detail)
        self.assertIn(str(OUT / "07-provision.txt"), host.files)
        self.assertIn(str(OUT / "07-provision-2.txt"), host.files)
        self.assertEqual(sum(call[0] == reboot_command for call in host.calls), 1)


class PhaseFourRehearsal(unittest.TestCase):
    def _tag_context(
        self,
        *,
        leg_outputs: Sequence[str] | None = None,
        push_result: subprocess.CompletedProcess[str] | None = None,
    ) -> tuple[FakeHost, HarnessContext]:
        host = FakeHost(files=base_files())
        ctx = harness_context(host, stage="rehearse")
        mirror = RUN_DIR / "GIDEON.git"
        worktree = RUN_DIR / "rehearsal"
        show = (
            "git",
            "-C",
            str(mirror),
            "show",
            f"{RESOLVED}:gideon/__init__.py",
        )
        host.commands[show] = completed(show, stdout='__version__ = "1.2.3"\n')
        host.files[str(worktree / "gideon/__init__.py")] = '__version__ = "1.2.3"\n'
        add = ("git", "-C", str(mirror), "worktree", "add", "--detach", str(worktree), ctx.spec.clone_ref)
        commit = (
            "git",
            "-C",
            str(worktree),
            "-c",
            "user.name=gideon-acceptance",
            "-c",
            "user.email=acceptance@gideon.invalid",
            "commit",
            "-qam",
            "acceptance: rehearse v1.2.4-rc.1",
        )
        tag = (
            "git", "-C", str(worktree), "-c", "user.name=gideon-acceptance",
            "-c", "user.email=acceptance@gideon.invalid", "-c", "gpg.format=ssh",
            "-c", f"user.signingkey={RUN_DIR / 'signing-key'}", "tag", "-s", "-m", "v1.2.4-rc.1", "v1.2.4-rc.1",
        )
        push = (
            "git",
            "-C",
            str(worktree),
            "push",
            "ssh://csa1@192.168.122.10/srv/GIDEON.git",
            "refs/tags/v1.2.4-rc.1",
        )
        remove = ("git", "-C", str(mirror), "worktree", "remove", "--force", str(worktree))
        for git_command in (add, commit, tag, remove):
            host.commands[git_command] = completed(git_command)
        host.commands[push] = push_result or completed(push)
        outputs = leg_outputs or (REHEARSAL_LEG,) * 4
        for number, output in enumerate(outputs, start=1):
            if number % 2:
                leg_command = ("./upgrade.sh", "v1.2.4-rc.1")
                name = f"rehearse-{number}-upgrade.txt"
            else:
                leg_command = ("./upgrade.sh", "--rollback")
                name = f"rehearse-{number}-rollback.txt"
            script = (
                f"cd /opt/gideon && sudo {shlex.join(leg_command)} 2>&1 | tee ~/acceptance/{name}"
            )
            ssh = tuple(vm.ssh_argv(ctx, script))
            host.commands[ssh] = completed(ssh, stdout=output)
        return host, ctx

    def test_rc_tag_increments_only_the_patch(self) -> None:
        self.assertEqual(rehearsal.rc_tag("0.1.0"), "v0.1.1-rc.1")
        self.assertEqual(rehearsal.rc_tag("1.2.9"), "v1.2.10-rc.1")

    def test_base_version_reads_the_resolved_commit_and_refuses_missing_pin(self) -> None:
        host, ctx = self._tag_context()
        parsed = rehearsal.base_version(ctx)
        self.assertEqual(parsed, "1.2.3")
        show_call = next(call for call in host.calls if call[0][0:3] == ("git", "-C", str(RUN_DIR / "GIDEON.git")))
        self.assertEqual(show_call[0][4], f"{RESOLVED}:gideon/__init__.py")

        absent = FakeHost()
        absent_ctx = harness_context(absent, stage="rehearse")
        absent_show = (
            "git",
            "-C",
            str(RUN_DIR / "GIDEON.git"),
            "show",
            f"{RESOLVED}:gideon/__init__.py",
        )
        absent.commands[absent_show] = completed(absent_show, stdout="no version here\n")
        parsed = rehearsal.base_version(absent_ctx)
        self.assertIsInstance(parsed, Problem)
        assert isinstance(parsed, Problem)
        self.assertIn("__version__", parsed.problem)

    def test_rehearsal_rewrites_the_pin_pushes_the_tag_and_removes_the_worktree(self) -> None:
        host, ctx = self._tag_context()

        result = rehearsal.rehearse(ctx)

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(ctx.rc_tag, "v1.2.4-rc.1")
        self.assertIn("v1.2.4-rc.1", result.detail)
        self.assertEqual(
            host.files[str(RUN_DIR / "rehearsal/gideon/__init__.py")],
            '__version__ = "1.2.4-rc.1"\n',
        )
        self.assertNotIn(str(RUN_DIR / "rehearsal/tests/test_version.py"), host.files)
        git_calls = [call for call in host.calls if call[0][0] == "git"]
        self.assertEqual(
            [call[0] for call in git_calls[1:]],
            [
                ("git", "-C", str(RUN_DIR / "GIDEON.git"), "worktree", "add", "--detach", str(RUN_DIR / "rehearsal"), ctx.spec.clone_ref),
                ("git", "-C", str(RUN_DIR / "rehearsal"), "-c", "user.name=gideon-acceptance", "-c", "user.email=acceptance@gideon.invalid", "commit", "-qam", "acceptance: rehearse v1.2.4-rc.1"),
                ("git", "-C", str(RUN_DIR / "rehearsal"), "-c", "user.name=gideon-acceptance", "-c", "user.email=acceptance@gideon.invalid", "-c", "gpg.format=ssh", "-c", f"user.signingkey={RUN_DIR / 'signing-key'}", "tag", "-s", "-m", "v1.2.4-rc.1", "v1.2.4-rc.1"),
                ("git", "-C", str(RUN_DIR / "rehearsal"), "push", "ssh://csa1@192.168.122.10/srv/GIDEON.git", "refs/tags/v1.2.4-rc.1"),
                ("git", "-C", str(RUN_DIR / "GIDEON.git"), "worktree", "remove", "--force", str(RUN_DIR / "rehearsal")),
            ],
        )
        self.assertTrue(git_calls[4][1] is not None)
        assert git_calls[4][1] is not None
        self.assertIn("GIT_SSH_COMMAND", git_calls[4][1])
        self.assertIn("id_ed25519", git_calls[4][1]["GIT_SSH_COMMAND"])
        self.assertIn("known_hosts", git_calls[4][1]["GIT_SSH_COMMAND"])
        self.assertFalse(any(str(CHECKOUT) in word for call in git_calls for word in call[0]))

    def test_rehearsal_removes_the_worktree_after_a_failed_push(self) -> None:
        push = (
            "git",
            "-C",
            str(RUN_DIR / "rehearsal"),
            "push",
            "ssh://csa1@192.168.122.10/srv/GIDEON.git",
            "refs/tags/v1.2.4-rc.1",
        )
        host, ctx = self._tag_context(push_result=completed(push, returncode=1, stderr="push failed"))

        result = rehearsal.rehearse(ctx)

        self.assertFalse(result.ok)
        self.assertIn("push", result.detail)
        self.assertIn(
            ("git", "-C", str(RUN_DIR / "GIDEON.git"), "worktree", "remove", "--force", str(RUN_DIR / "rehearsal")),
            [call[0] for call in host.calls],
        )

    def test_rehearsal_runs_four_legs_and_rejects_a_refusal_row(self) -> None:
        host, ctx = self._tag_context()
        result = rehearsal.rehearse(ctx)
        self.assertTrue(result.ok, result.detail)
        scripts = [shlex.split(call[0][-1])[0] for call in host.calls if call[0][0] == "ssh"]
        self.assertEqual(
            scripts,
            [
                "cd /opt/gideon && sudo ./upgrade.sh v1.2.4-rc.1 2>&1 | tee ~/acceptance/rehearse-1-upgrade.txt",
                "cd /opt/gideon && sudo ./upgrade.sh --rollback 2>&1 | tee ~/acceptance/rehearse-2-rollback.txt",
                "cd /opt/gideon && sudo ./upgrade.sh v1.2.4-rc.1 2>&1 | tee ~/acceptance/rehearse-3-upgrade.txt",
                "cd /opt/gideon && sudo ./upgrade.sh --rollback 2>&1 | tee ~/acceptance/rehearse-4-rollback.txt",
            ],
        )
        self.assertEqual(len(ctx.transcripts), 4)

        host, ctx = self._tag_context(leg_outputs=("provision: refuse — bad\n",))
        result = rehearsal.rehearse(ctx)
        self.assertFalse(result.ok)
        self.assertIn("rehearse-1-upgrade.txt", result.detail)
        self.assertIn("contains a refusal row", result.detail)

    def test_rehearsal_requires_worker_verify_ok_on_each_leg(self) -> None:
        for number, action in enumerate(("upgrade", "rollback", "upgrade", "rollback"), start=1):
            with self.subTest(leg=number):
                outputs = [REHEARSAL_LEG] * 4
                outputs[number - 1] = "run: ok — fixture job succeeded\nupgrade: ok — complete\n"
                _, ctx = self._tag_context(leg_outputs=outputs)
                result = rehearsal.rehearse(ctx)
                name = f"rehearse-{number}-{action}.txt"
                path = ctx.spec.out / f"{ctx.stage_index:02d}-{name}"
                self.assertFalse(result.ok)
                self.assertIn(name, result.detail)
                self.assertIn("worker-verify", result.detail)
                self.assertIn(str(path), result.detail)
                self.assertEqual(result.fix, f"Inspect {path}, then retry acceptance.")
                self.assertEqual(len(ctx.transcripts), number)

    def _restore_context(
        self,
        *,
        run_text: str | None = None,
        fetched_set: str = "example-nightly-set",
    ) -> tuple[FakeHost, HarnessContext, list[str]]:
        host = FakeHost()
        ctx = harness_context(host, stage="restore")
        if run_text is None:
            run_text = (
                "postgres: ok — pgBackRest incr backup example-pgbackrest-label; "
                "archive through 2026-09-17T02:00:00+00:00\n"
                "manifest: ok — manifest written and set renamed to example-nightly-set\n"
            )
        commands = (
            ("restore-1-run.txt", ("python3", "-m", "gideon", "backup", "run")),
            ("restore-2-push.txt", ("python3", "-m", "gideon", "backup", "push")),
            ("restore-3-restore.txt", ("python3", "-m", "gideon", "restore", "--from", "target")),
            ("restore-4-apply.txt", ("python3", "-m", "gideon", "apply")),
        )
        outputs = (
            run_text,
            "push: ok — copied example-nightly-set\n",
            "select: ok — source=target; snapshot=example-snapshot; set=chosen after fetch\n"
            f"fetch: ok — fetched example-snapshot; selected set {fetched_set}; re-owned paths\n",
            "apply: ok — applied\n",
        )
        expected_scripts: list[str] = []
        for (transcript, command), output in zip(commands, outputs, strict=True):
            script = f"cd /opt/gideon && sudo {shlex.join(command)} 2>&1 | tee ~/acceptance/{transcript}"
            ssh = tuple(vm.ssh_argv(ctx, script))
            host.commands[ssh] = completed(ssh, stdout=output)
            expected_scripts.append(script)
        return host, ctx, expected_scripts

    def test_restore_runs_push_restore_and_apply_in_order(self) -> None:
        host, ctx, expected_scripts = self._restore_context()

        result = rehearsal.restore(ctx)

        self.assertTrue(result.ok, result.detail)
        scripts = [shlex.split(call[0][-1])[0] for call in host.calls]
        self.assertEqual(scripts, expected_scripts)
        self.assertIn("restored set example-nightly-set, pgBackRest incr backup", result.detail)
        self.assertIn("from the newest target snapshot", result.detail)
        for transcript in ("restore-1-run.txt", "restore-2-push.txt", "restore-3-restore.txt", "restore-4-apply.txt"):
            self.assertIn(transcript, result.detail)

    def test_restore_refuses_run_without_manifest_or_postgres_rows(self) -> None:
        host, ctx, expected_scripts = self._restore_context(run_text="backup: ok — done\n")

        result = rehearsal.restore(ctx)

        self.assertFalse(result.ok)
        self.assertEqual(result.name, "restore")
        self.assertEqual(result.fix, rehearsal.RESTORE_FIX)
        self.assertIn("restore-1-run.txt", result.detail)
        self.assertIn("transcript", result.detail)
        self.assertEqual([shlex.split(call[0][-1])[0] for call in host.calls], expected_scripts[:1])

    def test_restore_refuses_fetch_of_another_set(self) -> None:
        host, ctx, expected_scripts = self._restore_context(fetched_set="example-other-set")

        result = rehearsal.restore(ctx)

        self.assertFalse(result.ok)
        self.assertEqual(result.name, "restore")
        self.assertEqual(result.fix, rehearsal.RESTORE_FIX)
        self.assertIn("example-nightly-set", result.detail)
        self.assertIn("example-other-set", result.detail)
        self.assertIn("restore-3-restore.txt", result.detail)
        self.assertEqual([shlex.split(call[0][-1])[0] for call in host.calls], expected_scripts[:3])

    def _verify_context(
        self,
        *,
        release: str = "1.2.3",
        messages: int = 2,
    ) -> tuple[FakeHost, HarnessContext]:
        host = FakeHost()
        ctx = harness_context(host, stage="verify")
        ctx.base_version = "1.2.3"
        ctx.services = ServiceMaterial("", "", "", "", "", "", "run-user")
        sink = FakeSink(port=2525)
        sink.messages.extend(FakeMessage(user="run-user", tls=True) for _ in range(messages))
        ctx.sink = cast(SinkLike, sink)
        host.files["/etc/gideon/rendered/applied.yaml"] = yaml.safe_dump({"release": release})
        read_script = "cat /etc/gideon/rendered/applied.yaml"
        read_command = tuple(vm.ssh_argv(ctx, read_script))
        host.commands[read_command] = completed(
            read_command,
            stdout=host.files["/etc/gideon/rendered/applied.yaml"],
        )
        existing = OUT / "prior-transcript.txt"
        host.files[str(existing)] = "present\n"
        ctx.transcripts.append(existing)
        return host, ctx

    def test_verify_checks_release_sink_and_all_transcripts(self) -> None:
        _host, ctx = self._verify_context()
        result = rehearsal.verify(ctx)
        self.assertTrue(result.ok, result.detail)
        self.assertIn("release 1.2.3", result.detail)
        self.assertIn("2 authenticated TLS", result.detail)

        _host, mismatch = self._verify_context(release="9.9.9")
        result = rehearsal.verify(mismatch)
        self.assertFalse(result.ok)
        self.assertIn("9.9.9", result.detail)
        self.assertIn("1.2.3", result.detail)

        _host, missing = self._verify_context()
        missing.transcripts.append(OUT / "missing.txt")
        result = rehearsal.verify(missing)
        self.assertFalse(result.ok)
        self.assertIn("missing.txt", result.detail)

        _host, too_few = self._verify_context(messages=1)
        result = rehearsal.verify(too_few)
        self.assertFalse(result.ok)
        self.assertIn("at least 2", result.detail)


class DomainContracts(unittest.TestCase):
    def test_domain_xml_has_owned_disks_seed_network_console_and_metadata(self) -> None:
        host = FakeHost(files={str(TEMPLATE): TEMPLATE.read_text()})
        xml = domain.domain_xml(
            host,
            template_path=TEMPLATE,
            name="test-vm",
            os_path=RUN_DIR / "os.qcow2",
            data_path=RUN_DIR / "data.qcow2",
            seed_path=RUN_DIR / "seed.iso",
            console_path=OUT / "console.log",
            run_id="run-123",
        )
        root = ET.fromstring(xml)
        disks = [disk for disk in root.findall("./devices/disk") if disk.get("device") == "disk"]
        self.assertEqual(len(disks), 2)
        targets = [disk.find("target") for disk in disks]
        assert all(target is not None for target in targets)
        self.assertEqual(
            {target.get("bus") for target in targets if target is not None}, {"scsi"}
        )
        self.assertEqual(len({disk.findtext("wwn") for disk in disks}), 2)
        cdrom_source = root.find("./devices/disk[@device='cdrom']/source")
        assert cdrom_source is not None
        self.assertEqual(
            cdrom_source.get("file"),
            str(RUN_DIR / "seed.iso"),
        )
        interface_source = root.find("./devices/interface/source")
        interface_model = root.find("./devices/interface/model")
        serial_source = root.find("./devices/serial/source")
        assert interface_source is not None
        assert interface_model is not None
        assert serial_source is not None
        self.assertEqual(interface_source.get("network"), "default")
        self.assertEqual(interface_model.get("type"), "virtio")
        self.assertEqual(serial_source.get("path"), str(OUT / "console.log"))
        metadata = root.find(f"./metadata/{{{domain.HARNESS_NAMESPACE}}}run")
        self.assertIsNotNone(metadata)
        assert metadata is not None
        self.assertEqual(metadata.get("id"), "run-123")

    def test_owned_leftover_is_destroyed_and_foreign_domain_is_never_destroyed(self) -> None:
        host = FakeHost(commands=base_commands(), files=base_files())
        owned_xml = domain.domain_xml(
            host,
            template_path=CHECKOUT / "tools/acceptance/domain.xml.tmpl",
            name="test-vm",
            os_path=RUN_DIR / "os.qcow2",
            data_path=RUN_DIR / "data.qcow2",
            seed_path=RUN_DIR / "seed.iso",
            console_path=OUT / "console.log",
            run_id="run-123",
        )
        host.commands[("virsh", "dominfo", "test-vm")] = completed(("virsh", "dominfo"))
        host.commands[("virsh", "dumpxml", "test-vm")] = completed(("virsh", "dumpxml"), stdout=owned_xml)
        host.commands[("virsh", "destroy", "test-vm")] = completed(("virsh", "destroy"))
        host.commands[("virsh", "undefine", "test-vm", "--remove-all-storage")] = completed(("virsh", "undefine"))
        host.commands[("rm", "-rf", str(RUN_DIR))] = completed(("rm", "-rf"))
        code, out, _err, _ = invoke(host, argv=["HEAD", "--name", "test-vm"])
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[0], "preconditions: ok — acceptance preconditions passed; removed leftover acceptance VM test-vm")
        self.assertIn(("virsh", "destroy", "test-vm"), [call[0] for call in host.calls])
        self.assertIn(("virsh", "undefine", "test-vm", "--remove-all-storage"), [call[0] for call in host.calls])

        # A shut-off leftover is undefined without a destroy.
        off = FakeHost(commands=dict(host.commands), files=base_files())
        off.commands[("virsh", "domstate", "test-vm")] = completed(("virsh", "domstate"), stdout="shut off\n")
        code, out, _err, _ = invoke(off, argv=["HEAD", "--name", "test-vm"])
        self.assertEqual(code, 1)
        off_calls = [call[0] for call in off.calls]
        self.assertNotIn(("virsh", "destroy", "test-vm"), off_calls)
        self.assertIn(("virsh", "undefine", "test-vm", "--remove-all-storage"), off_calls)

        # No harness metadata, or a disk outside the harness root: refused by
        # name, never destroyed — --name collisions cannot delete someone's VM.
        elsewhere_xml = owned_xml.replace(str(RUN_DIR / "data.qcow2"), "/var/lib/libvirt/images/other.qcow2")
        for label, xml in (
            ("no-metadata", "<domain><name>test-vm</name><devices/></domain>"),
            ("disk-elsewhere", elsewhere_xml),
        ):
            with self.subTest(label=label):
                foreign = FakeHost(commands=base_commands(), files=base_files())
                foreign.commands[("virsh", "dominfo", "test-vm")] = completed(("virsh", "dominfo"))
                foreign.commands[("virsh", "dumpxml", "test-vm")] = completed(("virsh", "dumpxml"), stdout=xml)
                code, out, _err, _ = invoke(foreign, argv=["HEAD", "--name", "test-vm"])
                self.assertEqual(code, 1)
                self.assertIn("not an acceptance VM", out)
                calls = [call[0] for call in foreign.calls]
                self.assertNotIn(("virsh", "destroy", "test-vm"), calls)
                self.assertNotIn(("virsh", "undefine", "test-vm", "--remove-all-storage"), calls)

    def test_a_raising_stage_is_a_failed_row_with_the_stage_fix_and_teardown_runs(self) -> None:
        """The command boundary: a stage's traceback is a bug, never the run's output."""

        from tools.acceptance import run as run_module
        from tools.acceptance.context import Stage

        def explode(_ctx: HarnessContext) -> StageResult:
            raise RuntimeError("boom")

        host = FakeHost(commands=base_commands(), files=base_files())
        stages = (
            Stage("preconditions", run_module.preconditions, "fix-preconditions"),
            Stage("image", explode, "Inspect the image stage."),
            STAGES[-1],
        )
        spec = RunSpec("HEAD", "", "gideon-acceptance", HARNESS_ROOT / "gideon-acceptance", OUT, False, None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.dict(os.environ, {}, clear=True):
            code = run_module.run(
                spec,
                host=host,
                fetcher=FakeFetcher(),
                checkout=CHECKOUT,
                site_path=SITE,
                template_path=CHECKOUT / "tools/acceptance/domain.xml.tmpl",
                sleep=lambda _seconds: None,
                stages=stages,
            )
        self.assertEqual(code, 1)
        self.assertIn("image: refuse — internal error: RuntimeError: boom Fix: Inspect the image stage.", out.getvalue())
        self.assertIn("teardown: ok", out.getvalue())

    def test_internal_error_renders_registered_stage_fix_in_the_current_form(self) -> None:
        from tools.acceptance import run as run_module

        def explode(_ctx: HarnessContext) -> StageResult:
            raise RuntimeError("boom")

        spec = RunSpec("HEAD", "", "gideon-acceptance", HARNESS_ROOT / "gideon-acceptance", OUT, False, None)
        out = io.StringIO()
        with (
            patch.object(report, "_installed_form", False),
            patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stdout(out),
        ):
            stage = replace(STAGES[0], callable=explode)
            report.set_installed_form(True)
            code = run_module.run(
                spec,
                host=FakeHost(commands=base_commands(), files=base_files()),
                fetcher=FakeFetcher(),
                checkout=CHECKOUT,
                site_path=SITE,
                template_path=CHECKOUT / "tools/acceptance/domain.xml.tmpl",
                sleep=lambda _seconds: None,
                stages=(stage,),
            )

        self.assertEqual(code, 1)
        self.assertEqual(
            out.getvalue().splitlines()[0],
            "preconditions: refuse — internal error: RuntimeError: boom "
            "Fix: Run gideon host provision --only kvm, then retry acceptance.",
        )

    def test_stage_identifiers_include_both_provision_entries(self) -> None:
        self.assertEqual(STAGE_IDENTIFIERS.count("provision"), 1)
        self.assertIn("provision-2", STAGE_IDENTIFIERS)
        self.assertEqual([stage.name for stage in STAGES].count("provision"), 2)
