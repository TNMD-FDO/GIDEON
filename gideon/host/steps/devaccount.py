"""Provision the build box's development sessions account and its filesystem wall."""

import errno
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from gideon.host import report
from gideon.host.sessionhook import SESSIONS_ACCOUNT
from gideon.host.steps import (
    CheckResult,
    Disposition,
    PasswdEntry,
    ProvisionContext,
    Step,
    StepFailure,
    apt_install,
)
from gideon.host.steps.disk import DATA_MOUNT
from gideon.host.steps.site_dirs import ETC_GIDEON
from gideon.host.sysio import Host, LstatHost

HOME: Final = Path("/home") / SESSIONS_ACCOUNT
SHELL: Final = "/bin/bash"
HOME_MODE: Final = 0o750
WALLED_ROOTS: Final = (DATA_MOUNT, ETC_GIDEON)
_ACL_PERMISSIONS: Final = "---"
_LINGER: Final = Path("/var/lib/systemd/linger") / SESSIONS_ACCOUNT
_ACL_TOOLS: Final = ("getfacl", "setfacl")
# The distribution's own test command judges -x by mode bits and passes a directory an ACL
# refuses, so the probe enters the directory and reports the kernel's answer. Its refusal has
# a status of its own, since the interpreter exits 1 on any failure.
_REFUSED: Final = errno.EACCES
_TRAVERSAL_PROBE: Final = f"""\
import os, sys
try:
    os.stat(os.path.join(sys.argv[1], "."))
except PermissionError:
    sys.exit({_REFUSED})
"""
_MIN_UID: Final = 1000
_MAX_UID: Final = 59999


def _fix(action: str) -> str:
    return f"{action}, then re-run {report.command('host provision --only dev-account')}."


def _drift(detail: str) -> CheckResult:
    return CheckResult(Disposition.DRIFT, detail, f"Run {report.command('host provision --only dev-account')}.")


def _run(host: Host, argv: Sequence[str], *, fix: str, exits: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    try:
        result = host.run(argv)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise StepFailure(f"{' '.join(argv)} could not run: {exc}", fix) from exc
    if result.returncode not in exits:
        raise StepFailure(f"{' '.join(argv)} exited {result.returncode}: {report.command_detail(result)}", fix)
    return result


def _missing_tools(host: Host) -> list[str]:
    fix = _fix("Repair the ACL tools and the command search path")
    return [tool for tool in _ACL_TOOLS if _run(host, ["which", tool], fix=fix, exits=(0, 1)).returncode == 1]


@dataclass(frozen=True, slots=True)
class _Group:
    name: str
    gid: int
    members: tuple[str, ...]


def _accounts(host: Host) -> tuple[list[tuple[str, PasswdEntry]], list[_Group]]:
    fix = _fix("Repair the host's passwd and group databases")
    passwd = _run(host, ["getent", "passwd"], fix=fix).stdout
    group = _run(host, ["getent", "group"], fix=fix).stdout
    users = []
    groups = []
    try:
        for line in passwd.splitlines():
            name, _, uid, gid, _, home, shell = line.split(":")
            users.append((name, PasswdEntry(int(uid), int(gid), home, shell)))
        for line in group.splitlines():
            name, _, gid, members = line.split(":")
            groups.append(_Group(name, int(gid), tuple(members.split(",")) if members else ()))
    except ValueError as exc:
        raise StepFailure("getent returned a malformed passwd or group record", fix) from exc
    return users, groups


def _process_ids(host: Host, account: PasswdEntry | None, groups: set[int]) -> set[int]:
    """Read the kernel's credentials once, refusing unsafe live credentials."""

    used = set()
    stale_groups = set()
    foreign_pid = None
    fix = _fix("Repair root's access to /proc and its process credentials")
    try:
        pids = host.listdir("/proc")
    except OSError as exc:
        raise StepFailure(f"cannot list /proc: {exc}", fix) from exc
    for pid in pids:
        if not pid.isdecimal():
            continue
        path = Path("/proc") / pid
        try:
            status = host.read_text(path / "status")
            cgroup = host.read_text(path / "cgroup")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, UnicodeError) as exc:
            raise StepFailure(f"cannot read process {pid} credentials or cgroup: {exc}", fix) from exc
        try:
            fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
            uids = [int(value) for value in fields["Uid"].split()]
            gids = [int(value) for value in fields["Gid"].split()]
            supplementary = [int(value) for value in fields["Groups"].split()]
            if len(uids) != 4 or len(gids) != 4:
                raise ValueError("incomplete credentials")
        except (KeyError, ValueError) as exc:
            raise StepFailure(f"cannot read complete credentials for process {pid}", fix) from exc
        live_groups = set(gids + supplementary)
        used.update(uids)
        used.update(live_groups)
        if account is None or account.uid not in uids:
            continue
        stale_groups.update(live_groups - groups)
        user_slice = f"/user.slice/user-{account.uid}.slice"
        paths = [
            location
            for hierarchy, controllers, location in (
                line.split(":", 2) for line in cgroup.splitlines() if line.count(":") >= 2
            )
            if (hierarchy == "0" and controllers == "") or "name=systemd" in controllers.split(",")
        ]
        if not any(location == user_slice or location.startswith(user_slice + "/") for location in paths):
            foreign_pid = pid
    if stale_groups:
        raise StepFailure(
            f"live processes under {SESSIONS_ACCOUNT} still hold removed group ids {', '.join(map(str, sorted(stale_groups)))}",
            _fix(f"Terminate the account's sessions and user manager with sudo loginctl terminate-user {SESSIONS_ACCOUNT}"),
        )
    if foreign_pid is not None:
        raise StepFailure(
            f"process {foreign_pid} holds {SESSIONS_ACCOUNT}'s uid outside its user slice",
            _fix(f"Recreate {SESSIONS_ACCOUNT} under another unused uid by hand, preserving its seat"),
        )
    return used


