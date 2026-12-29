"""Libvirt domain definition and ownership-guarded lifecycle for acceptance VMs."""

import hashlib
import ipaddress
import os
import re
import stat
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Final
from xml.sax.saxutils import escape

from gideon.host.report import StageResult, command_detail
from gideon.host.sysio import Host, LstatHost, PathLike

DOMAIN_TEMPLATE: Final = Path(__file__).with_name("domain.xml.tmpl")
HARNESS_NAMESPACE: Final = "https://gideon.invalid/acceptance"
# QEMU's account traverses the run directory through kvm. Others get nothing.
RUN_DIR_MODE: Final = 0o710
RUN_DIR_GROUP: Final = "kvm"
_GIDEON_RUN = f"{{{HARNESS_NAMESPACE}}}run"
_IPV4 = re.compile(r"(?<![0-9])(?P<address>[0-9]{1,3}(?:\.[0-9]{1,3}){3})/[0-9]{1,2}(?![0-9])")
_DOMAIN_FIX = "Remove the foreign VM or use a different acceptance --name, then retry."
_COMMAND_FIX = "Repair libvirt and retry the acceptance run."


def _under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return path.resolve() != parent.resolve()


def disk_wwns(run_id: str) -> tuple[str, str]:
    """Return two deterministic NAA-64 WWNs derived from *run_id*."""

    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    return f"0x5{digest[:15]}", f"0x5{digest[15:30]}"


def domain_xml(
    io: Host,
    *,
    template_path: PathLike = DOMAIN_TEMPLATE,
    name: str,
    os_path: PathLike,
    data_path: PathLike,
    seed_path: PathLike,
    console_path: PathLike,
    run_id: str,
    network: str = "default",
    vcpus: int = 8,
    memory_mib: int = 16 * 1024,
    machine: str = "pc",
    emulator: str = "/usr/bin/qemu-system-x86_64",
) -> str:
    """Render the checked-in libvirt template using files read through *io*."""

    template = Template(io.read_text(template_path))
    os_wwn, data_wwn = disk_wwns(run_id)
    values = {
        "name": escape(name),
        "memory_mib": str(memory_mib),
        "vcpus": str(vcpus),
        "machine": escape(machine),
        "emulator": escape(emulator),
        "os_path": escape(os.fspath(os_path)),
        "data_path": escape(os.fspath(data_path)),
        "seed_path": escape(os.fspath(seed_path)),
        "console_path": escape(os.fspath(console_path)),
        "network": escape(network),
        "os_wwn": os_wwn,
        "data_wwn": data_wwn,
        "run_id": escape(run_id),
    }
    return template.substitute(values)


def _result(name: str, result: subprocess.CompletedProcess[str], detail: str) -> StageResult:
    if result.returncode == 0:
        return StageResult(name, True, detail, "")
    return StageResult(name, False, f"{detail}: {command_detail(result)}", _COMMAND_FIX)


def _domain_xml(io: Host, name: str) -> tuple[StageResult | None, str | None]:
    result = io.run(["virsh", "dumpxml", name])
    if result.returncode != 0:
        return (
            StageResult(
                "preconditions",
                False,
                f"could not inspect existing VM {name}: {command_detail(result)}",
                _DOMAIN_FIX,
            ),
            None,
        )
    return None, result.stdout


def _owned(xml: str, harness_root: Path) -> bool:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return False
    run = root.find(f".//{_GIDEON_RUN}")
    if run is None or not run.get("id"):
        return False
    for source in root.findall(".//disk/source"):
        file_path = source.get("file")
        if file_path is None or not _under(Path(file_path), harness_root):
            return False
    return True


@dataclass(frozen=True, slots=True)
class RunDirectory:
    """The maker's outcome: its failed row, and whether a real directory stands at the path."""

    failure: StageResult | None
    stands: bool


