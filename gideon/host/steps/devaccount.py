"""Provision the development sessions account and share the build box account and ACL checks."""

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
from gideon.host.steps.runnerdaemon import (
    SUBID_FILES,
    SubordinateRange,
    read_subordinate_ranges,
)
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


def _step(username: str) -> str:
    return "dev-account" if username == SESSIONS_ACCOUNT else "browser-env"


def _fix(action: str, *, username: str = SESSIONS_ACCOUNT) -> str:
    return f"{action}, then re-run {report.command('host provision --only ' + _step(username))}."


def _drift_for(username: str, detail: str) -> CheckResult:
    return CheckResult(Disposition.DRIFT, detail, f"Run {report.command('host provision --only ' + _step(username))}.")


def _run(host: Host, argv: Sequence[str], *, fix: str, exits: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    try:
        result = host.run(argv)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise StepFailure(f"{' '.join(argv)} could not run: {exc}", fix) from exc
    if result.returncode not in exits:
        raise StepFailure(f"{' '.join(argv)} exited {result.returncode}: {report.command_detail(result)}", fix)
    return result


def _missing_tools(host: Host, username: str) -> list[str]:
    fix = _fix("Repair the ACL tools and the command search path", username=username)
    return [tool for tool in _ACL_TOOLS if _run(host, ["which", tool], fix=fix, exits=(0, 1)).returncode == 1]


@dataclass(frozen=True, slots=True)
class _Group:
    name: str
    gid: int
    members: tuple[str, ...]


def _accounts(host: Host, username: str) -> tuple[list[tuple[str, PasswdEntry]], list[_Group]]:
    fix = _fix("Repair the host's passwd and group databases", username=username)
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


@dataclass(slots=True)
class _ProcessIds:
    used: set[int] = field(default_factory=set)
    account_live: bool = False
    stale_groups: set[int] = field(default_factory=set)
    foreign_pid: str | None = None


def _process_ids(host: Host, account: PasswdEntry | None, groups: set[int], username: str) -> _ProcessIds:
    """Collect every live id and the account's own processes in one pass."""

    live = _ProcessIds()
    fix = _fix("Repair root's access to /proc and its process credentials", username=username)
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
        live.used.update(uids)
        live.used.update(live_groups)
        if account is None or account.uid not in uids:
            continue
        live.account_live = True
        live.stale_groups.update(live_groups - groups)
        user_slice = f"/user.slice/user-{account.uid}.slice"
        paths = [
            location
            for hierarchy, controllers, location in (
                line.split(":", 2) for line in cgroup.splitlines() if line.count(":") >= 2
            )
            if (hierarchy == "0" and controllers == "") or "name=systemd" in controllers.split(",")
        ]
        if not any(location == user_slice or location.startswith(user_slice + "/") for location in paths):
            live.foreign_pid = pid
    return live


def _account_ranges(host: Host, uid: int) -> dict[str, list[SubordinateRange]]:
    owners = {SESSIONS_ACCOUNT, str(uid)}
    ranges = {}
    for path in SUBID_FILES:
        try:
            entries = read_subordinate_ranges(host, path)
        except ValueError as exc:
            raise StepFailure(str(exc), _fix(f"Repair the subordinate ranges in {path}")) from exc
        owned = [entry for entry in entries if entry.owner in owners]
        if owned:
            ranges[path] = owned
    return ranges


def _refuse_uid_keyed(ranges: dict[str, list[SubordinateRange]], uid: int) -> None:
    """Refuse a line keyed by the uid, which usermod's removal by name never matches.

    Called only after the live-id check over every owned range, so a person
    deletes the line only once no process still maps its ids.
    """

    for path, entries in ranges.items():
        if any(entry.owner == str(uid) for entry in entries):
            raise StepFailure(
                f"{SESSIONS_ACCOUNT}'s uid {uid} owns a subordinate range in {path}, "
                "which usermod cannot remove",
                _fix(f"Delete each line beginning {uid}: from {path} by hand"),
            )


def _check_live_ids(live: _ProcessIds, ranges: dict[str, list[SubordinateRange]]) -> None:
    # A lingering user manager alone makes usermod refuse a deletion.
    if ranges and (live.account_live or any(
        entry.start <= identity <= entry.end
        for entries in ranges.values()
        for entry in entries
        for identity in live.used
    )):
        raise StepFailure(
            f"cannot remove {SESSIONS_ACCOUNT}'s subordinate ranges while the account or a subordinate id is in use",
            _fix(f"Run sudo loginctl disable-linger {SESSIONS_ACCOUNT}, "
                 f"then sudo loginctl terminate-user {SESSIONS_ACCOUNT}"),
        )
    if live.stale_groups:
        raise StepFailure(
            f"live processes under {SESSIONS_ACCOUNT} still hold removed group ids "
            f"{', '.join(map(str, sorted(live.stale_groups)))}",
            _fix(f"Terminate the account's sessions and user manager with sudo loginctl terminate-user {SESSIONS_ACCOUNT}"),
        )
    if live.foreign_pid is not None:
        raise StepFailure(
            f"process {live.foreign_pid} holds {SESSIONS_ACCOUNT}'s uid outside its user slice",
            _fix(f"Recreate {SESSIONS_ACCOUNT} under another unused uid by hand, preserving its seat"),
        )


def _traversal_check(host: Host, root: Path, uid: int, gid: int, username: str) -> None:
    result = _run(
        host, ["setpriv", "--reuid", str(uid), "--regid", str(gid), "--init-groups",
               "/usr/bin/python3", "-I", "-c", _TRAVERSAL_PROBE, str(root)],
        fix=_fix(f"Repair the traversal probe for {root}", username=username), exits=(0, _REFUSED),
    )
    if result.returncode == 0:
        raise StepFailure(
            f"{username} can traverse {root} despite its ACL entry",
            _fix(f"Find and correct the access overriding the ACL on {root}", username=username),
        )


def _acl_entry(uid: int) -> str:
    return f"user:{uid}:{_ACL_PERMISSIONS}"


def _acl_repairs(host: Host, uid: int, gid: int, username: str) -> list[Path]:
    repairs = []
    for root in WALLED_ROOTS:
        result = _run(
            host, ["getfacl", "--numeric", "--absolute-names", "--omit-header", "--no-effective", str(root)],
            fix=_fix(f"Repair ACL reads on {root}", username=username),
        )
        if _acl_entry(uid) not in result.stdout.splitlines():
            repairs.append(root)
        else:
            _traversal_check(host, root, uid, gid, username)
    return repairs


@dataclass(slots=True)
class AccountState:
    uid: int
    gid: int
    create: bool
    missing_tools: list[str]
    ranges: dict[str, list[SubordinateRange]] = field(default_factory=dict)
    lock_password: bool = False
    foreign_groups: list[str] = field(default_factory=list)
    home_drift: bool = False
    linger_drift: bool = False
    acl_repairs: list[Path] | None = None
    findings: list[CheckResult] = field(default_factory=list)


def inspect_account(context: ProvisionContext, username: str, directory: Path, shell: str) -> AccountState:
    """Validate the account records before planning any repair."""
    host = cast(LstatHost, context.host)
    missing_tools = _missing_tools(host, username)
    users, groups = _accounts(host, username)
    account = next((user for name, user in users if name == username), None)
    own_group = next((group for group in groups if group.name == username), None)
    record_fix = _fix(f"Inspect and correct the {username} account and group records by hand, preserving its seat", username=username)
    if account is not None:
        if account.uid < _MIN_UID:
            raise StepFailure(f"{username} has system uid {account.uid}", record_fix)
        if any(name != username and user.uid == account.uid for name, user in users):
            raise StepFailure(f"{username}'s uid {account.uid} belongs to another account too", record_fix)
        if own_group is None or account.gid != own_group.gid:
            raise StepFailure(f"{username}'s primary group is not {username}", record_fix)
        if username != SESSIONS_ACCOUNT and (
            account.gid < _MIN_UID
            or any(group.gid == account.gid and group.name != username for group in groups)
            or any(user.gid == account.gid and name != username for name, user in users)
            or set(own_group.members) - {username}
        ):
            raise StepFailure(f"{username} needs its own unshared group", record_fix)
        if account.home != str(directory) or account.shell != shell:
            raise StepFailure(f"{username} must have home {directory} and shell {shell}", record_fix)
    if account is None and own_group is not None:
        raise StepFailure(
            f"group {username} exists without its account",
            _fix(f"Inspect the group and remove it with sudo groupdel {username} if unused", username=username),
        )

    memberships = [group for group in groups if username in group.members and group.name != username]
    allowed_groups = {group.gid for group in memberships}
    if account is not None:
        allowed_groups.add(account.gid)
    live = _process_ids(host, account, allowed_groups, username)
    if account is None:
        used = live.used.copy()
        used.update(user.uid for _, user in users)
        used.update(group.gid for group in groups)
        uid = next((candidate for candidate in range(_MIN_UID, _MAX_UID + 1) if candidate not in used), None)
        if uid is None:
            raise StepFailure(f"no unused uid and gid for {username}", record_fix)
        state = AccountState(uid, uid, True, missing_tools, lock_password=True)
    else:
        state = AccountState(account.uid, account.gid, False, missing_tools)

    if username == SESSIONS_ACCOUNT:
        state.ranges = _account_ranges(host, state.uid)
        _check_live_ids(live, state.ranges)
        _refuse_uid_keyed(state.ranges, state.uid)
        if state.ranges:
            state.findings.append(_drift_for(SESSIONS_ACCOUNT, f"{SESSIONS_ACCOUNT} holds subordinate ranges in {', '.join(state.ranges)}"))
    if missing_tools:
        state.findings.append(_drift_for(username, f"ACL tools missing: {', '.join(missing_tools)}"))
    if state.create:
        state.findings.append(_drift_for(username, f"{username} is missing"))
    else:
        result = _run(host, ["passwd", "--status", username], fix=_fix(f"Repair password status for {username}", username=username))
        fields = result.stdout.split()
        if len(fields) < 2 or fields[0] != username:
            raise StepFailure(f"cannot read password status for {username}", record_fix)
        state.lock_password = fields[1] != "L"
        if state.lock_password:
            state.findings.append(_drift_for(username, f"{username}'s password is not locked"))
    state.foreign_groups = sorted({group.name for group in memberships})
    if state.foreign_groups:
        state.findings.append(_drift_for(username, f"{username} belongs to other groups: {', '.join(state.foreign_groups)}"))

    return state


def inspect_wall(host: Host, username: str, state: AccountState) -> None:
    for root in WALLED_ROOTS:
        fix = _fix(f"Restore {root} as a directory", username=username)
        try:
            details = host.stat(root)
        except OSError as exc:
            raise StepFailure(f"cannot stat {root}: {exc}", fix) from exc
        if not stat.S_ISDIR(details.st_mode):
            raise StepFailure(f"{root} is not a directory", fix)
    if not state.create and not state.missing_tools:
        state.acl_repairs = _acl_repairs(host, state.uid, state.gid, username)
        for root in state.acl_repairs:
            state.findings.append(_drift_for(username, f"{root} lacks the required ACL entry for {username}"))


def _findings(context: ProvisionContext) -> AccountState:
    host = cast(LstatHost, context.host)
    state = inspect_account(context, SESSIONS_ACCOUNT, HOME, SHELL)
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
        state.findings.append(_drift_for(SESSIONS_ACCOUNT, f"{HOME} is missing or has incorrect ownership or mode"))

    state.linger_drift = state.create or not host.exists(_LINGER)
    if state.linger_drift:
        state.findings.append(_drift_for(SESSIONS_ACCOUNT, f"lingering is not enabled for {SESSIONS_ACCOUNT}"))
    inspect_wall(host, SESSIONS_ACCOUNT, state)
    return state


def secure_account(host: Host, username: str, state: AccountState) -> None:
    if state.lock_password:
        _run(host, ["passwd", "--lock", username], fix=_fix(f"Lock the password for {username}", username=username))
    for group in state.foreign_groups:
        _run(host, ["gpasswd", "--delete", username, group],
             fix=_fix(f"Remove {username} from group {group}", username=username))


def repair_wall(host: Host, username: str, state: AccountState) -> None:
    repairs = state.acl_repairs
    if repairs is None:
        repairs = _acl_repairs(host, state.uid, state.gid, username)
    for root in repairs:
        _run(host, ["setfacl", "--no-mask", "--modify", _acl_entry(state.uid), str(root)],
             fix=_fix(f"Ensure {root} supports ACLs and repair its named-user entry", username=username))
    for root in repairs:
        _traversal_check(host, root, state.uid, state.gid, username)


def _remove_ranges(host: Host, state: AccountState) -> None:
    """Delete only the recorded allocations and verify both files before lingering."""

    argv = ["usermod"]
    for path, option in zip(SUBID_FILES, ("--del-subuids", "--del-subgids"), strict=True):
        for entry in state.ranges.get(path, []):
            argv.extend([option, f"{entry.start}-{entry.end}"])
    _run(host, [*argv, SESSIONS_ACCOUNT], fix=_fix(f"Repair subordinate range removal for {SESSIONS_ACCOUNT}"))
    remaining = _account_ranges(host, state.uid)
    if remaining:
        paths = ", ".join(remaining)
        raise StepFailure(
            f"{SESSIONS_ACCOUNT} still holds a subordinate range in {paths}",
            _fix(f"Inspect and correct {SESSIONS_ACCOUNT}'s ranges in {paths}"),
        )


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
        return CheckResult(
            Disposition.CONVERGED,
            f"{SESSIONS_ACCOUNT} is restricted at both walled roots and holds no subordinate range",
            "",
        )

    def apply(self, context: ProvisionContext) -> str | None:
        host = context.host
        try:
            state = _findings(context)
            if not state.findings:
                return None
            if state.missing_tools:
                apt_install(context, ("acl",))
                if _missing_tools(host, SESSIONS_ACCOUNT):
                    raise StepFailure("ACL tools remain missing", _fix("Repair the distribution's acl package"))
                if not state.create:
                    state.acl_repairs = _acl_repairs(host, state.uid, state.gid, SESSIONS_ACCOUNT)
            if state.create:
                fix = _fix(f"Inspect and repair the {SESSIONS_ACCOUNT} account and group creation failure")
                _run(host, ["groupadd", "--gid", str(state.gid), SESSIONS_ACCOUNT], fix=fix)
                _run(host, ["useradd", "--uid", str(state.uid), "--gid", str(state.gid),
                            "--home-dir", str(HOME), "--create-home", "--key", f"HOME_MODE={HOME_MODE:04o}",
                            "--shell", SHELL, SESSIONS_ACCOUNT], fix=fix)
                # useradd can allocate new ranges even when both files were empty.
                state.ranges = _account_ranges(host, state.uid)
                if state.ranges:
                    created = PasswdEntry(state.uid, state.gid, str(HOME), SHELL)
                    _check_live_ids(_process_ids(host, created, {state.gid}, SESSIONS_ACCOUNT), state.ranges)
                    _refuse_uid_keyed(state.ranges, state.uid)
            secure_account(host, SESSIONS_ACCOUNT, state)
            if state.ranges:
                _remove_ranges(host, state)
            if state.home_drift:
                host.mkdir(HOME, mode=HOME_MODE, exist_ok=True)
                host.chown(HOME, state.uid, state.gid)
                host.chmod(HOME, HOME_MODE)
            if state.linger_drift:
                _run(host, ["loginctl", "enable-linger", SESSIONS_ACCOUNT],
                     fix=_fix(f"Enable lingering for {SESSIONS_ACCOUNT}"))
            repair_wall(host, SESSIONS_ACCOUNT, state)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise StepFailure(f"cannot provision {SESSIONS_ACCOUNT}: {exc}",
                              _fix("Repair the failed account, ACL, or filesystem operation")) from exc
        announcement = (
            f"{SESSIONS_ACCOUNT} holds no subordinate range and is refused traversal at {DATA_MOUNT} and {ETC_GIDEON}. "
            "A person must set up its development seat."
        )
        if state.foreign_groups:
            announcement += f" Removed groups {', '.join(state.foreign_groups)}. Running sessions keep those groups until they end."
        if state.ranges:
            announcement += f" Removed subordinate ranges from {', '.join(state.ranges)}."
        return announcement
