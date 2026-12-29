"""Forward release upgrades and rollbacks.

Forward upgrades and rollbacks gate on worker verify and then engine verify
after structural verify and before their applied audit row. A refusal at either
gate records the failed phase.
The parent holds the unavailability announcement across the disruptive stages.
"""

import argparse
import contextlib
import json
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import total_ordering
from pathlib import Path
from typing import Any, Final, Protocol, cast
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]

import gideon
from gideon.host import (
    announcesync,
    backup,
    backuplock,
    backupset,
    derivedstores,
    nogpu,
    owui,
    preflight,
    releasetag,
    report,
    site,
    stack,
    style,
)
from gideon.host import audit as audit_module
from gideon.host.apply import applied_units, disable_unit, take_matters_lock
from gideon.host.checks import PreflightCheck, Severity
from gideon.host.cotenants import ACKNOWLEDGE_DISRUPTION_FLAG
from gideon.host.render.command import read_applied_manifest
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.host.report import StageResult, command_detail, print_stage, refusal
from gideon.host.stages import aware_now, site_problem
from gideon.host.steps import Step, devwrappers, session
from gideon.host.steps.site_dirs import AGE_IDENTITY_PATH
from gideon.host.sysio import (
    Host,
    LockingHost,
    LstatHost,
    PathLike,
    RealHost,
    SplitStreamingHost,
    StreamingReadBytesHost,
)


class UpgradeHost(StreamingReadBytesHost, LockingHost, LstatHost, Protocol):
    """The host with byte reads, backup locks and link inspection for rollback."""


UPGRADE_STAGES: Final[tuple[str, ...]] = (
    "preconditions", "fetch", "signature", "version", "preflight", "backup", "audit-intent",
    "announce", "checkout", "provision", "preflight", "apply", "verify",
    "worker-verify", "engine-verify", "audit-applied", "clear",
)
ROLLBACK_STAGES: Final[tuple[str, ...]] = (
    "preconditions", "select", "plan", "safety", "audit-intent", "announce", "stop", "identity",
    "checkout", "wrappers", "render", "restore", "units", "apply", "verify",
    "worker-verify", "engine-verify", "audit-applied", "clear",
)
_SITE_PATH: Final = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_SYSTEMD_DIR: Final = Path("/etc/systemd/system")
_PREFLIGHT_FOLD = style.Fold(preflight.SUMMARY_LABEL, "preflight")


def _upgrade() -> str:
    return report.command("upgrade")


def _rollback() -> str:
    return report.command("upgrade --rollback")


def _tag_fix() -> str:
    return f"Provide a release tag such as v1.2.3, then retry {_upgrade()} <tag>."


_TAG_GRAMMAR_FIX: Final = (
    "Use a tag matching v<major>.<minor>.<patch> with an optional pre-release suffix, "
    "then retry."
)
_VERSION_ASSIGNMENT_RE: Final = re.compile(
    r"^\s*__version__\s*=\s*([\"'])([^\"']+)\1\s*$", re.MULTILINE
)
_HEADING_RE: Final = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_NO_BREAKING: Final = "Breaking: the release notes name none."
_PRE_RELEASE_SET_SUFFIX: Final = re.compile(r"-\d{8}T\d{6}Z$")


# The next step depends on where the run failed: before the checkout
# nothing has moved; at the new tree's provision or preflight the product is still
# the previous release; at or after its apply only a rollback goes back.
def _before_new_tree_fix(tag: str) -> str:
    return f"Correct the refusal, then re-run {_upgrade()} {tag}."


def _signature_fix(tag: str) -> str:
    return (
        "The tag was not installed. Confirm the tag on the project's tags page and "
        f"release note, then re-run {_upgrade()} {tag}. If it was signed by a newer "
        f"key, first run {_upgrade()} <tag> for the release whose {releasetag.RELEASE_SIGNERS} "
        "carries it. See docs/runbooks/install-upgrade.md §2."
    )


_PREFLIGHT_ADVISORY_FIX: Final = (
    "The new release's provision stage converges this step after checkout, and its "
    "preflight judges it. No operator action is needed now."
)


def _after_checkout_fix(tag: str) -> str:
    return (
        f"Reboot if asked or correct the refusal, then re-run {_upgrade()} "
        f"{tag}; to abandon, {_rollback()} moves the checkout back."
    )


def _provision_fix(tag: str) -> str:
    return (
        f"Reboot if asked or correct the refusal, then re-run {_upgrade()} "
        f"{tag}, with {ACKNOWLEDGE_DISRUPTION_FLAG} when the provision row above "
        f"asks for it; to abandon, {_rollback()} moves the checkout back."
    )


def _after_apply_fix() -> str:
    return f"Run {_rollback()}."


def _worker_verify_fix(tag: str, rendered_dir: PathLike) -> str:
    """A busy queue is no broken release, so the rollback waits for a second red hand run."""

    return (
        f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, "
        f"then run {report.command('worker verify')} by hand. "
        f"When it passes, re-run {_upgrade()} {tag}. "
        f"Run {_rollback()} {tag} only if that hand run fails again."
    )


def _rollback_worker_verify_fix(tag: str | None) -> str:
    """The restored tree prints its own logs command on the failed row, so none is named here.

    The re-run carries the run's tag, since a bare re-run selects the newest set and
    the plan stage refuses it against the record of an older one.
    """

    rollback =_rollback() if tag is None else f"{_rollback()} {tag}"
    return (
        "Do not go live. Follow the fix on worker verify's failed row above, "
        f"then run {report.command('worker verify')} by hand. "
        f"When it passes, re-run {rollback}."
    )


# A refused rollback stage normally resumes through the rollback command.
def _rollback_fix() -> str:
    return f"Correct the refusal, then re-run {_rollback()}."


def _rollback_render_fix(checkout: Path, tag: str | None) -> str:
    """The checked-out release may resume directly at restore, so render by hand first."""

    render = shlex.join(["sudo", *_child_argv("python3", ("render",))])
    rollback = _rollback() if tag is None else f"{_rollback()} {tag}"
    return " ".join((
        f"Correct the refusal, then run {render} from the checkout at {shlex.quote(str(checkout))}.",
        f"Then re-run {rollback}.",
    ))


def _leftover_links_listing(unit_dir: Path) -> str:
    """The command listing GIDEON's unit links whose rendered file is gone, and no other application's."""

    target = re.sub(r"([\\*?\[])", r"\\\1", str(unit_dir))
    return shlex.join([
        "sudo", "find", str(_SYSTEMD_DIR), "-xtype", "l",
        "(", "-name", "*.timer", "-o", "-name", "*.service", ")",
        "-lname", f"{target}/*", "!", "-lname", f"{target}/*/*",
        "-printf", r"%p -> %l\n",
    ])


def _rollback_units_fix(
    io: Host, unit_dir: Path, stale_units: tuple[str, ...] | None, failed_unit: str | None
) -> str:
    """The hand route for every stale unit still linked, then the re-run.

    The re-run may be an older tree's that holds no such stage, so the fix
    names the hand commands too; the links are read again so a refusal part
    way through the disables covers each unit still owed, never the failed
    one alone.
    """

    links = _read_unit_links(io, unit_dir) if stale_units is not None else None
    steps: list[str] = []
    if stale_units is None or not isinstance(links, dict):
        steps.append(
            f"List the leftover unit links with {_leftover_links_listing(unit_dir)}, "
            "then run sudo systemctl disable --now <unit> for each unit listed."
        )
    else:
        remaining = [unit for unit in stale_units if unit in links]
        if remaining:
            named = "; ".join(
                f"{unit} ({', '.join(str(path) for path in sorted(links[unit]))})" for unit in remaining
            )
            commands = ", ".join(f"sudo systemctl disable --now {unit}" for unit in remaining)
            steps.append(f"Still linked: {named}. Run {commands}.")
    steps.append(
        "Remove a link that outlives its disable with sudo rm -- <link path>, "
        "then run sudo systemctl daemon-reload."
    )
    if stale_units is None:
        steps.append("Clear each disabled unit that sudo systemctl --failed lists with sudo systemctl reset-failed <unit>.")
    else:
        # An already unlinked unit is in no listing, so the names come from the stale set.
        steps.append(
            f"Clear each of {', '.join(stale_units)} that sudo systemctl --failed lists "
            "with sudo systemctl reset-failed <unit>."
        )
    if failed_unit is not None:
        steps.append(f"Read sudo journalctl -u {failed_unit} for the failed disable.")
    steps.append(f"Then re-run {_rollback()}.")
    return " ".join(steps)


def _rollback_fetch_fix() -> str:
    return f"Run git fetch --tags --force origin in the checkout as its owner, then re-run {_rollback()}."


def _rollback_by_hand_fix() -> str:
    return (
        f"Go back by hand: {report.command('restore --from staging --set <label>')} of an "
        f"earlier set, then {report.command('apply')}."
    )


def _rollback_safety_fix() -> str:
    return (
        "Correct backup run's refusal above, or stop the stack with docker compose -f "
        "/etc/gideon/rendered/compose.yaml down to roll back without a safety set, then "
        f"re-run {_rollback()}."
    )


Runner = Callable[[argparse.Namespace], int]