def _traversal_check(host: Host, root: Path, uid: int, gid: int) -> None:
    result = _run(
        host, ["setpriv", "--reuid", str(uid), "--regid", str(gid), "--init-groups",
               "/usr/bin/python3", "-I", "-c", _TRAVERSAL_PROBE, str(root)],
        fix=_fix(f"Repair the traversal probe for {root}"), exits=(0, _REFUSED),
    )
    if result.returncode == 0:
        raise StepFailure(
            f"{SESSIONS_ACCOUNT} can traverse {root} despite its ACL entry",
            _fix(f"Find and correct the access overriding the ACL on {root}"),
        )


def _acl_entry(uid: int) -> str:
    return f"user:{uid}:{_ACL_PERMISSIONS}"


def _acl_repairs(host: Host, uid: int, gid: int) -> list[Path]:
    repairs = []
    for root in WALLED_ROOTS:
        result = _run(
            host, ["getfacl", "--numeric", "--absolute-names", "--omit-header", "--no-effective", str(root)],
            fix=_fix(f"Repair ACL reads on {root}"),
        )
        if _acl_entry(uid) not in result.stdout.splitlines():
            repairs.append(root)
        else:
            _traversal_check(host, root, uid, gid)
    return repairs


@dataclass(slots=True)
class _State:
    uid: int
    gid: int
    create: bool
    missing_tools: list[str]
    lock_password: bool = False
    foreign_groups: list[str] = field(default_factory=list)
    home_drift: bool = False
    linger_drift: bool = False
    acl_repairs: list[Path] | None = None
    findings: list[CheckResult] = field(default_factory=list)