def make_run_dir(io: LstatHost, run_dir: Path, harness_root: Path, stage: str) -> RunDirectory:
    """Close a new or existing directory and report whether teardown owns it."""
    if not _under(run_dir, harness_root):
        failure = StageResult(stage, False, f"refused unsafe acceptance run directory: {run_dir}", _DOMAIN_FIX)
        return RunDirectory(failure, False)

    lookup_error = ""
    try:
        lookup = io.run(["getent", "group", RUN_DIR_GROUP])
    except OSError as exc:
        lookup_error = f"getent: {exc}"
    else:
        if lookup.returncode == 2:
            return RunDirectory(
                StageResult(
                    stage, False, f"group {RUN_DIR_GROUP} is missing",
                    f"Restore the group with sudo groupadd --system {RUN_DIR_GROUP} then "
                    f"sudo usermod -aG {RUN_DIR_GROUP} libvirt-qemu, then retry acceptance.",
                ),
                False,
            )
        if lookup.returncode:
            lookup_error = f"getent exited {lookup.returncode}"
    if lookup_error:
        return RunDirectory(
            StageResult(
                stage, False, f"could not read group {RUN_DIR_GROUP}: {lookup_error}",
                "Repair the system's group lookup and retry acceptance.",
            ),
            False,
        )

    fix = (
        f"Repair the run directory path. Check that {harness_root} is mounted, writable, "
        "and has space, then retry acceptance."
    )
    try:
        io.mkdir(run_dir, mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        try:
            entry = io.lstat(run_dir)
        except OSError as exc:
            return RunDirectory(StageResult(stage, False, f"lstat {run_dir}: {exc}", fix), False)
        if not stat.S_ISDIR(entry.st_mode):
            return RunDirectory(
                StageResult(
                    stage, False, f"{run_dir} is not a directory",
                    f"Remove the entry at {run_dir} and retry acceptance.",
                ),
                False,
            )
    except OSError as exc:
        return RunDirectory(StageResult(stage, False, f"mkdir {run_dir}: {exc}", fix), False)

    try:
        io.chmod(run_dir, RUN_DIR_MODE)
    except OSError as exc:
        return RunDirectory(StageResult(stage, False, f"chmod {run_dir}: {exc}", fix), True)
    try:
        owner = io.run(["chown", "--no-dereference", f"root:{RUN_DIR_GROUP}", str(run_dir)])
    except OSError as exc:
        return RunDirectory(StageResult(stage, False, f"chown {run_dir}: {exc}", fix), True)
    if owner.returncode:
        return RunDirectory(StageResult(stage, False, f"chown {run_dir}: {command_detail(owner)}", fix), True)
    return RunDirectory(None, True)


def _remove_run_dir(io: Host, run_dir: Path, harness_root: Path) -> StageResult:
    if not _under(run_dir, harness_root):
        return StageResult(
            "teardown",
            False,
            f"refused unsafe acceptance run directory: {run_dir}",
            _DOMAIN_FIX,
        )
    result = io.run(["rm", "-rf", str(run_dir)])
    return _result("teardown", result, f"removed acceptance run directory {run_dir}")


def _existing(io: Host, name: str) -> tuple[StageResult | None, str | None]:
    result = io.run(["virsh", "dominfo", name])
    if result.returncode == 1:
        return None, None
    if result.returncode != 0:
        return (
            StageResult(
                "preconditions",
                False,
                f"could not inspect VM {name}: {command_detail(result)}",
                _DOMAIN_FIX,
            ),
            None,
        )
    return _domain_xml(io, name)


def leftover_removed(name: str) -> str:
    """The words a passing row carries when a sweep removed an earlier run's VM."""

    return f"removed leftover acceptance VM {name}"


def sweep_leftover(
    io: Host,
    *,
    name: str,
    harness_root: PathLike,
    run_dir: PathLike,
) -> StageResult:
    """Destroy only an owned leftover whose disks are inside *harness_root*."""

    root = Path(harness_root)
    current = Path(run_dir)
    failure, xml = _existing(io, name)
    if failure is not None:
        return failure
    if xml is None:
        return StageResult("preconditions", True, f"no existing VM named {name}", "")
    if not _owned(xml, root):
        return StageResult(
            "preconditions",
            False,
            f"existing VM {name} is not an acceptance VM owned by this harness",
            _DOMAIN_FIX,
        )
    destroyed = destroy(io, name)
    if not destroyed.ok:
        return StageResult("preconditions", False, destroyed.detail, destroyed.fix)
    undefined = _result(
        "preconditions",
        io.run(["virsh", "undefine", name, "--remove-all-storage"]),
        f"undefined leftover acceptance VM {name}",
    )
    if not undefined.ok:
        return undefined
    removed = _remove_run_dir(io, current, root)
    if not removed.ok:
        return removed
    return StageResult("preconditions", True, leftover_removed(name), "")


def define(
    io: LstatHost,
    *,
    name: str,
    run_dir: PathLike,
    harness_root: PathLike,
    seed_path: PathLike,
    out: PathLike,
    run_id: str,
    template_path: PathLike = DOMAIN_TEMPLATE,
    vcpus: int = 8,
    memory_mib: int = 16 * 1024,
) -> StageResult:
    """Write and define an owned domain, keeping its XML under the run directory."""

    run_path = Path(run_dir)
    root = Path(harness_root)
    if not _under(run_path, root):
        return StageResult("domain", False, f"refused unsafe acceptance run directory: {run_path}", _DOMAIN_FIX)
    directory = make_run_dir(io, run_path, root, "domain")
    if directory.failure is not None:
        return directory.failure
    xml_path = run_path / "domain.xml"
    xml = domain_xml(
        io,
        template_path=template_path,
        name=name,
        os_path=run_path / "os.qcow2",
        data_path=run_path / "data.qcow2",
        seed_path=seed_path,
        console_path=Path(out) / "console.log",
        run_id=run_id,
        vcpus=vcpus,
        memory_mib=memory_mib,
    )
    io.write_text(xml_path, xml, mode=0o644)
    result = io.run(["virsh", "define", str(xml_path)])
    return _result("domain", result, f"defined acceptance VM {name}")


def start(io: Host, name: str) -> StageResult:
    """Start an acceptance VM by name."""

    return _result("boot", io.run(["virsh", "start", name]), f"started acceptance VM {name}")


def address(io: Host, name: str) -> str | None:
    """Return the first valid IPv4 lease reported for *name*."""

    result = io.run(["virsh", "domifaddr", name, "--source", "lease"])
    if result.returncode != 0:
        return None
    for match in _IPV4.finditer(result.stdout):
        candidate = match.group("address")
        try:
            if isinstance(ipaddress.ip_address(candidate), ipaddress.IPv4Address):
                return candidate
        except ValueError:
            pass
    return None


def running(io: Host, name: str) -> bool:
    """Whether libvirt reports the domain as running or paused."""

    result = io.run(["virsh", "domstate", name])
    return result.returncode == 0 and result.stdout.strip() in {"running", "paused"}


def destroy(io: Host, name: str) -> StageResult:
    """Stop a defined acceptance VM; one already shut off is left as it is."""

    if not running(io, name):
        return StageResult("teardown", True, f"acceptance VM {name} is not running", "")
    return _result("teardown", io.run(["virsh", "destroy", name]), f"destroyed acceptance VM {name}")


def undefine(io: Host, name: str) -> StageResult:
    """Undefine an acceptance VM and remove its storage."""

    return _result(
        "teardown",
        io.run(["virsh", "undefine", name, "--remove-all-storage"]),
        f"undefined acceptance VM {name}",
    )


def teardown(
    io: Host,
    *,
    name: str,
    run_dir: PathLike,
    harness_root: PathLike,
    defined: bool,
) -> StageResult:
    """Guard, destroy, undefine, and remove only this harness's VM and files."""

    root = Path(harness_root)
    run_path = Path(run_dir)
    if not _under(run_path, root):
        return StageResult("teardown", False, f"refused unsafe acceptance run directory: {run_path}", _DOMAIN_FIX)
    if defined:
        failure, xml = _domain_xml(io, name)
        if failure is not None:
            return StageResult("teardown", False, failure.detail, failure.fix)
        if xml is None or not _owned(xml, root):
            return StageResult("teardown", False, f"refused to tear down foreign VM {name}", _DOMAIN_FIX)
        result = destroy(io, name)
        if not result.ok:
            return result
        result = undefine(io, name)
        if not result.ok:
            return result
    return _remove_run_dir(io, run_path, root)