@total_ordering
@dataclass(frozen=True, slots=True)
class Version:
    """A SemVer 2.0 version without build metadata."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: str) -> "Version":
        """Parse a version string with an optional ``v`` tag prefix."""

        return cls(*releasetag.version_parts(value))

    @classmethod
    def from_tag(cls, value: str) -> "Version":
        """Parse a release tag, which must carry the ``v`` prefix."""

        return cls(*releasetag.version_parts(value, require_tag=True))

    def __str__(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        return core if not self.prerelease else f"{core}-{'.'.join(self.prerelease)}"

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        core = (self.major, self.minor, self.patch)
        other_core = (other.major, other.minor, other.patch)
        if core != other_core:
            return core < other_core
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        for left, right in zip(self.prerelease, other.prerelease, strict=False):
            if left == right:
                continue
            left_numeric = left.isdigit()
            right_numeric = right.isdigit()
            if left_numeric and right_numeric:
                return int(left) < int(right)
            if left_numeric != right_numeric:
                return left_numeric
            return left < right
        return len(self.prerelease) < len(other.prerelease)


@dataclass(frozen=True, slots=True)
class UpgradePlan:
    """Facts judged before checkout and consumed by all later stages."""

    checkout: Path
    owner: str
    owner_uid: int
    current_version: Version
    from_commit: str
    tag: str
    target_version: Version
    target_commit: str
    set_label: str


@dataclass(frozen=True, slots=True)
class _RollbackPlan:
    """Facts selected before rollback mutates the checkout or the stack."""

    checkout: Path
    owner: releasetag.CheckoutOwner
    current_version: Version
    target_version: Version
    target_release: str
    target_commit: str
    set_label: str
    archive_through: datetime
    restore_needed: bool = False


# A rollback in progress, beside push.json in the staging directory: outside every
# restore root and every backup root, so a restore cannot overwrite it.  Written
# before the first irreversible stage, updated when the restore is done, removed
# once verify passes.  A re-run cannot otherwise tell a finished rollback from one
# that stopped after its restore's files stage, which leaves the rendered manifest
# and the applied record both naming the set's release.
_MARKER_PATH: Final = Path(backupset.STAGING) / "rollback.json"


def _marker_fix() -> str:
    return f"Check {_MARKER_PATH}; remove it when the rollback it names is over, then re-run {_rollback()}."


@dataclass(frozen=True, slots=True)
class _Marker:
    set_label: str
    restore_needed: bool
    restored: bool
    started: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True) + "\n"


def _read_marker(io: Host) -> "_Marker | None | str":
    """The rollback in progress, None when there is none, or the problem with the file."""

    try:
        text = io.read_text(_MARKER_PATH)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        return f"cannot read {_MARKER_PATH}: {exc}"
    try:
        document = json.loads(text)
    except ValueError as exc:
        return f"{_MARKER_PATH} is malformed: {exc}"
    if not isinstance(document, Mapping) or set(document) != {
        "set_label", "restore_needed", "restored", "started"
    }:
        return f"{_MARKER_PATH} is malformed: it must carry exactly the four rollback fields"
    set_label, restore_needed, restored, started = (
        document["set_label"], document["restore_needed"], document["restored"], document["started"]
    )
    if not isinstance(restore_needed, bool) or not isinstance(restored, bool):
        return f"{_MARKER_PATH} is malformed: restore_needed and restored must be true or false"
    if restored and not restore_needed:
        return f"{_MARKER_PATH} is malformed: restored without a restore needed"
    if not isinstance(set_label, str) or _release_tag_for_set(set_label) is None:
        return f"{_MARKER_PATH} is malformed: set_label is not a pre-upgrade set label"
    if not isinstance(started, str):
        return f"{_MARKER_PATH} is malformed: started must be a string"
    try:
        datetime.fromisoformat(started)
    except ValueError:
        return f"{_MARKER_PATH} is malformed: started is not an ISO 8601 instant"
    return _Marker(set_label, restore_needed, restored, started)


def _write_marker(io: Host, marker: _Marker) -> str | None:
    try:
        io.write_text(_MARKER_PATH, marker.to_json())
    except OSError as exc:
        return f"cannot write {_MARKER_PATH}: {exc}"
    return None


class _StageTimer:
    """Collect durations for one ordered host command."""

    def __init__(self) -> None:
        self.durations: dict[str, float] = {}

    @contextlib.contextmanager
    def timed(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self.durations[name] = round(time.monotonic() - started, 3)


def _refuse(problem: str, fix: str) -> int:
    print(refusal("upgrade", problem, fix), file=sys.stderr)
    return 1


def _preconditions(
    io: Host, *, checkout: Path, retry: str
) -> tuple[StageResult, releasetag.CheckoutOwner | None]:
    """Docker Compose answers and the checkout is a clean work tree with a known owner."""

    docker_fix = f"Run {report.command('host provision --only docker-engine')}, then re-run {retry}."
    owner_fix = f"Correct the checkout's ownership and its passwd entry, then re-run {retry}."
    worktree_fix = f"Commit or stash the checkout's changes as its owner, then re-run {retry}."
    try:
        compose = io.run(["docker", "compose", "version"])
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            StageResult("preconditions", False, f"Docker Compose is unavailable: {exc}", docker_fix),
            None,
        )
    if compose.returncode != 0:
        return (
            StageResult(
                "preconditions",
                False,
                f"Docker Compose version check failed: {command_detail(compose)}",
                docker_fix,
            ),
            None,
        )

    owner = releasetag.checkout_owner(io, checkout)
    if isinstance(owner, str):
        return (
            StageResult("preconditions", False, "checkout owner could not be resolved", owner_fix),
            None,
        )
    try:
        work_tree = releasetag.run_git(io, checkout, owner, ("rev-parse", "--is-inside-work-tree"))
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            StageResult("preconditions", False, f"checkout is not a Git work tree: {exc}", worktree_fix),
            owner,
        )
    if work_tree.returncode != 0 or work_tree.stdout.strip() != "true":
        return (
            StageResult("preconditions", False, "checkout is not a Git work tree", worktree_fix),
            owner,
        )
    clean = releasetag.tracked_clean(io, checkout, owner)
    if isinstance(clean, str):
        return (
            StageResult("preconditions", False, f"checkout status failed: {clean}", worktree_fix),
            owner,
        )
    if not clean:
        return (
            StageResult(
                "preconditions",
                False,
                "checkout is dirty",
                f"Commit or stash the checkout's changes as {owner.name}, then re-run {retry}.",
            ),
            owner,
        )
    return StageResult("preconditions", True, f"checkout is clean and owned by {owner.name}", ""), owner


def _resolve_tag(
    io: Host, checkout: Path, owner: releasetag.CheckoutOwner, tag: str
) -> tuple[str | None, str | None]:
    try:
        result = releasetag.run_git(io, checkout, owner, ("rev-parse", f"{tag}^{{commit}}"))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, command_detail(result)
    commit = next((line.strip() for line in result.stdout.splitlines() if line.strip()), None)
    return commit, None if commit is not None else "git rev-parse returned no commit"


def _manual_fetch_fix(checkout: Path, owner: releasetag.CheckoutOwner, tag: str) -> str:
    return (
        f"Run git fetch --tags --force origin in {checkout} as {owner.name}, then re-run "
        f"{_upgrade()} {tag}."
    )


def _fetch_stage(
    io: Host,
    *,
    checkout: Path,
    owner: releasetag.CheckoutOwner,
    tag: str,
) -> tuple[StageResult, str | None, str | None]:
    before, _ = _resolve_tag(io, checkout, owner, tag)
    try:
        fetched = releasetag.run_git(io, checkout, owner, ("fetch", "--tags", "--force", "origin"))
    except (OSError, subprocess.SubprocessError) as exc:
        fetched = subprocess.CompletedProcess([], 1, "", str(exc))
    target_commit, resolve_problem = _resolve_tag(io, checkout, owner, tag)
    if target_commit is None:
        if fetched.returncode != 0:
            return (
                StageResult(
                    "fetch",
                    False,
                    f"fetch failed and tag {tag} is not present",
                    _manual_fetch_fix(checkout, owner, tag),
                ),
                None,
                None,
            )
        return (
            StageResult(
                "fetch",
                False,
                f"tag {tag} could not be resolved: {resolve_problem or 'unknown error'}",
                _manual_fetch_fix(checkout, owner, tag),
            ),
            None,
            None,
        )
    try:
        head = releasetag.run_git(io, checkout, owner, ("rev-parse", "HEAD"))
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            StageResult("fetch", False, f"current commit could not be read: {exc}", _before_new_tree_fix(tag)),
            None,
            None,
        )
    if head.returncode != 0:
        return (
            StageResult(
                "fetch",
                False,
                f"current commit could not be read: {command_detail(head)}",
                _before_new_tree_fix(tag),
            ),
            None,
            None,
        )
    from_commit = next((line.strip() for line in head.stdout.splitlines() if line.strip()), None)
    if from_commit is None:
        return (
            StageResult("fetch", False, "current commit could not be read", _before_new_tree_fix(tag)),
            None,
            None,
        )
    if fetched.returncode != 0:
        detail = f"fetch failed; tag {tag} was already present at {target_commit}, continuing"
    else:
        detail = f"fetched tags; {tag} resolves to {target_commit}"
    if before is not None and before != target_commit:
        detail += f"; moved from {before} by this fetch"
    return StageResult("fetch", True, detail, ""), target_commit, from_commit


def _signature_stage(
    io: Host,
    *,
    checkout: Path,
    owner: releasetag.CheckoutOwner,
    tag: str,
) -> StageResult:
    verification = releasetag.verify_tag(io, checkout, owner, tag)
    if verification.status == "missing-signers":
        signers = checkout / releasetag.RELEASE_SIGNERS
        return StageResult(
            "signature",
            False,
            verification.detail,
            f"Restore {signers} from the installed release tag as {owner.name}, then "
            f"re-run {_upgrade()} {tag}. See docs/runbooks/release-files.md §12.",
        )
    if verification.status != "verified":
        return StageResult(
            "signature",
            False,
            f"tag {tag} is not signed by the release key: {verification.detail}",
            _signature_fix(tag),
        )
    detail = f"tag {tag} is signed by the release key"
    if verification.detail:
        detail += f": {verification.detail}"
    return StageResult("signature", True, detail, "")


def _tree_version(
    io: Host, checkout: Path, owner: releasetag.CheckoutOwner, tag: str
) -> tuple[Version | None, str | None]:
    try:
        result = releasetag.run_git(io, checkout, owner, ("show", f"{tag}:gideon/__init__.py"))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, command_detail(result)
    match = _VERSION_ASSIGNMENT_RE.search(result.stdout)
    if match is None:
        return None, "tag tree does not declare __version__"
    try:
        return Version.parse(match.group(2)), None
    except ValueError as exc:
        return None, str(exc)


def _breaking_text(
    io: Host,
    *,
    checkout: Path,
    owner: releasetag.CheckoutOwner,
    current: Version,
    tag: str,
    version: Version,
) -> str:
    """The ``## Breaking`` sections of the release notes the cross passes.

    Each crossed major's ``v<K>.0.0`` note, then the target's own when it is a
    later minor or patch, read from the target tag's tree in version order.
    There is no changelog fallback: a lower tag refuses before this reader, so
    every target it sees is ``v1.0.0`` or later, whose major note the release
    note contract requires; the changelog is internal and not exported.
    """
    note_versions = [
        Version(major, 0, 0)
        for major in range(current.major + 1, version.major + 1)
    ]
    if version.minor != 0 or version.patch != 0:
        note_versions.append(version)
    sections: list[str] = []
    for note_version in note_versions:
        try:
            shown = releasetag.run_git(
                io,
                checkout,
                owner,
                ("show", f"{tag}:docs/release-notes/v{note_version}.md"),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if shown.returncode != 0:
            continue
        lines = shown.stdout.splitlines()
        start = next((index for index, line in enumerate(lines) if line.strip() == "## Breaking"), None)
        if start is None:
            continue
        end = next(
            (index for index in range(start + 1, len(lines)) if _HEADING_RE.match(lines[index])),
            len(lines),
        )
        section = "\n".join(lines[start:end]).strip()
        if section:
            sections.append(section)

    return "\n\n".join(sections) or _NO_BREAKING


def _version_stage(
    io: Host,
    *,
    checkout: Path,
    owner: releasetag.CheckoutOwner,
    tag: str,
    target_commit: str,
    acknowledge_breaking: bool,
) -> tuple[StageResult, Version | None, Version | None]:
    try:
        current = Version.parse(gideon.__version__)
        target_from_tag = Version.from_tag(tag)
    except ValueError as exc:
        return StageResult("version", False, str(exc), _tag_fix()), None, None
    target_from_tree, tree_problem = _tree_version(io, checkout, owner, tag)
    if target_from_tree is None:
        return (
            StageResult(
                "version",
                False,
                f"could not read the version from {tag}'s tree: {tree_problem or 'unknown error'}",
                _before_new_tree_fix(tag),
            ),
            None,
            None,
        )
    if target_from_tree != target_from_tag:
        return (
            StageResult(
                "version",
                False,
                f"tag {tag} names a tree at version {target_from_tree}, not {target_from_tag}",
                f"Retag a tree whose __version__ is {target_from_tag}, then re-run upgrade {tag}.",
            ),
            current,
            target_from_tag,
        )
    if target_from_tag < current:
        return (
            StageResult(
                "version",
                False,
                f"target {tag} is lower than the current version {current}",
                f"Use {_rollback()} for a release rollback, "
                f"or {report.command('restore --from staging')} for data restore.",
            ),
            current,
            target_from_tag,
        )
    if target_from_tag.major != current.major:
        # The release notes are the one reader of a major's Breaking section
        # (see _breaking_text for why the changelog is not a second).
        print(
            _breaking_text(
                io,
                checkout=checkout,
                owner=owner,
                current=current,
                tag=tag,
                version=target_from_tag,
            )
        )
        if not acknowledge_breaking:
            return (
                StageResult(
                    "version",
                    False,
                    f"major-version change {current.major} → {target_from_tag.major} is not acknowledged",
                    f"Review the Breaking section, then re-run upgrade {tag} --acknowledge-breaking.",
                ),
                current,
                target_from_tag,
            )
    return (
        StageResult(
            "version",
            True,
            f"current {current}; target {target_from_tag} at {target_commit}",
            "",
        ),
        current,
        target_from_tag,
    )


def _run_current_preflight(
    child: argparse.Namespace,
    *,
    host: UpgradeHost,
    site_path: PathLike,
    lock_path: PathLike | None = None,
    models_path: PathLike | None = None,
    egress_path: PathLike | None = None,
    courts_path: PathLike | None = None,
    steps: Sequence[Step] | None = None,
    checks: Sequence[PreflightCheck] | None = None,
) -> int:
    """Run the current tree's checks before the new release converges the host."""

    return preflight.run_preflight(
        child,
        host=host,
        site_path=site_path,
        lock_path=lock_path,
        models_path=models_path,
        egress_path=egress_path,
        courts_path=courts_path,
        steps=steps,
        checks=checks,
        advisory_fix=_PREFLIGHT_ADVISORY_FIX,
        observer=getattr(child, "observe", None),
    )