def _findings(context: ProvisionContext) -> _State:
    host = cast(LstatHost, context.host)
    missing_tools = _missing_tools(host)
    users, groups = _accounts(host)
    account = next((user for name, user in users if name == SESSIONS_ACCOUNT), None)
    own_group = next((group for group in groups if group.name == SESSIONS_ACCOUNT), None)
    record_fix = _fix(f"Inspect and correct the {SESSIONS_ACCOUNT} account and group records by hand, preserving its seat")
    if account is not None:
        if account.uid < _MIN_UID:
            raise StepFailure(f"{SESSIONS_ACCOUNT} has system uid {account.uid}", record_fix)
        if any(name != SESSIONS_ACCOUNT and user.uid == account.uid for name, user in users):
            raise StepFailure(f"{SESSIONS_ACCOUNT}'s uid {account.uid} belongs to another account too", record_fix)
        if own_group is None or account.gid != own_group.gid:
            raise StepFailure(f"{SESSIONS_ACCOUNT}'s primary group is not {SESSIONS_ACCOUNT}", record_fix)
        if account.home != str(HOME) or account.shell != SHELL:
            raise StepFailure(f"{SESSIONS_ACCOUNT} must have home {HOME} and shell {SHELL}", record_fix)
    if account is None and own_group is not None:
        raise StepFailure(
            f"group {SESSIONS_ACCOUNT} exists without its account",
            _fix(f"Inspect the group and remove it with sudo groupdel {SESSIONS_ACCOUNT} if unused"),
        )

    memberships = [group for group in groups if SESSIONS_ACCOUNT in group.members and group.name != SESSIONS_ACCOUNT]
    allowed_groups = {group.gid for group in memberships}
    if account is not None:
        allowed_groups.add(account.gid)
    used = _process_ids(host, account, allowed_groups)
    if account is None:
        used.update(user.uid for _, user in users)
        used.update(group.gid for group in groups)
        uid = next((candidate for candidate in range(_MIN_UID, _MAX_UID + 1) if candidate not in used), None)
        if uid is None:
            raise StepFailure("no unused uid and gid for the sessions account", record_fix)
        state = _State(uid, uid, True, missing_tools, lock_password=True)
    else:
        state = _State(account.uid, account.gid, False, missing_tools)

    if missing_tools:
        state.findings.append(_drift(f"ACL tools missing: {', '.join(missing_tools)}"))
    if state.create:
        state.findings.append(_drift(f"{SESSIONS_ACCOUNT} is missing"))
    else:
        result = _run(host, ["passwd", "--status", SESSIONS_ACCOUNT], fix=_fix(f"Repair password status for {SESSIONS_ACCOUNT}"))
        fields = result.stdout.split()
        if len(fields) < 2 or fields[0] != SESSIONS_ACCOUNT:
            raise StepFailure(f"cannot read password status for {SESSIONS_ACCOUNT}", record_fix)
        state.lock_password = fields[1] != "L"
        if state.lock_password:
            state.findings.append(_drift(f"{SESSIONS_ACCOUNT}'s password is not locked"))
    state.foreign_groups = sorted({group.name for group in memberships})
    if state.foreign_groups:
        state.findings.append(_drift(f"{SESSIONS_ACCOUNT} belongs to other groups: {', '.join(state.foreign_groups)}"))

    home_fix = _fix(f"Repair the directory {HOME} by hand")
    try:
        home = host.lstat(HOME)
    except FileNotFoundError:
        state.home_drift = True
    except OSError as exc:
        raise StepFailure(f"cannot stat {HOME}: {exc}", home_fix) from exc
    else:
        if state.create or not stat.S_ISDIR(home.st_mode):
            raise StepFailure(f"{HOME} exists without its account or is not a directory", home_fix)
        mode = stat.S_IMODE(home.st_mode)
        state.home_drift = home.st_uid != state.uid or home.st_gid != state.gid or bool(mode & ~HOME_MODE)
    if state.home_drift:
        state.findings.append(_drift(f"{HOME} is missing or has incorrect ownership or mode"))

    state.linger_drift = state.create or not host.exists(_LINGER)
    if state.linger_drift:
        state.findings.append(_drift(f"lingering is not enabled for {SESSIONS_ACCOUNT}"))
    for root in WALLED_ROOTS:
        fix = _fix(f"Restore {root} as a directory")
        try:
            details = host.stat(root)
        except OSError as exc:
            raise StepFailure(f"cannot stat {root}: {exc}", fix) from exc
        if not stat.S_ISDIR(details.st_mode):
            raise StepFailure(f"{root} is not a directory", fix)
    if not state.create and not missing_tools:
        state.acl_repairs = _acl_repairs(host, state.uid, state.gid)
        for root in state.acl_repairs:
            state.findings.append(_drift(f"{root} lacks the required ACL entry for {SESSIONS_ACCOUNT}"))
    return state


