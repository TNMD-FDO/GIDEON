"""LDAP-backed Open WebUI role reconciliation.

The directory is the source of membership, while Open WebUI remains the
source of user and knowledge-base identifiers.  Host commands and audit SQL
use the host seam; no credential is included in a report line.
"""

import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Final

from gideon.host import (
    audit,
    backuplock,
    ldap,
    matterowners,
    owui,
    report,
    secrets,
    site,
    stack,
    tls,
)
from gideon.host.owuifeedbackshapes import ID_SHAPE
from gideon.host.render.owui import BREAK_GLASS, MACHINE_IDENTITIES
from gideon.host.report import refusal
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

SITE_PATH: Final[str] = "/etc/gideon/site.yaml"
RENDERED_DIR: Final[str] = "/etc/gideon/rendered"
_LDAP_FIX: Final[str] = (
    "Fix the LDAP bind account and group distinguished names per "
    "docs/runbooks/office-services-setup.md §1, then retry."
)
# Exempt operational constant: how long a reboot catch-up run waits for the
# frontend (attempts × the readiness wait's 5 s) before refusing.
_READY_ATTEMPTS: Final[int] = 12


def admin_key_fix() -> str:
    """Give the fix for a missing break-glass key."""
    return report.apply_fix()


def audit_fix() -> str:
    """Name the database logs for an audit failure."""
    return stack.logs_fix(RENDERED_DIR, "postgres")


def frontend_fix() -> str:
    """Name the frontend logs for a failed request."""
    return stack.logs_fix(RENDERED_DIR, "open-webui")


@dataclass(frozen=True, slots=True)
class Correction:
    """One frontend role change required by directory membership."""

    user_id: str
    from_role: str
    to_role: str
    reason: str


@dataclass(frozen=True, slots=True)
class Orphan:
    """A knowledge base whose owner is pending or no longer present."""

    kb_id: str
    owner_id: str
    owner_role: str


@dataclass(frozen=True, slots=True)
class SnapshotMember:
    """A directory account, its userPrincipalName, and its Open WebUI user id, if any."""

    account: str
    upn: str | None
    user_id: str | None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """The direct directory membership observed for one configured group."""

    group: str
    members: tuple[SnapshotMember, ...]


@dataclass(frozen=True, slots=True)
class _DirectoryMember:
    account: str
    upn: str | None


@dataclass(frozen=True, slots=True)
class _DirectoryGroup:
    leaf: str
    configured_value: str
    members: tuple[_DirectoryMember, ...]


@dataclass(frozen=True, slots=True)
class _ConfiguredGroup:
    leaf: str
    configured_value: str
    group_dn: str


@dataclass(frozen=True, slots=True, repr=False)
class RoleReading:
    """The frontend accounts, directory memberships and roles after all proposed corrections."""

    frontend_users: tuple[owui.User, ...]
    users_by_upn: Mapping[str, owui.User]
    corrections: tuple[Correction, ...]
    inconsistencies: tuple[str, ...]
    directory_groups: tuple[_DirectoryGroup, ...]
    final_role: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _MatchedMember:
    member: _DirectoryMember
    user_id: str | None


def _refuse(problem: str, fix: str) -> int:
    print(refusal("users reconcile", problem, fix), file=sys.stderr)
    return 1


def frontend_failure(error: Exception) -> tuple[str, str]:
    """Return the frontend's safe refusal or the transport failure and its fix."""
    if isinstance(error, owui.OwuiError):
        return error.problem, error.fix or frontend_fix()
    return "Open WebUI request failed.", frontend_fix()