def _default_runners(
    io: UpgradeHost, *, site_path: PathLike, rendered_dir: PathLike
) -> dict[str, Runner]:
    """The current tree's in-process commands with the keyword arguments they take."""

    return {
        "preflight": lambda child: _run_current_preflight(
            child, host=io, site_path=site_path
        ),
        "backup": lambda child: backup.run_backup_run(
            child, host=io, site_path=site_path, rendered_dir=rendered_dir
        ),
    }


def _phase_runners(
    io: UpgradeHost, live: style.LiveRun, runners: Mapping[str, Runner] | None, *,
    site_path: PathLike, rendered_dir: PathLike,
) -> dict[str, Runner]:
    """Draw the in-process commands' rows within their parent stage."""

    def nested(runner: Runner, fold: style.Fold | None) -> Runner:
        def run(child: argparse.Namespace) -> int:
            with live.nested(fold=fold):
                return runner(child)

        return run

    if runners is None:
        runners = _default_runners(io, site_path=site_path, rendered_dir=rendered_dir)
    return {name: nested(runner, _PREFLIGHT_FOLD if name == "preflight" else None) for name, runner in runners.items()}


def _runner_stage(name: str, command_path: str, code: int, fix: str) -> StageResult:
    if code == 0:
        return StageResult(name, True, f"{command_path} completed", "")
    return StageResult(name, False, f"{command_path} refused (exit {code})", fix)


def _preflight_stage(
    code: int, observed: Sequence[preflight.ObservedRow], fix: str
) -> StageResult:
    """The pre-checkout row, naming the provision steps left to the new release.

    An injected runner that observes nothing gets the generic forms.
    """

    result = _runner_stage("preflight", "preflight", code, fix)
    warned = [
        row.name
        for row in observed
        if row.provision_step and row.report.severity is Severity.WARN
    ]
    if not result.ok or not warned:
        return result
    noun, pronoun = ("step", "it") if len(warned) == 1 else ("steps", "them")
    return replace(
        result,
        detail=f"{result.detail}; {len(warned)} unconverged provision {noun}: "
        f"{', '.join(warned)}; the new release's provision converges {pronoun}",
    )


def _backup_label_pattern(tag: str) -> re.Pattern[str]:
    return re.compile(rf"^pre-{re.escape(tag)}(?:{_PRE_RELEASE_SET_SUFFIX.pattern})?$")


def _backup_stage(
    io: Host,
    *,
    checkout: Path,
    tag: str,
    target_version: Version,
    target_commit: str,
    from_commit: str,
    runner: Runner,
    now: datetime,
) -> tuple[StageResult, str | None]:
    """The pre-upgrade set: reused only when the checkout already stands at the tag.

    A checkout at the tag's commit is the one durable proof that an earlier attempt
    crossed the checkout, so the running stack is what that attempt's set describes
    and a new set of it would be no rollback material.  Any other attempt takes a
    fresh full set, suffixed when the plain label is taken by an attempt that never
    crossed.
    """

    fix = _before_new_tree_fix(tag)
    try:
        refs = backupset.list_sets(io)
    except OSError as exc:
        return StageResult("backup", False, f"cannot list backup sets: {exc}", fix), None
    pattern = _backup_label_pattern(tag)
    if from_commit == target_commit:
        reusable = next(
            (
                ref
                for ref in refs
                if ref.manifest is not None
                and pattern.fullmatch(ref.label) is not None
                and ref.manifest.release != str(target_version)
            ),
            None,
        )
        if reusable is None or reusable.manifest is None:
            return (
                StageResult(
                    "backup",
                    False,
                    f"checkout is already at {tag}, but no pre-upgrade set for an "
                    "earlier release remains",
                    "Restore an earlier set by hand with "
                    f"{report.command('restore --from staging --set <label>')}, then retry upgrade.",
                ),
                None,
            )
        return (
            StageResult(
                "backup",
                True,
                f"reused {reusable.label} taken at {reusable.manifest.finished.isoformat()} "
                f"for commit {reusable.manifest.commit}",
                "",
            ),
            reusable.label,
        )

    labels = {ref.label.removesuffix(backupset.PARTIAL_SUFFIX) for ref in refs}
    plain = f"pre-{tag}"
    label = plain
    candidate_time = now
    while label in labels:
        label = f"{plain}-{backupset.nightly_label(candidate_time)}"
        candidate_time += timedelta(seconds=1)
    child = argparse.Namespace(command_path="backup run", full=True, label=label)
    result = _runner_stage("backup", "backup run", runner(child), fix)
    if not result.ok:
        return result, None
    # The set is the rollback's record: its manifest must name the commit the
    # checkout is leaving, or rollback could never find where to return.
    try:
        taken = next((ref for ref in backupset.list_sets(io) if ref.label == label), None)
    except OSError as exc:
        return StageResult("backup", False, f"cannot re-read backup sets: {exc}", fix), None
    if taken is None or taken.manifest is None:
        return StageResult("backup", False, f"set {label} is not complete after backup run", fix), None
    if taken.manifest.commit != from_commit:
        return (
            StageResult(
                "backup",
                False,
                f"set {label} records commit {taken.manifest.commit}, not the checkout's "
                f"{from_commit}, so a rollback could not find it",
                f"Make git -C {checkout} rev-parse HEAD answer as root, then re-run "
                f"{_upgrade()} {tag}.",
            ),
            None,
        )
    detail = f"fresh pre-upgrade set {label}"
    if label != plain:
        detail += f" ({plain} exists from an attempt that never crossed the checkout and may predate later writes)"
    return StageResult("backup", True, detail, ""), label