class DevAccountStep(Step):
    """Create the restricted account used for development sessions."""

    name = "dev-account"
    summary = "provision the development sessions account and its filesystem wall"
    build_box_only = True
    requires = ("session-hook", "disk-layout", "secrets-dirs")

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            state = _findings(context)
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot inspect {SESSIONS_ACCOUNT}: {exc}",
                               _fix("Repair the failed account or filesystem read"))
        if state.findings:
            return state.findings[0]
        return CheckResult(Disposition.CONVERGED, f"{SESSIONS_ACCOUNT} is restricted at both walled roots", "")

    def apply(self, context: ProvisionContext) -> str | None:
        host = context.host
        try:
            state = _findings(context)
            if not state.findings:
                return None
            if state.missing_tools:
                apt_install(context, ("acl",))
                if _missing_tools(host):
                    raise StepFailure("ACL tools remain missing", _fix("Repair the distribution's acl package"))
                if not state.create:
                    state.acl_repairs = _acl_repairs(host, state.uid, state.gid)
            if state.create:
                fix = _fix(f"Inspect and repair the {SESSIONS_ACCOUNT} account and group creation failure")
                _run(host, ["groupadd", "--gid", str(state.gid), SESSIONS_ACCOUNT], fix=fix)
                _run(host, ["useradd", "--uid", str(state.uid), "--gid", str(state.gid),
                            "--home-dir", str(HOME), "--create-home", "--key", f"HOME_MODE={HOME_MODE:04o}",
                            "--shell", SHELL, SESSIONS_ACCOUNT], fix=fix)
            if state.lock_password:
                _run(host, ["passwd", "--lock", SESSIONS_ACCOUNT], fix=_fix(f"Lock the password for {SESSIONS_ACCOUNT}"))
            for group in state.foreign_groups:
                _run(host, ["gpasswd", "--delete", SESSIONS_ACCOUNT, group],
                     fix=_fix(f"Remove {SESSIONS_ACCOUNT} from group {group}"))
            if state.home_drift:
                host.mkdir(HOME, mode=HOME_MODE, exist_ok=True)
                host.chown(HOME, state.uid, state.gid)
                host.chmod(HOME, HOME_MODE)
            if state.linger_drift:
                _run(host, ["loginctl", "enable-linger", SESSIONS_ACCOUNT],
                     fix=_fix(f"Enable lingering for {SESSIONS_ACCOUNT}"))
            repairs = state.acl_repairs
            if repairs is None:
                repairs = _acl_repairs(host, state.uid, state.gid)
            for root in repairs:
                _run(host, ["setfacl", "--no-mask", "--modify", _acl_entry(state.uid), str(root)],
                     fix=_fix(f"Ensure {root} supports ACLs and repair its named-user entry"))
            for root in repairs:
                _traversal_check(host, root, state.uid, state.gid)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise StepFailure(f"cannot provision {SESSIONS_ACCOUNT}: {exc}",
                              _fix("Repair the failed account, ACL, or filesystem operation")) from exc
        announcement = (
            f"{SESSIONS_ACCOUNT} exists and is refused traversal at {DATA_MOUNT} and {ETC_GIDEON}. "
            "A person must set up its development seat."
        )
        if state.foreign_groups:
            announcement += f" Removed groups {', '.join(state.foreign_groups)}. Running sessions keep those groups until they end."
        return announcement
