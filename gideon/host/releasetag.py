"""Read and bundle signed release tags and read the markers of their tree copies."""

import os
import re
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from gideon.host.report import Problem, command, command_detail
from gideon.host.sysio import Host

RELEASE_SIGNERS: Final = Path("config/release-signers")
MARKER: Final = ".gideon-release"
ROOT_GIT_ENV: Final = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
}
MAX_BUNDLE_BYTES: Final = 1024 * 1024 * 1024  # exempt: guard against filling the disk, never tuned
COMMIT_RE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_VERSION_RE: Final = re.compile(
    r"^(?P<prefix>v?)(?P<major>0|[1-9][0-9]*)\."
    r"(?P<minor>0|[1-9][0-9]*)\."
    r"(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


def version_parts(value: str, *, require_tag: bool = False) -> tuple[int, int, int, tuple[str, ...]]:
    """Parse the shared SemVer grammar, requiring the v prefix for release tags."""

    if require_tag and (not isinstance(value, str) or not value.startswith("v")):
        raise ValueError("release tag must start with v")
    if not isinstance(value, str):
        raise TypeError("version must be a string")
    match = _VERSION_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid SemVer version: {value}")
    prerelease_text = match.group("pre")
    prerelease = () if prerelease_text is None else tuple(prerelease_text.split("."))
    for identifier in prerelease:
        if identifier.isdigit() and len(identifier) > 1 and identifier[0] == "0":
            raise ValueError(f"numeric pre-release identifier has leading zero: {identifier}")
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch")), prerelease


@dataclass(frozen=True, slots=True)
class ReleaseMarker:
    tag: str
    commit: str


def read_marker(checkout: Path, *, root: int = 0) -> ReleaseMarker | None | Problem:
    """Read a release marker from a real, root-owned tree, or report its absence or a problem."""

    problem = Problem(
        "the release marker is unreadable, unsafe or malformed",
        f"Run {command('host provision --only dev-wrappers')} from the checkout.",
    )
    try:
        directory = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        return problem
    try:
        try:
            info = os.stat(MARKER, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None
        tree = os.fstat(directory)
        if (tree.st_uid != root or tree.st_mode & 0o022 or not stat.S_ISREG(info.st_mode)
                or info.st_uid != root or info.st_mode & 0o022):
            return problem
        descriptor = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != root or info.st_mode & 0o022:
                return problem
            tag, commit = stream.read().decode("ascii").removesuffix("\n").split("\n")
        version_parts(tag, require_tag=True)
        if COMMIT_RE.fullmatch(commit) is None:
            return problem
    except (OSError, ValueError):
        return problem
    finally:
        os.close(directory)
    return ReleaseMarker(tag, commit)


@dataclass(frozen=True, slots=True)
class CheckoutOwner:
    name: str
    uid: int


def checkout_owner(io: Host, checkout: Path) -> CheckoutOwner | str:
    """Resolve the checkout's owner through passwd, or return the reading's problem."""

    try:
        uid = io.stat(checkout).st_uid
        result = io.run(["getent", "passwd", str(uid)])
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return f"checkout owner could not be resolved: {exc}"
    if result.returncode != 0:
        return f"checkout uid {uid} could not be resolved: {command_detail(result)}"
    for line in result.stdout.splitlines():
        fields = line.split(":")
        if len(fields) < 7 or not fields[0]:
            continue
        try:
            entry_uid = int(fields[2])
        except ValueError:
            continue
        if entry_uid == uid:
            return CheckoutOwner(fields[0], uid)
    return f"no passwd entry for checkout uid {uid}"


def _git_argv(owner: CheckoutOwner, arguments: Sequence[str], *, file_limit: int | None = None) -> list[str]:
    argv = ["git", *arguments]
    if file_limit is not None:
        # Apply the ceiling in the owner's process, after sudo has set its limits.
        argv = ["/usr/bin/prlimit", f"--fsize={file_limit}:{file_limit}", "--", *argv]
    if owner.uid != 0:
        argv = ["sudo", "-u", owner.name, *argv]
    return argv


def run_git(
    io: Host, checkout: Path, owner: CheckoutOwner, arguments: Sequence[str]
) -> subprocess.CompletedProcess[str]:
    return io.run(_git_argv(owner, arguments), cwd=checkout)


def bundle_tag(
    io: Host, checkout: Path, owner: CheckoutOwner, tag: str, destination: Path
) -> subprocess.CompletedProcess[str]:
    """Have the checkout owner bundle one tag ref to a private file opened by root."""

    version_parts(tag, require_tag=True)
    return io.run([
        "/bin/sh", "-c", 'umask 077; bundle=$1; shift; exec "$@" > "$bundle"',
        "git-bundle", str(destination),
        *_git_argv(owner, ("bundle", "create", "-", f"refs/tags/{tag}"), file_limit=MAX_BUNDLE_BYTES),
    ], cwd=checkout, env=ROOT_GIT_ENV)


def tracked_clean(io: Host, checkout: Path, owner: CheckoutOwner) -> bool | str:
    """True for a clean tracked tree, False for changes, or the reading's problem."""

    try:
        # Untracked files are outside the release tree.
        result = run_git(io, checkout, owner, ("status", "--porcelain", "--untracked-files=no"))
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return str(exc)
    if result.returncode != 0:
        return command_detail(result)
    return not result.stdout.strip()


@dataclass(frozen=True, slots=True)
class HeadTag:
    commit: str
    tag: str | None


def tag_at_head(io: Host, checkout: Path, owner: CheckoutOwner) -> HeadTag | str:
    """Read HEAD's commit and its unique annotated release tag, if any, or a problem."""

    try:
        head = run_git(io, checkout, owner, ("rev-parse", "--verify", "HEAD^{commit}"))
        if head.returncode != 0:
            return f"current commit could not be read: {command_detail(head)}"
        commit = head.stdout.strip()
        if COMMIT_RE.fullmatch(commit) is None:
            return "git rev-parse returned no commit id"
        listing = run_git(io, checkout, owner, (
            "for-each-ref", "--points-at", commit,
            "--format=%(objecttype)%09%(refname:strip=2)", "refs/tags",
        ))
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return f"release tag could not be read: {exc}"
    if listing.returncode != 0:
        return f"git tag lookup failed: {command_detail(listing)}"
    tags: list[str] = []
    for line in listing.stdout.splitlines():
        kind, separator, name = line.partition("\t")
        if not separator or not kind or not name:
            return "git tag listing is malformed"
        if kind != "tag":
            continue
        try:
            version_parts(name, require_tag=True)
        except ValueError:
            continue
        tags.append(name)
    if len(tags) > 1:
        return f"ambiguous release tags at {commit}: {', '.join(sorted(tags))}"
    return HeadTag(commit, tags[0] if tags else None)


@dataclass(frozen=True, slots=True)
class Signature:
    status: Literal["verified", "unverified", "unavailable", "missing-signers"]
    detail: str


def verify_tag(io: Host, checkout: Path, owner: CheckoutOwner, tag: str) -> Signature:
    """Verify against the checkout's release signers, retaining the verifier's detail."""

    signers = checkout / RELEASE_SIGNERS
    try:
        if not io.exists(signers):
            return Signature("missing-signers", f"release signers file {signers} is missing")
        result = run_git(io, checkout, owner, ("-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", tag))
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return Signature("unavailable", command_detail(subprocess.CompletedProcess([], 1, "", str(exc))))
    if result.returncode == 0:
        detail = command_detail(result) if result.stdout.strip() or result.stderr.strip() else ""
        return Signature("verified", detail)
    return Signature("unverified" if result.returncode == 1 else "unavailable", command_detail(result))