def _write_audit(
    audit_api: Any,
    io: Host,
    rendered_dir: PathLike,
    row: audit_module.AuditRow,
    *,
    stage: str,
    detail: str,
    fix: str,
) -> StageResult:
    problem = audit_api.write_rows(io, rendered_dir, (row,))
    if problem is not None:
        return StageResult(stage, False, f"{detail}: {problem}", fix)
    return StageResult(stage, True, detail, "")


def _child_argv(executable: str, arguments: Sequence[str]) -> list[str]:
    return [executable, "-m", "gideon", *arguments]


def _child_stage(
    io: Host,
    *,
    live: style.LiveRun,
    executable: str,
    checkout: Path,
    name: str,
    arguments: Sequence[str],
    fix: str,
    fold: style.Fold | None = None,
    omit_next: str = "",
) -> StageResult:
    """A stage the new tree runs itself, its rows streamed to the operator."""

    command_path = " ".join(arguments)
    argv = _child_argv(executable, arguments)
    try:
        if live.drawing:
            streaming = cast(SplitStreamingHost, io)
            with live.nested(fold=fold, omit_next=omit_next), streaming.stream_split(argv, cwd=checkout) as stream:
                for source, line in stream:
                    print(line.removesuffix("\n"), file=sys.stdout if source == "stdout" else sys.stderr)
                code = stream.returncode
                assert code is not None
        else:
            code = io.run(argv, cwd=checkout, passthrough=True).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult(name, False, f"{command_path} failed: {exc}", fix)
    if code != 0:
        return StageResult(name, False, f"{command_path} failed (exit {code}); its rows above carry the fix", fix)
    return StageResult(name, True, f"{command_path} completed", "")


def _checkout_stage(io: Host, plan: UpgradePlan, owner: releasetag.CheckoutOwner) -> StageResult:
    if plan.from_commit == plan.target_commit:
        return StageResult("checkout", True, f"checkout already at {plan.tag}", "")
    fix = _before_new_tree_fix(plan.tag)
    try:
        result = releasetag.run_git(io, plan.checkout, owner, ("checkout", "--detach", plan.tag))
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("checkout", False, f"git checkout failed: {exc}", fix)
    if result.returncode != 0:
        return StageResult("checkout", False, f"git checkout failed: {command_detail(result)}", fix)
    return StageResult("checkout", True, f"checked out {plan.tag} as {plan.owner}", "")