def _read_directory_group(
    io: Host,
    config: site.Ldap,
    *,
    leaf: str,
    configured_value: str,
    group_dn: str,
) -> _DirectoryGroup | report.Problem:
    filter_expression = f"(&(objectClass=user)(memberOf={ldap.filter_value(group_dn)}))"
    argv = ldap.ldapsearch_argv(
        config.host,
        config.port,
        config.bind_user,
        config.search_base,
        filter_expression,
        ("sAMAccountName", "userPrincipalName"),
    )
    try:
        result = io.run(argv, timeout=ldap.LDAP_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return report.Problem(
            f"LDAP membership search failed or timed out for auth.ldap.{leaf}.", _LDAP_FIX
        )
    if result.returncode != 0:
        return report.Problem(
            (
                f"LDAP membership search failed for auth.ldap.{leaf} "
                f"(exit {result.returncode})."
            ),
            _LDAP_FIX,
        )
    try:
        entries = ldap.read_ldif(result.stdout)
    except (ValueError, UnicodeError):
        return report.Problem(
            f"LDAP membership response for auth.ldap.{leaf} is invalid.", _LDAP_FIX
        )
    members: list[_DirectoryMember] = []
    for entry in entries:
        accounts = entry.attributes.get("samaccountname", ())
        if not accounts or not accounts[0]:
            continue
        upn_values = entry.attributes.get("userprincipalname", ())
        upn = upn_values[0].casefold() if upn_values and upn_values[0] else None
        members.append(_DirectoryMember(accounts[0], upn))
    return _DirectoryGroup(leaf, configured_value, tuple(members))


def _directory_groups(
    io: Host, config: site.Ldap
) -> tuple[_DirectoryGroup, ...] | report.Problem:
    configured: list[_ConfiguredGroup] = [
        _ConfiguredGroup("users_group", config.users_group, config.users_group_dn),
        _ConfiguredGroup("admins_group", config.admins_group, config.admins_group_dn),
    ]
    configured.extend(
        _ConfiguredGroup(f"mirror_groups[{index}]", value, group_dn)
        for index, (value, group_dn) in enumerate(
            zip(config.mirror_groups, config.mirror_group_dns, strict=True)
        )
    )
    groups: list[_DirectoryGroup] = []
    for group in configured:
        result = _read_directory_group(
            io,
            config,
            leaf=group.leaf,
            configured_value=group.configured_value,
            group_dn=group.group_dn,
        )
        if isinstance(result, report.Problem):
            return result
        groups.append(result)
    return tuple(groups)


def _user_match(
    member: _DirectoryMember,
    *,
    users_by_upn: Mapping[str, owui.User],
) -> owui.User | None:
    if member.upn is None:
        return None
    return users_by_upn.get(member.upn)


def _matched_members(
    group: _DirectoryGroup,
    *,
    users_by_upn: Mapping[str, owui.User],
) -> tuple[_MatchedMember, ...]:
    matched: list[_MatchedMember] = []
    for member in group.members:
        user = _user_match(member, users_by_upn=users_by_upn)
        matched.append(_MatchedMember(member, None if user is None else user.id))
    return tuple(matched)


def _snapshot(
    group: _DirectoryGroup,
    *,
    users_by_upn: Mapping[str, owui.User],
) -> Snapshot:
    return Snapshot(
        group=site.group_name(group.configured_value),
        members=tuple(
            SnapshotMember(matched.member.account, matched.member.upn, matched.user_id)
            for matched in _matched_members(
                group,
                users_by_upn=users_by_upn,
            )
        ),
    )


def _audit_row(
    run_id: str,
    kind: str,
    actor_user_id: str,
    *,
    user_id: str | None = None,
    detail: Mapping[str, object] | None = None,
) -> audit.AuditRow:
    return audit.AuditRow(
        run_id=run_id,
        kind=kind,
        actor_user_id=actor_user_id,
        user_id=user_id,
        chat_id=None,
        kb_ids=(),
        detail={} if detail is None else detail,
    )


def _snapshot_rows(
    run_id: str, actor_user_id: str, snapshots: tuple[Snapshot, ...]
) -> tuple[audit.AuditRow, ...]:
    return tuple(
        _audit_row(
            run_id,
            "membership_snapshot",
            actor_user_id,
            detail={
                "group": snapshot.group,
                "members": [
                    {
                        "account": member.account,
                        "upn": member.upn,
                        "user_id": member.user_id,
                    }
                    for member in snapshot.members
                ],
            },
        )
        for snapshot in snapshots
    )


def _correction_line(correction: Correction) -> str:
    return f"{correction.user_id}: {correction.from_role} → {correction.to_role} ({correction.reason})"


def departed(role: str) -> bool:
    """Return whether an account with this reconciled role has left the users group or is missing."""
    return role in ("pending", "missing")


def _orphan(base: owui.Knowledge, final_roles: Mapping[str, str]) -> Orphan | None:
    role = final_roles.get(base.user_id, "missing")
    if departed(role):
        return Orphan(base.id, base.user_id, role)
    return None


def _orphan_line(orphan: Orphan) -> str:
    return f"orphaned knowledge base {orphan.kb_id}: owner {orphan.owner_id} is {orphan.owner_role}"


def _summary(
    corrections: int, orphans: int, snapshots: int, events: tuple[matterowners.Event, ...] | None = None,
) -> str:
    line = (
        f"Summary: {corrections} correction(s), {orphans} orphaned knowledge base(s), "
        f"{snapshots} group(s) snapshotted"
    )
    if events is not None:
        marked = sum(event.event == "matter_unowned" for event in events)
        ended = sum(event.event == "matter_unowned_ended" for event in events)
        line += f", {marked} matter(s) marked unowned, {ended} mark(s) ended"
    return line + "."


def _write_audit_rows(
    io: Host,
    rendered_dir: PathLike,
    rows: tuple[audit.AuditRow, ...],
    *,
    description: str,
) -> tuple[str, str] | None:
    problem = audit.write_rows(io, rendered_dir, rows)
    if problem is None:
        return None
    return (f"{description}: {problem}", audit_fix())


def prepare_reconcile(
    io: Host, command: str, site_path: PathLike, client_factory: Callable[..., owui.Client] | None,
    sleep: Callable[[float], None],
) -> tuple[site.Ldap, Callable[[], owui.Client]] | report.Problem:
    """Check root, site, admin key and readiness before a membership reading."""
    if io.geteuid() != 0:
        return report.Problem("root is required.", report.root_fix(command))

    site_result = site.load_site(Path(site_path), host=io)
    if site_result.errors or site_result.config is None:
        return report.Problem(
            site.render_errors(site_result.errors),
            "Correct the site file, then retry.",
        )
    config = site_result.config
    make_client = client_factory or owui.ingress_client_factory(config.hostname, ca_path=tls.CA_PATH)

    admin_secret = secrets.read_secret(io, "gideon_admin_api_key")
    if not admin_secret.ok or admin_secret.value is None:
        if admin_secret.missing:
            return report.Problem("the break-glass API key is missing.", admin_key_fix())
        return report.Problem(
            admin_secret.problem or "the break-glass API key is unavailable.",
            admin_secret.fix or admin_key_fix(),
        )

    try:
        ready = owui.wait_ready(make_client(), attempts=_READY_ATTEMPTS, sleep=sleep)
    except (owui.OwuiError, OSError) as exc:
        return report.Problem(*frontend_failure(exc))
    if not ready.ok:
        return report.Problem(ready.problem or "Open WebUI is not ready.", frontend_fix())

    admin_key = admin_secret.value
    # Open the authenticated client only after LDAP succeeds and reuse it
    # for the knowledge listing and any corrections in this run.
    @cache
    def admin_client() -> owui.Client:
        return make_client(api_key=admin_key)

    return config.auth.ldap, admin_client


def claim_reconcile(io: LockingHost, command: str) -> backuplock.Claim | report.Problem:
    """Claim the reconcile lock without waiting for another owner reading."""
    claim = backuplock.claim(
        io, command=report.command_name(command), now=datetime.now(UTC),
        lock=backuplock.RECONCILE_LOCK,
    )
    if claim.refusal is not None:
        return report.Problem(claim.refusal.detail, claim.refusal.fix)
    if not claim.taken:
        return report.Problem("a users reconcile is already running in this process.", backuplock.RECONCILE_LOCK.wait_fix)
    return claim


def run_reconcile(
    args: object,
    *,
    host: LockingHost | None = None,
    rendered_dir: PathLike = RENDERED_DIR,
    site_path: PathLike = SITE_PATH,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Report or enforce LDAP membership's role truth for Open WebUI."""

    io: LockingHost = host or RealHost()
    prepared = prepare_reconcile(io, "users reconcile", site_path, client_factory, sleep)
    if isinstance(prepared, report.Problem):
        return _refuse(prepared.problem, prepared.fix)
    config, admin_client = prepared
    enforce = bool(getattr(args, "now", False))
    if not enforce:
        return _reconcile(io, rendered_dir, config, admin_client, enforce=False)
    # One enforcing run at a time, from the directory read to the owners'
    # write: an older reading recorded after a newer one would end a valid mark.
    claim = claim_reconcile(io, "users reconcile")
    if isinstance(claim, report.Problem):
        return _refuse(claim.problem, claim.fix)
    try:
        return _reconcile(io, rendered_dir, config, admin_client, enforce=True)
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.RECONCILE_LOCK)


def read_roles(
    io: Host, config: site.Ldap, admin_client: Callable[[], owui.Client],
) -> RoleReading | report.Problem:
    """Read directory membership and frontend accounts and project the reconciled roles."""
    directory_groups = _directory_groups(io, config)
    if isinstance(directory_groups, report.Problem):
        return directory_groups

    try:
        frontend_users = admin_client().users_all()
    except (owui.OwuiError, OSError) as exc:
        return report.Problem(*frontend_failure(exc))

    machine_emails = frozenset(
        identity.email.casefold() for identity in MACHINE_IDENTITIES
    )
    humans = tuple(user for user in frontend_users if user.email.casefold() not in machine_emails)
    users_by_upn = {
        user.email.casefold(): user for user in humans if user.email
    }

    users_group, admins_group = directory_groups[:2]
    matched_users = _matched_members(
        users_group,
        users_by_upn=users_by_upn,
    )
    matched_admins = _matched_members(
        admins_group,
        users_by_upn=users_by_upn,
    )
    users_ids = frozenset(
        matched.user_id for matched in matched_users if matched.user_id is not None
    )
    admins_ids = frozenset(
        matched.user_id for matched in matched_admins if matched.user_id is not None
    )
    users_group_name = site.group_name(config.users_group)
    admins_group_name = site.group_name(config.admins_group)

    corrections: list[Correction] = []
    for user in humans:
        if user.id in users_ids:
            expected = "admin" if user.id in admins_ids else "user"
            if user.id in admins_ids:
                reason = f"in {admins_group_name}"
            elif user.role == "admin":
                reason = f"not in {admins_group_name}"
            else:
                reason = f"in {users_group_name}"
        else:
            expected = "pending"
            reason = f"not in {users_group_name}"
        if user.role != expected:
            corrections.append(Correction(user.id, user.role, expected, reason))

    users_accounts = {
        matched_member.member.account.casefold() for matched_member in matched_users
    }
    inconsistencies = (
        tuple(
            f"inconsistency: {matched.member.account} is in {admins_group_name} but not "
            f"{users_group_name}"
            for matched in matched_admins
            if matched.member.account.casefold() not in users_accounts
        )
        + tuple(
            f"inconsistency: {member.account} has no userPrincipalName"
            for member in users_group.members
            if member.upn is None
        )
    )

    final_role = {user.id: user.role for user in frontend_users}
    final_role.update((correction.user_id, correction.to_role) for correction in corrections)
    return RoleReading(
        frontend_users=frontend_users,
        users_by_upn=MappingProxyType(users_by_upn),
        corrections=tuple(corrections),
        inconsistencies=inconsistencies,
        directory_groups=directory_groups,
        final_role=MappingProxyType(final_role),
    )


def _reconcile(
    io: Host,
    rendered_dir: PathLike,
    config: site.Ldap,
    admin_client: Callable[[], owui.Client],
    *,
    enforce: bool,
) -> int:
    if enforce:
        audit_problem = audit.probe(io, rendered_dir)
        if audit_problem is not None:
            return _refuse(f"audit writer is unavailable: {audit_problem}", audit_fix())

    reading = read_roles(io, config, admin_client)
    if isinstance(reading, report.Problem):
        return _refuse(reading.problem, reading.fix)

    try:
        knowledge = admin_client().knowledge_all()
    except (owui.OwuiError, OSError) as exc:
        problem, fix = frontend_failure(exc)
        return _refuse(problem, fix)

    # An orphan's owner is gone or pending once this run's corrections land:
    # judged on the post-reconcile role, so a restored owner is not an orphan
    # and one being set pending is reported now.
    orphans = tuple(orphan for base in knowledge if (orphan := _orphan(base, reading.final_role)) is not None)
    recordable = tuple(
        base for base in knowledge
        if ID_SHAPE.fullmatch(base.id) and ID_SHAPE.fullmatch(base.user_id)
    )

    snapshots = tuple(
        _snapshot(
            group,
            users_by_upn=reading.users_by_upn,
        )
        for group in reading.directory_groups
    )
    if not enforce:
        for line in (
            *(_correction_line(correction) for correction in reading.corrections),
            f"record owners for {len(recordable)} knowledge base(s)",
            *reading.inconsistencies,
            *(_orphan_line(orphan) for orphan in orphans),
            f"snapshot: {len(snapshots)} groups recorded",
            _summary(len(reading.corrections), len(orphans), len(snapshots)),
        ):
            print(f"would {line}")
        return 0

    break_glass = next(
        (user for user in reading.frontend_users if user.email.casefold() == BREAK_GLASS.email.casefold()),
        None,
    )
    if break_glass is None:
        return _refuse(
            "the break-glass administrator is missing.",
            admin_key_fix(),
        )
    actor_user_id = break_glass.id
    run_id = str(uuid.uuid4())
    snapshot_problem = _write_audit_rows(
        io,
        rendered_dir,
        _snapshot_rows(run_id, actor_user_id, snapshots),
        description="membership snapshot audit write failed",
    )
    if snapshot_problem is not None:
        problem, fix = snapshot_problem
        return _refuse(problem, fix)
    print(f"snapshot: {len(snapshots)} groups recorded")

    # Each correction is announced only once its applied row exists, so stdout
    # never claims work an interrupted run did not finish.
    applied_count = 0
    for correction in reading.corrections:
        detail = {
            "from": correction.from_role,
            "to": correction.to_role,
            "reason": correction.reason,
        }
        intent_problem = _write_audit_rows(
            io,
            rendered_dir,
            (
                _audit_row(
                    run_id,
                    "reconcile.role.intent",
                    actor_user_id,
                    user_id=correction.user_id,
                    detail=detail,
                ),
            ),
            description=f"role intent audit write failed for {correction.user_id}",
        )
        if intent_problem is not None:
            problem, fix = intent_problem
            return _refuse(problem, fix)
        try:
            admin_client().update_role(correction.user_id, correction.to_role)
        except (owui.OwuiError, OSError) as exc:
            problem, fix = frontend_failure(exc)
            return _refuse(f"role update failed for {correction.user_id}: {problem}", fix)
        applied_problem = _write_audit_rows(
            io,
            rendered_dir,
            (
                _audit_row(
                    run_id,
                    "reconcile.role.applied",
                    actor_user_id,
                    user_id=correction.user_id,
                    detail=detail,
                ),
            ),
            description=f"role applied audit write failed for {correction.user_id}",
        )
        if applied_problem is not None:
            problem, fix = applied_problem
            return _refuse(problem, fix)
        print(_correction_line(correction))
        applied_count += 1

    owners = tuple(
        matterowners.Owner(base.id, base.user_id, _orphan(base, reading.final_role) is not None)
        for base in recordable
    )
    skipped = len(knowledge) - len(owners)
    if skipped:
        print(f"owners: {skipped} knowledge base(s) skipped, an id outside the frontend id shape")
    events = matterowners.record(io, rendered_dir, run_id, owners)
    if isinstance(events, report.Problem):
        return _refuse(events.problem, events.fix)
    for event in events:
        print(matterowners.event_line(event))
    for line in reading.inconsistencies:
        print(line)
    for orphan in orphans:
        print(_orphan_line(orphan))
    print(_summary(applied_count, len(orphans), len(snapshots), events))
    return 0