def _version_probe(
    io: Host, *, executable: str, checkout: Path, target: Version
) -> str | None:
    """The problem with the new tree's ``--version`` answer, or None when it is the tag's."""

    try:
        result = io.run(_child_argv(executable, ("--version",)), cwd=checkout, passthrough=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"version probe failed: {exc}"
    if result.returncode != 0:
        return f"version probe failed: {command_detail(result)}"
    expected = f"gideon {target}"
    if result.stdout.strip() != expected:
        return f"new tree reported {result.stdout.strip() or 'no version'}, expected {expected}"
    return None


def _applied_release(io: Host, rendered_dir: PathLike) -> str | None:
    try:
        document = yaml.safe_load(io.read_text(Path(rendered_dir) / "applied.yaml"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(document, Mapping):
        return None
    release = document.get("release")
    return release if isinstance(release, str) else None


@dataclass(frozen=True, slots=True)
class _Stack:
    """A fresh Compose read: the services the rendered project declares, and their rows."""

    expected: frozenset[str]
    rows: tuple[Mapping[str, object], ...]

    def problem(self) -> str | None:
        """The first declared service without a container, not running, or not healthy."""

        by_name = {
            str(row["Service"]): row for row in self.rows if isinstance(row.get("Service"), str)
        }
        for service in sorted(self.expected):
            row = by_name.get(service)
            if row is None:
                return f"service {service} has no container"
            if row.get("State") != "running":
                return f"service {service} is not running"
            if row.get("Health", "") not in ("", "healthy"):
                return f"service {service} is not healthy"
        return None

    def whole(self) -> bool:
        """Every declared service running: the state a safety set can be taken from."""

        running = {str(row.get("Service")) for row in self.rows if row.get("State") == "running"}
        return self.expected <= running


def _read_stack(io: Host, rendered_dir: PathLike) -> _Stack | str:
    """The declared services and their containers on a fresh read, or the problem.

    ``compose ps`` lists containers only, so a service that was never created is
    absent from it; the declared set from ``compose config`` is what "every
    service" is judged against.
    """

    try:
        declared = io.run(stack.compose_argv(rendered_dir, "config", "--services"))
        listed = io.run(stack.compose_argv(rendered_dir, "ps", "--all", "--format", "json"))
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Compose service check failed: {exc}"
    for result in (declared, listed):
        if result.returncode != 0:
            return f"Compose service check failed: {command_detail(result)}"
    expected = frozenset(line.strip() for line in declared.stdout.splitlines() if line.strip())
    if not expected:
        return "the rendered project declares no services"
    rows = stack.parse_ps(listed.stdout)
    if rows is None:
        return "Compose service check returned invalid JSON"
    return _Stack(expected, rows)


def _verify_stage(
    io: Host, *, executable: str, checkout: Path, rendered_dir: PathLike, target: Version
) -> StageResult:
    """The new tree answers with the tag's version, the applied record names it, the stack is whole."""

    problem = _version_probe(io, executable=executable, checkout=checkout, target=target)
    if problem is None:
        applied_release = _applied_release(io, rendered_dir)
        if applied_release != str(target):
            problem = f"applied record names {applied_release or 'no release'}, expected {target}"
    if problem is None:
        current = _read_stack(io, rendered_dir)
        problem = current if isinstance(current, str) else current.problem()
    if problem is not None:
        return StageResult("verify", False, problem, _after_apply_fix())
    return StageResult(
        "verify",
        True,
        f"new tree reports gideon {target}; the applied record names it; every service is running and healthy",
        "",
    )


def _release_tag(text: str) -> str | None:
    """*text* when it is a tag of the release grammar, else None."""

    try:
        Version.from_tag(text)
    except ValueError:
        return None
    return text


def _release_tag_for_set(label: str) -> str | None:
    """The tag a pre-upgrade set's label names: ``pre-<tag>`` or ``pre-<tag>-<timestamp>``.

    An operator's other ``pre-*`` labels and the ``pre-rollback-*`` safety sets
    name no tag and are never rollback material.
    """

    if not label.startswith("pre-"):
        return None
    return _release_tag(_PRE_RELEASE_SET_SUFFIX.sub("", label.removeprefix("pre-")))


def _rollback_select_stage(
    io: Host,
    *,
    checkout: Path,
    rendered_dir: PathLike,
    owner: releasetag.CheckoutOwner,
    current_version: Version,
    tag: str | None,
    marker: _Marker | None,
) -> tuple[StageResult, _RollbackPlan | None]:
    try:
        refs = backupset.list_sets(io)
    except OSError as exc:
        return StageResult("select", False, f"cannot list backup sets: {exc}", _rollback_fix()), None

    candidates: list[tuple[backupset.SetRef, str, backupset.Manifest]] = []
    for ref in refs:
        if not ref.complete or ref.manifest is None:
            continue
        release_tag = _release_tag_for_set(ref.label)
        if release_tag is None or (tag is not None and release_tag != tag):
            continue
        candidates.append((ref, release_tag, ref.manifest))
    if not candidates:
        target_text = f" for {tag}" if tag is not None else ""
        return (
            StageResult(
                "select",
                False,
                f"no complete pre-upgrade set is available{target_text}",
                _rollback_by_hand_fix(),
            ),
            None,
        )

    selected, _, manifest = max(candidates, key=lambda item: item[2].finished)
    try:
        commit = releasetag.run_git(
            io,
            checkout,
            owner,
            ("cat-file", "-e", f"{manifest.commit}^{{commit}}"),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("select", False, f"cannot verify set commit: {exc}", _rollback_fetch_fix()), None
    if commit.returncode != 0:
        return (
            StageResult(
                "select",
                False,
                f"set {selected.label} names commit {manifest.commit}, which is not in the checkout",
                _rollback_fetch_fix(),
            ),
            None,
        )
    try:
        target_version = Version.parse(manifest.release)
    except ValueError as exc:
        return (
            StageResult("select", False, f"set {selected.label} has an invalid release: {exc}", _rollback_by_hand_fix()),
            None,
        )
    resumed = ""
    if current_version == target_version:
        # The tree already runs the set's release: a finished rollback when no
        # rollback is in progress and the applied record names it too, else one
        # that stopped after its checkout and resumes here from the previous tree.
        applied_release = _applied_release(io, rendered_dir)
        if marker is None and applied_release == manifest.release:
            return (
                StageResult(
                    "select",
                    False,
                    f"the running tree and the applied record are both at {manifest.release}; "
                    "there is nothing to roll back to",
                    f"Run {report.command(f'restore --from staging --set {selected.label}')} "
                    "for the data alone.",
                ),
                None,
            )
        resumed = (
            f"; resuming after a checkout to {manifest.release} (the applied record names "
            f"{applied_release or 'no release'})"
        )
    plan = _RollbackPlan(
        checkout=checkout,
        owner=owner,
        current_version=current_version,
        target_version=target_version,
        target_release=manifest.release,
        target_commit=manifest.commit,
        set_label=selected.label,
        archive_through=manifest.archive_through,
    )
    return (
        StageResult(
            "select",
            True,
            f"selected {selected.label}; release={manifest.release}; commit={manifest.commit}; "
            f"archive_through={manifest.archive_through.isoformat()}{resumed}",
            "",
        ),
        plan,
    )


def _restore_verdict(io: Host, *, rendered_dir: PathLike, release: str) -> tuple[bool, str]:
    """Whether a restore is needed, judged from the rendered manifest, and why.

    render_to_disk writes the manifest as apply's first act before any stage
    touches the stores; a manifest still naming the set's release proves the new
    tree's apply never completed a render.  applied.yaml is never consulted: it is
    written only after verify, so an old value says nothing about a failed apply.
    """

    manifest_path = Path(rendered_dir) / "manifest.yaml"
    try:
        text = io.read_text(manifest_path)
    except FileNotFoundError:
        return True, "rendered manifest is missing"
    except (OSError, UnicodeError) as exc:
        return True, f"rendered manifest is unreadable ({exc})"
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return True, f"rendered manifest is unparsable ({exc})"
    if not isinstance(document, Mapping):
        return True, "rendered manifest is not a mapping"
    if document.get("release") == release:
        return False, f"rendered manifest names {release}, so the new release never completed a render"
    return True, f"rendered manifest names {document.get('release', 'no release')}, not {release}"


def _rollback_plan_stage(
    io: Host, *, rendered_dir: PathLike, plan: _RollbackPlan, marker: _Marker | None, now: datetime
) -> tuple[StageResult, _RollbackPlan | None, _Marker | None]:
    """Decide whether this run restores, resuming a rollback in progress when one is recorded."""

    if marker is not None:
        if marker.set_label != plan.set_label:
            return (
                StageResult(
                    "plan",
                    False,
                    f"a rollback of {marker.set_label} begun {marker.started} is in progress",
                    f"Re-run {_rollback()} {_release_tag_for_set(marker.set_label) or ''} to finish it, "
                    f"or {_marker_fix()}",
                ),
                None,
                None,
            )
        needed = marker.restore_needed and not marker.restored
        state = (
            "the restore is still pending"
            if needed
            else ("the restore is done" if marker.restore_needed else "checkout-only")
        )
        detail = f"resuming the rollback of {marker.set_label} begun {marker.started}; {state}"
        return StageResult("plan", True, detail, ""), replace(plan, restore_needed=needed), marker
    needed, reason = _restore_verdict(io, rendered_dir=rendered_dir, release=plan.target_release)
    fresh = _Marker(plan.set_label, needed, False, now.isoformat())
    problem = _write_marker(io, fresh)
    if problem is not None:
        return StageResult("plan", False, problem, _marker_fix()), None, None
    verdict = "restore needed" if needed else "checkout-only"
    return StageResult("plan", True, f"{verdict}; {reason}", ""), replace(plan, restore_needed=needed), fresh


def _rollback_safety_stage(
    io: Host,
    *,
    rendered_dir: PathLike,
    plan: _RollbackPlan,
    runner: Runner,
    now: datetime,
) -> StageResult:
    """A whole running stack gets a safety set from the current tree before anything stops."""

    if not plan.restore_needed:
        return StageResult("safety", True, "skipped (the new release never applied)", "")
    docker_fix = f"Check that Docker is running (systemctl status docker), then re-run {_rollback()}."
    current = _read_stack(io, rendered_dir)
    if isinstance(current, str):
        return StageResult("safety", False, current, docker_fix)
    if not current.whole():
        return StageResult(
            "safety",
            True,
            "partial or stopped stack; anything written since the upgrade began is not preserved",
            "",
        )
    label = f"pre-rollback-{backupset.nightly_label(now)}"
    code = runner(argparse.Namespace(command_path="backup run", full=True, label=label))
    if code != 0:
        return StageResult("safety", False, f"backup run refused (exit {code})", _rollback_safety_fix())
    return StageResult("safety", True, f"whole stack running; safety set {label} taken", "")


def _rollback_backup_lock(
    io: UpgradeHost, held: contextlib.ExitStack, *, command_path: str, now: datetime,
) -> StageResult | None:
    try:
        outcome = backuplock.take(io, command=report.command_name(command_path), now=now)
    except OSError as exc:
        return StageResult(
            "preconditions", False, f"the backup lock could not be taken: {exc}",
            f"Repair access to the backup lock, then run {report.command(command_path)} again.",
        )
    if outcome.problem is not None:
        return StageResult(
            "preconditions", False, outcome.problem.problem,
            f"{outcome.problem.fix} Then run {report.command(command_path)} again.",
        )
    if outcome.state is backuplock.State.NESTED:
        return StageResult(
            "preconditions", False, "the backup lock is already held by this process",
            f"Wait for the current backup operation to finish, then run {report.command(command_path)} again.",
        )
    held.callback(backuplock.release, io)
    problem = derivedstores.unfinished_reseed(io, command_path=command_path)
    if problem is not None:
        return StageResult("preconditions", False, problem.problem, problem.fix)
    return None


def _rollback_stop_stage(io: Host, rendered_dir: PathLike) -> StageResult:
    try:
        result = io.run(stack.compose_argv(rendered_dir, "down"))
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("stop", False, f"Compose down failed: {exc}", _rollback_fix())
    if result.returncode != 0:
        return StageResult("stop", False, f"Compose down failed: {command_detail(result)}", _rollback_fix())
    return StageResult("stop", True, "stack stopped", "")


def _rollback_identity_stage(io: Host, plan: _RollbackPlan) -> StageResult:
    """Remove the box identity when the selected tree cannot exclude it."""

    try:
        refs = backupset.list_sets(io)
    except OSError as exc:
        return StageResult("identity", False, f"cannot list backup sets: {exc}", _rollback_fix())
    selected = next((ref for ref in refs if ref.label == plan.set_label), None)
    if selected is None or selected.manifest is None:
        return StageResult(
            "identity",
            False,
            f"selected backup set {plan.set_label} was not found",
            _rollback_fix(),
        )

    try:
        io.stat(AGE_IDENTITY_PATH)
    except FileNotFoundError:
        present = False
    except OSError as exc:
        return StageResult(
            "identity",
            False,
            f"cannot inspect {AGE_IDENTITY_PATH}: {exc}",
            _rollback_fix(),
        )
    else:
        present = True
    recipients = selected.manifest.recipients
    if len(recipients) == 1:
        if not present:
            return StageResult(
                "identity",
                True,
                "box identity already absent: the set's tree seals to one recipient",
                "",
            )
        try:
            io.unlink(AGE_IDENTITY_PATH, missing_ok=True)
        except OSError as exc:
            return StageResult(
                "identity",
                False,
                f"box identity could not be removed: {exc}",
                _rollback_fix(),
            )
        return StageResult(
            "identity",
            True,
            "box identity removed: the set's tree seals to one recipient",
            "",
        )
    detail = (
        "box identity kept" if present else "box identity already absent"
    )
    return StageResult(
        "identity",
        True,
        f"{detail}: the set's tree seals to {len(recipients)} recipients",
        "",
    )


def _rollback_checkout_stage(io: Host, plan: _RollbackPlan) -> StageResult:
    try:
        head = releasetag.run_git(io, plan.checkout, plan.owner, ("rev-parse", "HEAD"))
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("checkout", False, f"current commit could not be read: {exc}", _rollback_fix())
    if head.returncode != 0:
        return StageResult("checkout", False, f"current commit could not be read: {command_detail(head)}", _rollback_fix())
    current_commit = next((line.strip() for line in head.stdout.splitlines() if line.strip()), None)
    if current_commit == plan.target_commit:
        return StageResult("checkout", True, f"checkout already at {plan.target_commit}", "")
    try:
        tags = releasetag.run_git(
            io,
            plan.checkout,
            plan.owner,
            ("tag", "--points-at", plan.target_commit),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("checkout", False, f"git tag lookup failed: {exc}", _rollback_fetch_fix())
    if tags.returncode != 0:
        return StageResult("checkout", False, f"git tag lookup failed: {command_detail(tags)}", _rollback_fetch_fix())
    ref = next(
        (candidate for candidate in tags.stdout.splitlines() if _release_tag(candidate.strip())),
        plan.target_commit,
    )
    ref = ref.strip()
    try:
        result = releasetag.run_git(io, plan.checkout, plan.owner, ("checkout", "--detach", ref))
    except (OSError, subprocess.SubprocessError) as exc:
        return StageResult("checkout", False, f"git checkout failed: {exc}", _rollback_fix())
    if result.returncode != 0:
        return StageResult("checkout", False, f"git checkout failed: {command_detail(result)}", _rollback_fix())
    return StageResult("checkout", True, f"checked out {ref} for {plan.target_commit} as {plan.owner.name}", "")


def _withdraw_wrappers(io: LstatHost) -> list[str]:
    """Withdraw the running release's wrappers and read back any remaining entries."""

    # Every wrapper this release lists goes, so the checked-out tree writes back exactly its own.
    paths = (
        devwrappers.SNAPSHOT_HOME / "current",
        *(devwrappers.WRAPPER_HOME / spec.name for spec in devwrappers.WRAPPERS),
    )
    for path in paths:
        # Read back every entry, even one whose removal raised or returned normally.
        with contextlib.suppress(OSError):
            io.unlink(path, missing_ok=True)
    remaining = []
    for path in paths:
        try:
            io.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            remaining.append(f"cannot confirm withdrawal of {path}: {exc}")
        else:
            remaining.append(f"still in place: {path}")
    return remaining


def _withdraw_adapters(io: LstatHost) -> tuple[list[str], list[str]]:
    """Withdraw the managed adapter files and report remaining and foreign entries."""

    paths = []
    remaining = []
    kept = []
    for path, marker in session.ADAPTER_WITHDRAWALS:
        if marker is not None:
            try:
                current = io.read_text(path)
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError) as exc:
                remaining.append(f"cannot confirm withdrawal of {path}: {exc}")
                continue
            if current.partition("\n")[0] != marker:
                kept.append(f"kept {path} (another party owns it)")
                continue
        paths.append(path)
        with contextlib.suppress(OSError):
            io.unlink(path, missing_ok=True)
    for path in paths:
        try:
            io.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            remaining.append(f"cannot confirm withdrawal of {path}: {exc}")
        else:
            remaining.append(f"still in place: {path}")
    return remaining, kept


def _rollback_wrappers_stage(
    io: LstatHost, *, live: style.LiveRun, executable: str, checkout: Path, tag: str,
) -> StageResult:
    """Re-converge the session wrappers without holding the product's rollback."""

    steps = ("session-hook", "dev-wrappers")
    commands = [report.command(f"host provision --only {step}") for step in steps]
    fix = f"Once the rollback has finished, run {commands[0]}, then {commands[1]}."
    try:
        build_box = io.exists(nogpu.BUILD_BOX_PATH)
    except OSError as exc:
        return StageResult("wrappers", True, f"unknown (cannot read {nogpu.BUILD_BOX_PATH}: {exc})", fix)
    if not build_box:
        return StageResult("wrappers", True, "skipped (not the build box)", "")

    module = checkout / "gideon/host/steps/devwrappers.py"
    unreadable = ""
    try:
        has_step = io.exists(module)
    except OSError as exc:
        has_step, unreadable = True, f"cannot read {module}: {exc}"
    removal = "Once the rollback has finished, remove each entry named here by hand and read that it is gone"
    leftover_fix = (f"{removal}, then run {commands[0]}, then {commands[1]}." if has_step
                    else f"{removal}; the checked-out release has no wrapper step to run.")

    remaining = _withdraw_wrappers(io)
    adapter_remaining, kept = _withdraw_adapters(io)
    remaining.extend(adapter_remaining)

    def row(detail: str, repair: str = "") -> StageResult:
        return StageResult("wrappers", True, "; ".join((detail, *dict.fromkeys(kept))), repair)

    if remaining:
        return row(f"incomplete withdrawal; {'; '.join(remaining)}", leftover_fix)
    if unreadable:
        return row(f"withdrawn ({unreadable})", fix)
    if not has_step:
        return row("withdrawn (the release predates the session wrappers)")

    for step in steps:
        child = _child_stage(
            io, live=live, executable=executable, checkout=checkout, name="wrappers",
            arguments=("host", "provision", "--only", step), fix=fix,
        )
        if not child.ok:
            remaining = _withdraw_wrappers(io)
            if step == "session-hook":
                adapter_remaining, adapter_kept = _withdraw_adapters(io)
                remaining.extend(adapter_remaining)
                kept.extend(adapter_kept)
            if remaining:
                return row(f"incomplete withdrawal ({child.detail}); {'; '.join(remaining)}", leftover_fix)
            return row(f"withdrawn ({child.detail})", fix)
    return row(f"re-converged {tag}")


def _read_unit_links(io: Host, unit_dir: Path) -> dict[str, list[Path]] | str:
    """Read links to rendered units, including links whose targets are gone."""

    try:
        result = io.run(["find", str(_SYSTEMD_DIR), "-type", "l", "-printf", r"%P\t%l\n"])
    except (OSError, UnicodeError) as exc:
        return f"systemd unit links could not be read: {exc}"
    if result.returncode != 0:
        return f"systemd unit links could not be read: {command_detail(result)}"
    links: dict[str, list[Path]] = {}
    for line in result.stdout.splitlines():
        relative_path, tab, target = line.partition("\t")
        if not tab or not relative_path or not target:
            return "systemd unit link listing is malformed"
        path = _SYSTEMD_DIR / relative_path
        if path.name.endswith((".timer", ".service")) and Path(target).parent == unit_dir:
            links.setdefault(path.name, []).append(path)
    return links


def _rollback_units_stage(io: Host, *, rendered_dir: PathLike) -> StageResult:
    """Disable linked units the restored applied record does not name.

    The restore removes the newer release's unit files and returns a record
    that never named them, so the older tree's apply would leave their enable
    links standing, and a later upgrade would read a returning timer's link as
    a person's stop.  Timers go before services; a never-loaded unit counts as
    disabled only once the links read back show it unlinked.
    """

    rendered_root = Path(rendered_dir)
    unit_dir = rendered_root / "systemd"
    stale_units: tuple[str, ...] | None = None

    def refuse(detail: str, *, failed_unit: str | None = None) -> StageResult:
        return StageResult("units", False, detail, _rollback_units_fix(io, unit_dir, stale_units, failed_unit))

    try:
        applied = read_applied_manifest(io, rendered_root / "applied.yaml")
    except (OSError, TypeError, ValueError) as exc:
        return refuse(f"restored applied manifest is unreadable: {exc}")
    links = _read_unit_links(io, unit_dir)
    if isinstance(links, str):
        return refuse(links)
    kept_units = applied_units(applied, ".timer") | applied_units(applied, ".service")
    stale_units = tuple(sorted(links.keys() - kept_units, key=lambda unit: (unit.endswith(".service"), unit)))
    if not stale_units:
        return StageResult("units", True, "no stale unit is linked", "")

    try:
        reload = io.run(["systemctl", "daemon-reload"])
    except OSError as exc:
        return refuse(f"systemctl daemon-reload failed: {exc}")
    if reload.returncode != 0:
        return refuse(f"systemctl daemon-reload failed: {command_detail(reload)}")
    for unit in stale_units:
        problem = disable_unit(io, unit)
        if problem is not None:
            return refuse(problem, failed_unit=unit)

    links = _read_unit_links(io, unit_dir)
    if isinstance(links, str):
        return refuse(links)
    still_linked = [unit for unit in stale_units if unit in links]
    if still_linked:
        return refuse(f"still linked after disable: {', '.join(still_linked)}")
    detail = f"disabled {', '.join(stale_units)}"
    unreset = [problem for unit in stale_units if (problem := _reset_failed_problem(io, unit)) is not None]
    if unreset:
        detail += f"; failed state not reset: {'; '.join(unreset)}"
    return StageResult("units", True, detail, "")


def _reset_failed_problem(io: Host, unit: str) -> str | None:
    """Clear a disabled unit's failed state, reporting a failure unless the unit reads inactive.

    A timer active when its file went stays in systemd's memory as failed
    after its disable, listed by ``systemctl --failed`` until a reboot, its
    load state already ``not-found``; so a failed reset passes only on a read
    of the unit's activity, which a unit systemd no longer holds answers
    ``inactive``.  The links are already gone, so a failure is named, never
    refused.
    """

    try:
        result = io.run(["systemctl", "reset-failed", unit])
    except OSError as exc:
        problem = f"{unit} ({exc})"
    else:
        if result.returncode == 0:
            return None
        problem = f"{unit} ({command_detail(result)})"
    try:
        state = io.run(["systemctl", "show", "--property=ActiveState", "--value", unit])
    except OSError:
        return problem
    return None if state.returncode == 0 and state.stdout.strip() == "inactive" else problem


def _run_rollback(
    args: argparse.Namespace,
    *,
    io: UpgradeHost,
    live: style.LiveRun,
    config: site.SiteConfig,
    site_path: PathLike,
    rendered_dir: PathLike,
    checkout: Path,
    runners: Mapping[str, Runner] | None,
    executable: str,
    now: datetime | None,
    audit_api: Any,
    client_factory: Callable[..., owui.Client] | None,
    backup_lock: contextlib.ExitStack,
    matters_lock: contextlib.ExitStack,
    sleep: Callable[[float], None],
) -> int:
    """Restore the pre-upgrade set and re-apply the release it describes."""

    tag = getattr(args, "tag", None)
    if tag is not None and (not isinstance(tag, str) or _release_tag(tag) is None):
        return _refuse(f"target tag is invalid: {tag}.", _TAG_GRAMMAR_FIX)
    effective_now = aware_now(now)
    if effective_now is None:
        return _refuse("upgrade's clock value must be timezone-aware.", "Use an aware UTC time, then retry.")
    phase_runners = _phase_runners(io, live, runners, site_path=site_path, rendered_dir=rendered_dir)
    timer = _StageTimer()

    live.heading("Before the rollback")
    report.start_stage("preconditions")
    with timer.timed("preconditions"):
        preconditions, owner = _preconditions(io, checkout=checkout, retry=_rollback())
        if preconditions.ok and owner is not None:
            # Read before the marker is read or written, so a refused run leaves
            # no restore verdict for a later run to resume from.
            command_path = "upgrade --rollback" if tag is None else f"upgrade --rollback {tag}"
            guard = _rollback_backup_lock(io, backup_lock, command_path=command_path, now=effective_now)
            if guard is not None:
                preconditions = guard
            else:
                outcome = take_matters_lock(io, command_path=command_path, now=effective_now, sleep=sleep)
                if outcome.problem is not None:
                    preconditions = StageResult("preconditions", False, outcome.problem.problem, outcome.problem.fix)
                elif outcome.state is backuplock.State.HELD:
                    matters_lock.callback(backuplock.release, io, lock=backuplock.MATTERS_LOCK)
    print_stage(preconditions)
    if not preconditions.ok or owner is None:
        return 1

    report.start_stage("select")
    marker = _read_marker(io)
    if isinstance(marker, str):
        print_stage(StageResult("select", False, marker, _marker_fix()))
        return 1
    with timer.timed("select"):
        select_result, plan = _rollback_select_stage(
            io,
            checkout=checkout,
            rendered_dir=rendered_dir,
            owner=owner,
            current_version=Version.parse(gideon.__version__),
            tag=tag,
            marker=marker,
        )
    print_stage(select_result)
    if not select_result.ok or plan is None:
        return 1
    live.outcome = (
        f"rolled back to {plan.target_release}"
        if plan.current_version == plan.target_version
        else f"rolled back {plan.current_version} → {plan.target_release}"
    )

    report.start_stage("plan")
    with timer.timed("plan"):
        plan_result, planned, marker = _rollback_plan_stage(
            io, rendered_dir=rendered_dir, plan=plan, marker=marker, now=effective_now
        )
    print_stage(plan_result)
    if not plan_result.ok or planned is None or marker is None:
        return 1
    plan = planned

    live.heading("Safety backup")
    report.start_stage("safety")
    with timer.timed("safety"):
        safety_result = _rollback_safety_stage(
            io,
            rendered_dir=rendered_dir,
            plan=plan,
            runner=phase_runners["backup"],
            now=effective_now,
        )
    print_stage(safety_result)
    if not safety_result.ok:
        return 1

    run_id = str(uuid.uuid4())

    def row(phase: str, **detail: object) -> audit_module.AuditRow:
        return audit_module.AuditRow(
            run_id,
            "rollback",
            None,
            None,
            None,
            (),
            {"phase": phase, "set_label": plan.set_label, **detail},
        )

    live.heading(f"Switch back to {plan.target_release}")
    report.start_stage("audit-intent")
    with timer.timed("audit-intent"):
        intent_attempt = _write_audit(
            audit_api,
            io,
            rendered_dir,
            row(
                "intent",
                from_version=str(plan.current_version),
                to_release=plan.target_release,
                commit=plan.target_commit,
                restore_needed=plan.restore_needed,
            ),
            stage="audit-intent",
            detail="rollback intent recorded",
            fix=_rollback_fix(),
        )
    intent_recorded = intent_attempt.ok
    if intent_attempt.ok:
        intent_result = intent_attempt
    else:
        intent_result = StageResult(
            "audit-intent",
            True,
            f"rollback intent deferred: {intent_attempt.detail}",
            "",
        )
    print_stage(intent_result)

    wrappers_verdict = "not-run"

    def failed(phase: str) -> int:
        report.start_stage("audit-applied")
        with timer.timed("audit-applied"):
            applied_result = _write_audit(
                audit_api,
                io,
                rendered_dir,
                row(
                    "failed",
                    failed_phase=phase,
                    durations=dict(timer.durations),
                    intent_recorded=intent_recorded,
                    wrappers=wrappers_verdict,
                ),
                stage="audit-applied",
                detail=f"rollback failure recorded at {phase}",
                fix=_rollback_fix(),
            )
        print_stage(applied_result)
        return 1

    timezone = ZoneInfo(config.office.timezone)
    report.start_stage("announce")
    handle, announced = announcesync.raise_announcement(
        io, rendered_dir, command=report.command_name("upgrade --rollback"), hostname=config.hostname,
        timezone=timezone, site_path=site_path,
        now=effective_now if now is not None else datetime.now(UTC),
        client_factory=client_factory,
    )
    try:
        print_stage(announced)
        report.start_stage("stop")
        with timer.timed("stop"):
            stop_result = (
                _rollback_stop_stage(io, rendered_dir)
                if plan.restore_needed
                else StageResult("stop", True, "skipped (the new release never applied)", "")
            )
        print_stage(stop_result)
        matters_lock.close()
        if not stop_result.ok:
            return failed("stop")
        if plan.restore_needed:
            backup_lock.close()

        report.start_stage("identity")
        with timer.timed("identity"):
            identity_result = _rollback_identity_stage(io, plan)
        print_stage(identity_result)
        if not identity_result.ok:
            return failed("identity")

        report.start_stage("checkout")
        with timer.timed("checkout"):
            checkout_result = _rollback_checkout_stage(io, plan)
        print_stage(checkout_result)
        if not checkout_result.ok:
            return failed("checkout")

        # The checked-out tree's own provision steps run in children, before
        # any restore, even on a resumed or checkout-only rollback.
        report.start_stage("wrappers")
        with timer.timed("wrappers"):
            wrappers_result = _rollback_wrappers_stage(
                io, live=live, executable=executable, checkout=plan.checkout, tag=f"v{plan.target_version}",
            )
        print_stage(wrappers_result)
        wrappers_verdict = wrappers_result.detail.split(maxsplit=1)[0]

        if plan.restore_needed:
            live.heading("Restore")
        report.start_stage("render")
        if plan.restore_needed:
            with timer.timed("render"):
                render_result = _child_stage(
                    io,
                    live=live,
                    executable=executable,
                    checkout=plan.checkout,
                    name="render",
                    arguments=("render",),
                    fix=_rollback_render_fix(plan.checkout, tag),
                )
        elif marker.restored:
            render_result = StageResult("render", True, "skipped (already restored by the earlier run)", "")
        else:
            render_result = StageResult("render", True, "skipped (the new release never applied)", "")
        print_stage(render_result)
        if not render_result.ok:
            return failed("render")

        report.start_stage("restore")
        if plan.restore_needed:
            with timer.timed("restore"):
                restore_result = _child_stage(
                    io,
                    live=live,
                    executable=executable,
                    checkout=plan.checkout,
                    name="restore",
                    arguments=("restore", "--from", "staging", "--set", plan.set_label),
                    fix=_rollback_fix(),
                    omit_next="apply",
                )
            if restore_result.ok:
                problem = _write_marker(io, replace(marker, restored=True))
                if problem is not None:
                    restore_result = StageResult(
                        "restore", False, f"restore completed, but the record of it failed: {problem}", _marker_fix()
                    )
        elif marker.restored:
            restore_result = StageResult("restore", True, "skipped (already restored by the earlier run)", "")
        else:
            restore_result = StageResult("restore", True, "skipped (the new release never applied)", "")
        print_stage(restore_result)
        if not restore_result.ok:
            return failed("restore")

        report.start_stage("units")
        if plan.restore_needed or marker.restored:
            with timer.timed("units"):
                units_result = _rollback_units_stage(io, rendered_dir=rendered_dir)
        else:
            units_result = StageResult("units", True, "skipped (the new release never applied)", "")
        print_stage(units_result)
        if not units_result.ok:
            return failed("units")

        live.heading(f"Apply {plan.target_release}")
        report.start_stage("apply")
        with timer.timed("apply"):
            apply_result = _child_stage(
                io,
                live=live,
                executable=executable,
                checkout=plan.checkout,
                name="apply",
                arguments=("apply",),
                fix=_rollback_fix(),
            )
        backup_lock.close()
        print_stage(apply_result)
        if not apply_result.ok:
            return failed("apply")

        report.start_stage("verify")
        with timer.timed("verify"):
            verify_result = _verify_stage(
                io,
                executable=executable,
                checkout=plan.checkout,
                rendered_dir=rendered_dir,
                target=plan.target_version,
            )
        print_stage(verify_result)
        if not verify_result.ok:
            return failed("verify")

        report.start_stage("worker-verify")
        with timer.timed("worker-verify"):
            worker_verify_result = _child_stage(
                io,
                live=live,
                executable=executable,
                checkout=plan.checkout,
                name="worker-verify",
                arguments=("worker", "verify"),
                fix=_rollback_worker_verify_fix(tag),
            )
        print_stage(worker_verify_result)
        if not worker_verify_result.ok:
            return failed("worker-verify")

        report.start_stage("engine-verify")
        with timer.timed("engine-verify"):
            engine_verify_result = _child_stage(
                io,
                live=live,
                executable=executable,
                checkout=plan.checkout,
                name="engine-verify",
                arguments=("engine", "verify"),
                # The restored tree's command may predate the logs command, so the
                # read is the failed check's own fix, printed by that tree.
                fix=(
                    "Do not go live on this engine. Follow the fix on engine verify's failed row above, "
                    f"correct the engine or driver, then run {report.command('engine verify')} by hand."
                ),
            )
        print_stage(engine_verify_result)
        if not engine_verify_result.ok:
            return failed("engine-verify")

        report.start_stage("audit-applied")
        with timer.timed("audit-applied"):
            applied_result = _write_audit(
                audit_api,
                io,
                rendered_dir,
                row(
                    "applied",
                    durations=dict(timer.durations),
                    intent_recorded=intent_recorded,
                    wrappers=wrappers_verdict,
                ),
                stage="audit-applied",
                detail="rollback applied",
                fix=_rollback_fix(),
            )
            # The record goes only once the row is written: a re-run after a failed
            # row must still find it, or it would refuse with nothing left to do.
            if applied_result.ok:
                try:
                    io.unlink(_MARKER_PATH, missing_ok=True)
                except OSError as exc:
                    applied_result = StageResult(
                        "audit-applied",
                        False,
                        f"rollback applied, but the rollback record could not be removed: {exc}",
                        _marker_fix(),
                    )
        print_stage(applied_result)
        return int(not applied_result.ok)
    finally:
        report.start_stage("clear")
        # The restore may have replaced the site's retention policy.
        restored = site.load_site(Path(site_path), host=io)
        cleared: StageResult | None
        if restored.errors or restored.config is None:
            cleared = announcesync.release_announcement(
                io, handle, reason=f"could not load {site_path}: {site_problem(restored) or 'the site file is invalid.'}",
                fix=f"Correct {site_path}, then run {report.command('announcements sync')}.",
            )
        else:
            cleared = announcesync.clear_announcement(
                io, rendered_dir, handle, hostname=config.hostname, timezone=timezone,
                site_path=site_path,
                now=effective_now if now is not None else datetime.now(UTC), client_factory=client_factory,
            )
        if cleared is not None:
            print_stage(cleared)


def run_upgrade(
    args: argparse.Namespace,
    *,
    live: style.LiveRun | None = None,
    host: UpgradeHost | None = None,
    site_path: PathLike = _SITE_PATH,
    rendered_dir: PathLike = _RENDERED_DIR,
    checkout: PathLike | None = None,
    runners: Mapping[str, Runner] | None = None,
    python: str | None = None,
    now: datetime | None = None,
    audit: Any | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the forward upgrade or rollback path; exit 0 iff every stage is ok."""

    io = host or RealHost()
    audit_api = audit if audit is not None else audit_module
    rollback = bool(getattr(args, "rollback", False))
    tag = getattr(args, "tag", None)
    command_path = "upgrade --rollback" if rollback else f"upgrade {tag or '<tag>'}"
    if io.geteuid() != 0:
        return _refuse("root is required.", report.root_fix(command_path))
    retry = report.command(command_path)
    loaded = site.load_site(Path(site_path), host=io)
    if loaded.errors or loaded.config is None:
        return _refuse(
            site_problem(loaded) or "the site file is invalid.",
            f"Correct /etc/gideon/site.yaml, then re-run {retry}.",
        )
    config = loaded.config
    root = Path(__file__).parents[2] if checkout is None else Path(checkout)
    executable = sys.executable if python is None else python
    live = style.LiveRun.inert("upgrade") if live is None else live
    if rollback:
        with contextlib.ExitStack() as backup_lock, contextlib.ExitStack() as matters_lock:
            return _run_rollback(
                args,
                io=io,
                live=live,
                config=config,
                site_path=site_path,
                rendered_dir=rendered_dir,
                checkout=root,
                runners=runners,
                executable=executable,
                now=now,
                audit_api=audit_api,
                client_factory=client_factory,
                backup_lock=backup_lock,
                matters_lock=matters_lock,
                sleep=sleep,
            )
    acknowledge_disruption = bool(getattr(args, "acknowledge_disruption", False))
    if not isinstance(tag, str) or not tag:
        return _refuse("a target tag is required.", _tag_fix())
    try:
        Version.from_tag(tag)
    except ValueError:
        return _refuse(f"target tag is invalid: {tag}.", _TAG_GRAMMAR_FIX)
    effective_now = aware_now(now)
    if effective_now is None:
        return _refuse(
            "upgrade's clock value must be timezone-aware.", "Use an aware UTC time, then retry upgrade."
        )

    phase_runners = _phase_runners(io, live, runners, site_path=site_path, rendered_dir=rendered_dir)
    before_fix = _before_new_tree_fix(tag)
    after_checkout_fix = _after_checkout_fix(tag)
    provision_fix = _provision_fix(tag)
    audit_fix = f"Check the rendered Postgres service, then re-run {retry}."
    timer = _StageTimer()

    live.heading("Before the upgrade")
    report.start_stage("preconditions")
    with timer.timed("preconditions"):
        preconditions, owner = _preconditions(io, checkout=root, retry=retry)
    print_stage(preconditions)
    if not preconditions.ok or owner is None:
        return 1

    report.start_stage("fetch")
    with timer.timed("fetch"):
        fetched, target_commit, from_commit = _fetch_stage(
            io, checkout=root, owner=owner, tag=tag
        )
    print_stage(fetched)
    if not fetched.ok or target_commit is None or from_commit is None:
        return 1

    report.start_stage("signature")
    with timer.timed("signature"):
        signature = _signature_stage(io, checkout=root, owner=owner, tag=tag)
    print_stage(signature)
    if not signature.ok:
        return 1

    report.start_stage("version")
    with timer.timed("version"):
        version_result, current_version, target_version = _version_stage(
            io,
            checkout=root,
            owner=owner,
            tag=tag,
            target_commit=target_commit,
            acknowledge_breaking=bool(getattr(args, "acknowledge_breaking", False)),
        )
    print_stage(version_result)
    if not version_result.ok or current_version is None or target_version is None:
        return 1
    live.outcome = f"upgraded to {tag}" if current_version == target_version else f"upgraded {current_version} → {tag}"

    observed: list[preflight.ObservedRow] = []
    live.heading("Preflight")
    report.start_stage("preflight")
    with timer.timed("preflight"):
        current_preflight = _preflight_stage(
            phase_runners["preflight"](
                argparse.Namespace(command_path="preflight", observe=observed.append)
            ),
            observed,
            before_fix,
        )
    print_stage(current_preflight)
    if not current_preflight.ok:
        return 1

    live.heading("Pre-upgrade backup")
    report.start_stage("backup")
    with timer.timed("backup"):
        backup_result, set_label = _backup_stage(
            io,
            checkout=root,
            tag=tag,
            target_version=target_version,
            target_commit=target_commit,
            from_commit=from_commit,
            runner=phase_runners["backup"],
            now=effective_now,
        )
    print_stage(backup_result)
    if not backup_result.ok or set_label is None:
        return 1

    plan = UpgradePlan(
        checkout=root,
        owner=owner.name,
        owner_uid=owner.uid,
        current_version=current_version,
        from_commit=from_commit,
        tag=tag,
        target_version=target_version,
        target_commit=target_commit,
        set_label=set_label,
    )
    run_id = str(uuid.uuid4())

    def row(phase: str, **detail: object) -> audit_module.AuditRow:
        return audit_module.AuditRow(
            run_id, "upgrade", None, None, None, (), {"phase": phase, "set_label": plan.set_label, **detail}
        )

    live.heading(f"Switch to {plan.tag}")
    report.start_stage("audit-intent")
    with timer.timed("audit-intent"):
        intent = _write_audit(
            audit_api,
            io,
            rendered_dir,
            row(
                "intent",
                from_version=str(plan.current_version),
                to_tag=plan.tag,
                from_commit=plan.from_commit,
                to_commit=plan.target_commit,
            ),
            stage="audit-intent",
            detail="upgrade intent recorded",
            fix=audit_fix,
        )
    print_stage(intent)
    if not intent.ok:
        return 1

    def failed(phase: str) -> int:
        """After the intent row, a failure is recorded by the old process, then exit 1."""

        report.start_stage("audit-applied")
        with timer.timed("audit-applied"):
            result = _write_audit(
                audit_api,
                io,
                rendered_dir,
                row("failed", failed_phase=phase, durations=dict(timer.durations)),
                stage="audit-applied",
                detail=f"upgrade failure recorded at {phase}",
                fix=audit_fix,
            )
        print_stage(result)
        return 1

    timezone = ZoneInfo(config.office.timezone)
    report.start_stage("announce")
    handle, announced = announcesync.raise_announcement(
        io, rendered_dir, command=report.command_name("upgrade"), hostname=config.hostname,
        timezone=timezone, site_path=site_path,
        now=effective_now if now is not None else datetime.now(UTC),
        client_factory=client_factory,
    )
    try:
        print_stage(announced)
        report.start_stage("checkout")
        with timer.timed("checkout"):
            checkout_result = _checkout_stage(io, plan, owner)
        print_stage(checkout_result)
        if not checkout_result.ok:
            return failed("checkout")

        # The new release's CLI runs in children. The parent uses modules loaded
        # before checkout for verification, audit, and announcement cleanup.
        provision_arguments = ("host", "provision") + (
            (ACKNOWLEDGE_DISRUPTION_FLAG,) if acknowledge_disruption else ()
        )
        live.heading(f"Apply {plan.tag}")
        for name, key, arguments, fix in (
            ("provision", "provision", provision_arguments, provision_fix),
            ("preflight", "new-tree-preflight", ("preflight",), after_checkout_fix),
            ("apply", "apply", ("apply",), _after_apply_fix()),
        ):
            report.start_stage(name)
            with timer.timed(key):
                result = _child_stage(
                    io,
                    live=live,
                    executable=executable,
                    checkout=plan.checkout,
                    name=name,
                    arguments=arguments,
                    fix=fix,
                    fold=_PREFLIGHT_FOLD if name == "preflight" else None,
                )
            print_stage(result)
            if not result.ok:
                return failed(key)

        report.start_stage("verify")
        with timer.timed("verify"):
            verify_result = _verify_stage(
                io,
                executable=executable,
                checkout=plan.checkout,
                rendered_dir=rendered_dir,
                target=plan.target_version,
            )
        print_stage(verify_result)
        if not verify_result.ok:
            return failed("verify")

        report.start_stage("worker-verify")
        with timer.timed("worker-verify"):
            worker_verify_result = _child_stage(
                io,
                live=live,
                executable=executable,
                checkout=plan.checkout,
                name="worker-verify",
                arguments=("worker", "verify"),
                fix=_worker_verify_fix(plan.tag, rendered_dir),
            )
        print_stage(worker_verify_result)
        if not worker_verify_result.ok:
            return failed("worker-verify")

        report.start_stage("engine-verify")
        with timer.timed("engine-verify"):
            engine_verify_result = _child_stage(
                io,
                live=live,
                executable=executable,
                checkout=plan.checkout,
                name="engine-verify",
                arguments=("engine", "verify"),
                fix=_after_apply_fix(),
            )
        print_stage(engine_verify_result)
        if not engine_verify_result.ok:
            return failed("engine-verify")

        report.start_stage("audit-applied")
        with timer.timed("audit-applied"):
            applied = _write_audit(
                audit_api,
                io,
                rendered_dir,
                row("applied", durations=dict(timer.durations)),
                stage="audit-applied",
                detail="upgrade applied",
                fix=audit_fix,
            )
        print_stage(applied)
        return int(not applied.ok)
    finally:
        report.start_stage("clear")
        cleared = announcesync.clear_announcement(
            io, rendered_dir, handle, hostname=config.hostname, timezone=timezone,
            site_path=site_path,
            now=effective_now if now is not None else datetime.now(UTC), client_factory=client_factory,
        )
        if cleared is not None:
            print_stage(cleared)
