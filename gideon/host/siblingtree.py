"""Run the sibling's fixed commands through a checked sudo account.

The session wrappers for up and smoke take exactly --worktree PATH or --tag
TAG. Eval-run, turns and sample-build take the same source followed by their
verb's checked words, eval-run's among them the bare switch --keep.
Program takes the same source and one service word,
running its standard-input program inside that service without converging,
and refuses a selected release whose tools.cistack lacks the verb. Down takes
no words or --wipe. The effective account must be root and SUDO_UID must
resolve to a non-root caller. The primary is the repository
prefix of a worktree path or the caller's working directory for a tag. The
primary must be the caller's own. Paths are absolute and already normal and
are walked through real directories writable only by root or the caller
(including the caller's private group). A worktree is one slug directly under its primary's
worktrees directory and must be registered there. Root holds it open and reads
only the named inputs through no-follow descriptors, refusing foreign owners,
special files, missing entries and either copy ceiling. Bytecode caches are
skipped. The copy is published by slug and digest of its paths and copied
bytes, and the installed release's tools.cistack runs against it.

The runner's gideon-ci-smoke wrapper binds the runner's checkout in its own
root-owned text and takes no words, so no argument, variable or working
directory chooses the path. The checkout is walked as a worktree is, its final
directory must be the caller's, and its named inputs are copied under the
reserved name gh-runner.push, which no worktree may take; no Git runs. A held
lock skips the push's smoke with two stage rows and exit 0, nothing staged.

Root never runs Git in a caller-owned repository. The caller's Git reads the
registration and streams the one release tag ref into a bundle opened by root,
with the caller's own home, emptied environment and GIT_CONFIG_NOSYSTEM=1.
For a release tag matching the tag grammar, root fetches that bundle with
object checking into a fresh bare repository in private staging, where root's
Git runs with auto-maintenance off, so no detached child writes there. The bundle and the fetched pack are each held under the bundle
ceiling, so a refused tag cannot fill the disk. The ref must be an annotated tag of a commit, and its SSH signature
must verify against the installed release's signers. Only then does root
export the commit through a private index, including paths omitted by archive.
Links, other non-regular tracked entries, the reserved marker and a missing
tools.cistack entrypoint refuse. The completed export has a tag and commit
marker written last and is published by tag and commit. An existing export
is checked before reuse. The tag's own tools.cistack runs against its export.
The acceptance program shares the tag intake and builds a repository in its own home.
Down runs the installed release's code.

The state home is root-owned and 0755. The trees, tags and staging homes are
0700, with published directories 0755 and files 0644, all root-owned. Private
staging is removed on every outcome. A non-blocking lock covers preparation,
child and prune. Turns and eval-run's ranked or assessed input, and program's
program, are read to a byte bound into an unnamed root-only file before opening the source or taking
the lock. Other children receive empty stdin. All receive a fixed environment,
with bytecode and user site disabled. The harness children run in their own
process group. The first stop is forwarded to the group (hangup as termination),
later stops are absorbed, and the lock stays held until the group empties,
with a group kill after the stop's grace period. A stopped call exits 1 and
skips pruning. Only a successful child permits removal of
copies neither the rendered document nor any sibling container mounts. If
either reading fails, all copies are kept and the child's result stands.
Refused arguments, caller, path, entries or tag exit 2, wrapper failures exit
1, otherwise the child's code stands. Every refusal names the bound wrapper
and its fix on one line.
"""

import ctypes
import errno
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Final, Literal

WRAPPER_HOME: Final = Path("/usr/local/sbin")
RELEASE_COPY: Final = Path("/usr/local/lib/gideon-dev/current")
STATE_HOME: Final = Path("/var/lib/gideon-dev")
TREES_HOME: Final = STATE_HOME / "trees"
PUSH_TREE_NAME: Final = "gh-runner.push"
TAGS_HOME: Final = STATE_HOME / "tags"
STAGING_HOME: Final = STATE_HOME / "staging"
LOCK_PATH: Final = STATE_HOME / "lock"
CI_PROJECT: Final = "gideon-ci"
CI_COMPOSE: Final = Path("/data/ci/compose.yaml")
RELEASE_SIGNERS: Final = Path("config/release-signers")
MARKER: Final = ".gideon-release"
SLUG_RE: Final = re.compile(r"[A-Za-z0-9._-]+")
_TAG_IDENTIFIER: Final = r"(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
TAG_RE: Final = re.compile(
    rf"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-{_TAG_IDENTIFIER}(?:\.{_TAG_IDENTIFIER})*)?"
)
COMMIT_RE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CHILD_ENV: Final = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}
# A fetch starts a detached `git maintenance run --auto`, which from git 2.56 still
# holds objects/maintenance.lock after the fetch returns, so a walk or removal of
# the fetched repository meets an entry that vanishes under it.
NO_AUTO_MAINTENANCE: Final = {
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
}

# exempt: guards against filling the disk, never tuned.
MAX_ENTRIES: Final = 100_000
MAX_BYTES: Final = 512 * 1024 * 1024
MAX_BUNDLE_BYTES: Final = 1024 * 1024 * 1024
# exempt: guards against an input or a child that does not end, never tuned.
MAX_STDIN_BYTES: Final = 8 * 1024 * 1024
STOP_SECONDS: Final = 90.0
FILES: Final = ("host.lock", "images.lock", "models.lock", "courts.yaml")
TREES: Final = ("gideon", "compose", "config", "migrations", "corpus/lockfiles", "eval")
WORKTREES: Final = Path(".claude/worktrees")
_DIRECTORY_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_TREE_FIX: Final = "Restore the named inputs as real files and directories owned by the calling account."
_PATH_FIX: Final = "Use a registered worktree of the calling account or run the tag form from its repository."
_PUSH_FIX: Final = "Push to main so the runner checks its tree out again as its own account."
_RELEASE_FIX: Final = "Run sudo python3 -m gideon host provision --only dev-wrappers from the checkout."
_STATE_FIX: Final = "Repair the state home's ownership and modes as root."
_DOCKER_FIX: Final = "Repair access to the sibling's Docker daemon, then retry."
_TAG_FIX: Final = "Use a release tag signed by a key in the installed release's signers file."
_TAG_TREE_FIX: Final = "Use a signed release tag with a complete tree of regular files."
_TAG_COPY_FIX: Final = "Inspect the tag copy as root and remove the invalid copy before retrying."
_CISTACK_ENTRY: Final = Path("tools/cistack/__main__.py")
_CISTACK_PROGRAM: Final = Path("tools/cistack/program.py")
_SKIP_DETAIL: Final = (
    "another sibling wrapper holds the lock; the sibling untouched, nothing evaluated, nothing recorded"
)
_RUN_ID: Final = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


@dataclass(frozen=True, slots=True)
class Verb:
    switches: frozenset[str] = frozenset()
    valued_flags: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    repeatable_flags: frozenset[str] = frozenset()
    stdin_flags: frozenset[str] = frozenset()
    passes_stdin: bool = False
    positionals: tuple[re.Pattern[str], ...] = ()


VERBS: Final = {
    "eval-run": Verb(
        switches=frozenset({"--force", "--decision", "--unsigned", "--tuning", "--keep"}),
        valued_flags={
            "--slice": re.compile(r"[a-z0-9-]+"),
            "--kind": re.compile(r"manual|smoke|candidate"),
            "--against": _RUN_ID,
            "--width": re.compile(r"[0-9]{1,3}"),
            "--baseline": re.compile(r"off|plan-off|plan-on|rerank-off|floor-0|rescore-off"),
            "--override": re.compile(
                r"[a-z0-9._]+=(?:-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|[A-Za-z0-9._@-]{1,64})"
            ),
            "--thinking-budget": re.compile(r"[0-9]{1,6}|off"),
            "--sampling": re.compile(r"card-thinking@1|card-instruct@1|card-instruct-no-penalty@1"),
            "--instruction": re.compile(r"legal-instruction(?:-[a-z0-9]+){0,4}@[1-9][0-9]{0,2}"),
            "--generation": re.compile(
                r"(caselaw)__corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}__[a-z0-9]+(?:-[a-z0-9]+)*(?:__sample)?"
            ),
            "--over": SLUG_RE,
        },
        repeatable_flags=frozenset({"--slice", "--override"}), stdin_flags=frozenset({"--ranked", "--assessed"}),
    ),
    "turns": Verb(
        switches=frozenset({"--service", "--stream", "--force", "--dry-run", "--answers"}),
        valued_flags={
            "--model": re.compile(r"general|legal"),
            "--repeat": re.compile(r"[0-9]{1,3}"),
            "--concurrent": re.compile(r"[0-9]{1,3}"),
            "--case": re.compile(r"[A-Za-z0-9_.-]{1,128}"),
            "--over": SLUG_RE,
        },
        repeatable_flags=frozenset({"--case"}), passes_stdin=True,
    ),
    "sample-build": Verb(
        switches=frozenset({"--promote"}),
        valued_flags={"--lockfile": re.compile(r"^corpus-(\d{4}-\d{2}-\d{2})$"), "--over": SLUG_RE},
    ),
    "program": Verb(
        passes_stdin=True,
        positionals=(re.compile(r"open-webui|gideon-api|gideon-worker|gideon-parse-1|gideon-parse-2|postgres"),),
    ),
}


def _arguments(spec: Verb, words: Sequence[str]) -> tuple[list[str], bool] | None:
    arguments: list[str] = []
    seen: set[str] = set()
    passes_stdin = spec.passes_stdin
    positional = 0
    remaining = iter(words)
    for word in remaining:
        if "/" in word or (word in seen and word not in spec.repeatable_flags):
            return None
        seen.add(word)
        if word in spec.switches:
            arguments.append(word)
        elif word in spec.valued_flags:
            value = next(remaining, "")
            if not value or value.startswith("-") or "/" in value or spec.valued_flags[word].fullmatch(value) is None:
                return None
            if word == "--over" and value in {".", "..", PUSH_TREE_NAME}:
                return None
            arguments.extend((word, value))
        elif word in spec.stdin_flags and not passes_stdin:
            passes_stdin = True
            arguments.extend((word, "-"))
        elif (not word.startswith("-") and positional < len(spec.positionals)
              and spec.positionals[positional].fullmatch(word) is not None):
            arguments.append(word)
            positional += 1
        else:
            return None
    if positional != len(spec.positionals):
        return None
    if spec.passes_stdin:
        arguments.append("-")
    return arguments, passes_stdin


@dataclass(frozen=True, slots=True)
class Caller:
    uid: int
    gid: int
    name: str
    home: Path


_ROOT: Final = Caller(0, 0, "root", Path("/root"))


@dataclass(frozen=True, slots=True)
class Source:
    kind: Literal["worktree", "tag"]
    name: str
    root: Path


class Refusal(Exception):
    def __init__(self, problem: str, fix: str, code: int = 2):
        super().__init__(problem)
        self.problem = problem
        self.fix = fix
        self.code = code


class LockHeld(Refusal):
    """Another sibling wrapper holds the lock."""


def _caller(
    *, root: Caller, geteuid: Callable[[], int], environ: Mapping[str, str],
    getpwuid: Callable[[int], pwd.struct_passwd], fix: str,
) -> Caller:
    if geteuid() != root.uid:
        raise Refusal("caller is not root.", fix)
    value = environ.get("SUDO_UID", "")
    try:
        if not value.isascii() or not value.isdecimal():
            raise ValueError
        uid = int(value)
        if uid == 0:
            raise ValueError
        account = getpwuid(uid)
        if account.pw_uid != uid:
            raise ValueError
    except (ValueError, KeyError, OverflowError) as exc:
        raise Refusal("caller has no resolvable non-root sudo account.", fix) from exc
    return Caller(account.pw_uid, account.pw_gid, account.pw_name, Path(account.pw_dir))


def _normal_path(word: str, *, fix: str = _PATH_FIX) -> Path:
    path = Path(word)
    if (path.anchor != "/" or str(path) != word or os.path.normpath(word) != word
            or any(character in word for character in "\r\n\0")):
        raise Refusal("path must be absolute and already normal.", fix)
    return path


def _root_only(info: os.stat_result) -> bool:
    return not info.st_mode & 0o022


def _private_writer(
    caller: Caller, *, getgrgid: Callable[[int], grp.struct_group],
    getpwall: Callable[[], list[pwd.struct_passwd]],
) -> Callable[[os.stat_result], bool]:
    """Admit a group write only through a group no account but the caller belongs to."""

    def check(info: os.stat_result) -> bool:
        if info.st_mode & 0o002:
            return False
        if not info.st_mode & 0o020:
            return True
        if info.st_gid != caller.gid:
            return False
        try:
            members = set(getgrgid(info.st_gid).gr_mem)
            members.update(entry.pw_name for entry in getpwall() if entry.pw_gid == info.st_gid)
        except (KeyError, OverflowError):
            return False
        return members <= {caller.name}

    return check


@contextmanager
def _walk(
    path: Path, *, start: Path, owners: tuple[int, ...], closed: Callable[[os.stat_result], bool],
    fix: str = _PATH_FIX,
) -> Iterator[int]:
    """Open every component from start and keep the final directory pinned."""

    try:
        parts = path.relative_to(start).parts
        fd = os.open(start, _DIRECTORY_FLAGS)
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot open directory {str(path)!r}.", fix) from exc
    try:
        for part in (*parts, None):
            info = os.fstat(fd)
            if info.st_uid not in owners or not closed(info):
                raise Refusal(f"unsafe ownership or permissions on the path to {str(path)!r}.", fix)
            if part is not None:
                try:
                    child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                except OSError as exc:
                    raise Refusal(f"cannot open directory {str(path)!r} without following links.", fix) from exc
                os.close(fd)
                fd = child
        yield fd
    finally:
        os.close(fd)


def _git(
    words: Sequence[str], *, fd: int, owner: Caller, root: Caller, git: Path,
    run: Callable[..., subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]],
    output: BinaryIO | None = None, index: Path | None = None, failure: Refusal | None = None,
    file_limit: int | None = None,
) -> str:
    env = dict(CHILD_ENV, HOME=str(owner.home))
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    # cwd is the directory just checked, even if its name is replaced.
    identity = {}
    if owner != root:
        identity = {"user": owner.uid, "group": owner.gid, "extra_groups": ()}
        env["GIT_CONFIG_NOSYSTEM"] = "1"
    else:
        # Only this lock's holder writes in a repository root owns here.
        env.update(NO_AUTO_MAINTENANCE)
    streams = {"capture_output": True} if output is None else {"stdout": output, "stderr": subprocess.PIPE}
    # Index paths are NUL-delimited filesystem bytes; text mode would translate
    # carriage returns in a tracked filename.
    decoding = {"text": True, "encoding": "utf-8", "errors": "surrogateescape"} if index is None else {}
    limits = {} if file_limit is None else {"preexec_fn": _file_limit(file_limit)}
    try:
        result = run([str(git), *words], cwd=f"/proc/self/fd/{fd}", pass_fds=(fd,), env=env,
                     stdin=subprocess.DEVNULL, check=False, **decoding, **streams, **identity, **limits)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise Refusal("cannot run git.", "Repair Git access for the checkout owner.", 1) from exc
    if result.returncode != 0:
        if failure is not None:
            raise failure
        raise Refusal("git could not read the checkout.", "Repair Git access and worktree registration in the calling account's repository.")
    return os.fsdecode(result.stdout) if isinstance(result.stdout, bytes) else result.stdout or ""


def _file_limit(limit: int) -> Callable[[], None]:
    """Bound every file a child writes, so a refused tag cannot fill the state home's disk."""

    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    return apply


@contextmanager
def _primary(
    primary: Path, *, caller: Caller, root: Caller, walk_root: Path,
    closed: Callable[[os.stat_result], bool],
) -> Iterator[int]:
    with _walk(primary, start=walk_root, owners=(root.uid, caller.uid), closed=closed) as fd:
        if os.fstat(fd).st_uid != caller.uid:
            raise Refusal("primary is not owned by the calling account.", _PATH_FIX)
        yield fd


@contextmanager
def _worktree(
    path: Path, *, caller: Caller, root: Caller, walk_root: Path,
    git: Path, closed: Callable[[os.stat_result], bool], run: Callable[..., subprocess.CompletedProcess[str]],
) -> Iterator[tuple[str, int]]:
    slug = path.name
    if slug == PUSH_TREE_NAME:
        raise Refusal("worktree slug is reserved for the push smoke.", _PATH_FIX)
    primary = path.parent.parent.parent
    if path.parent != primary / WORKTREES or not SLUG_RE.fullmatch(slug) or slug in {".", ".."}:
        raise Refusal("path is outside the primary's worktrees or has an invalid slug.", _PATH_FIX)
    with (
        _primary(primary, caller=caller, root=root, walk_root=walk_root, closed=closed) as primary_fd,
        _walk(path, start=walk_root, owners=(root.uid, caller.uid), closed=closed) as fd,
    ):
        if os.fstat(fd).st_uid != caller.uid:
            raise Refusal("worktree is not owned by the calling account.", _PATH_FIX)
        listing = _git(("worktree", "list", "--porcelain", "-z"), fd=primary_fd, owner=caller,
                       root=root, git=git, run=run)
        registered = set(listing.split("\0"))
        if f"worktree {primary}" not in registered:
            raise Refusal("path prefix is not a registered repository.", _PATH_FIX)
        if f"worktree {path}" not in registered:
            raise Refusal("worktree is not registered in the primary.", _PATH_FIX)
        yield slug, fd


@contextmanager
def _push_checkout(
    path: Path, *, caller: Caller, root: Caller, walk_root: Path,
    closed: Callable[[os.stat_result], bool],
) -> Iterator[int]:
    path = _normal_path(str(path), fix=_PUSH_FIX)
    with _walk(path, start=walk_root, owners=(root.uid, caller.uid), closed=closed, fix=_PUSH_FIX) as fd:
        if os.fstat(fd).st_uid != caller.uid:
            raise Refusal("runner checkout is not owned by the calling account.", _PUSH_FIX)
        yield fd


def _owned_entry(info: os.stat_result, relative: Path, uid: int, *, directory: bool) -> None:
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if info.st_uid != uid or not expected(info.st_mode):
        raise Refusal(f"unsafe tree entry {str(relative)!r}.", _TREE_FIX)


@contextmanager
def _entry(fd: int, name: str, relative: Path, uid: int, *, directory: bool) -> Iterator[int]:
    try:
        _owned_entry(os.stat(name, dir_fd=fd, follow_symlinks=False), relative, uid, directory=directory)
        opened = os.open(name, _DIRECTORY_FLAGS if directory else _FILE_FLAGS, dir_fd=fd)
    except OSError as exc:
        raise Refusal(f"cannot open listed entry {str(relative)!r}.", _TREE_FIX) from exc
    try:
        _owned_entry(os.fstat(opened), relative, uid, directory=directory)
        yield opened
    finally:
        os.close(opened)


def _check_directory(path: Path, mode: int, root: Caller) -> None:
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (root.uid, root.gid, mode)):
        raise Refusal(f"unsafe state directory {str(path)!r}.", _STATE_FIX, 1)


def _mkdir(path: Path, mode: int, root: Caller, *, exist_ok: bool = False) -> bool:
    created = False
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        if not exist_ok:
            raise
    else:
        created = True
        os.chown(path, root.uid, root.gid)
        path.chmod(mode)
    _check_directory(path, mode, root)
    return created


@contextmanager
def _state_lock(*, state_home: Path, root: Caller, walk_root: Path) -> Iterator[None]:
    # Only root can replace a path in the state home.
    try:
        with _walk(state_home.parent, start=walk_root, owners=(root.uid,), closed=_root_only):
            pass
    except Refusal as exc:
        raise Refusal("unsafe state home parent.", _STATE_FIX, 1) from exc
    _mkdir(state_home, 0o755, root, exist_ok=True)
    path = state_home / LOCK_PATH.name
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode)
                or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (root.uid, root.gid, 0o600)):
            raise Refusal("unsafe state lock file.", _STATE_FIX, 1)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockHeld("another sibling wrapper holds the lock.", "Wait for it to finish, then retry.", 1) from exc
        yield
    finally:
        # Leave the file in place so every contender locks the same inode.
        os.close(fd)


class _Copy:
    """Count and hash entries as their bytes are transferred to staging."""

    def __init__(self, destination: Path, *, caller: Caller, root: Caller, max_entries: int, max_bytes: int):
        self.destination = destination
        self.caller = caller
        self.root = root
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.entries = 0
        self.bytes = 0
        self.hashes: dict[str, bytes] = {}

    def _count(self) -> None:
        self.entries += 1
        if self.entries > self.max_entries:
            raise Refusal("tree exceeds the entry ceiling.", "Reduce the number of entries in the listed inputs.")

    def _directory(self, path: Path) -> None:
        _mkdir(self.destination / path, 0o755, self.root, exist_ok=True)
        self.hashes[path.as_posix()] = b"D"

    def _file(self, fd: int, name: str, path: Path) -> None:
        with _entry(fd, name, path, self.caller.uid, directory=False) as opened:
            digest = hashlib.sha256()
            with (self.destination / path).open("xb") as output:
                os.fchown(output.fileno(), self.root.uid, self.root.gid)
                os.fchmod(output.fileno(), 0o644)
                while True:
                    try:
                        block = os.read(opened, min(65536, self.max_bytes - self.bytes + 1))
                    except OSError as exc:
                        raise Refusal(f"cannot read tree entry {str(path)!r}.", _TREE_FIX) from exc
                    if not block:
                        break
                    self.bytes += len(block)
                    if self.bytes > self.max_bytes:
                        raise Refusal("tree exceeds the byte ceiling.", "Reduce the size of the listed inputs.")
                    output.write(block)
                    digest.update(block)
            self.hashes[path.as_posix()] = b"F" + digest.digest()

    def _tree(self, fd: int, path: Path) -> None:
        self._directory(path)
        names = []
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    self._count()
                    names.append(entry.name)
        except OSError as exc:
            raise Refusal(f"cannot list tree entry {str(path)!r}.", _TREE_FIX) from exc
        for name in sorted(names):
            relative = path / name
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError as exc:
                raise Refusal(f"cannot inspect tree entry {str(relative)!r}.", _TREE_FIX) from exc
            directory = stat.S_ISDIR(info.st_mode)
            _owned_entry(info, relative, self.caller.uid, directory=directory)
            if directory:
                if name != "__pycache__":
                    with _entry(fd, name, relative, self.caller.uid, directory=True) as opened:
                        self._tree(opened, relative)
            elif relative.suffix not in {".pyc", ".pyo"}:
                self._file(fd, name, relative)

    def _listed(self, fd: int, path: Path, *, directory: bool) -> None:
        with ExitStack() as stack:
            parent = Path(".")
            for part in path.parts[:-1]:
                parent /= part
                self._count()
                fd = stack.enter_context(_entry(fd, part, parent, self.caller.uid, directory=True))
                self._directory(parent)
            self._count()
            if directory:
                with _entry(fd, path.name, path, self.caller.uid, directory=True) as tree:
                    self._tree(tree, path)
            else:
                self._file(fd, path.name, path)

    def read(self, fd: int, name: str) -> None:
        if name not in FILES and name not in TREES:
            raise Refusal("entry is outside the named list.", _TREE_FIX)
        self._listed(fd, Path(name), directory=name in TREES)

    def digest(self) -> str:
        digest = hashlib.sha256()
        for name, content in sorted(self.hashes.items()):
            digest.update(os.fsencode(name) + b"\0" + content)
        return digest.hexdigest()


@contextmanager
def _staging(*, state_home: Path, root: Caller) -> Iterator[tuple[Path, list[Path]]]:
    """Keep each intake private and remove new empty directories on refusal."""

    staging = state_home / STAGING_HOME.name
    created = []
    complete = False
    try:
        if _mkdir(staging, 0o700, root, exist_ok=True):
            created.append(staging)
        with tempfile.TemporaryDirectory(dir=staging) as temporary:
            os.chown(temporary, root.uid, root.gid)
            os.chmod(temporary, 0o700)
            yield Path(temporary), created
        complete = True
    finally:
        if not complete:
            for directory in reversed(created):
                try:
                    directory.rmdir()
                except OSError as exc:
                    if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                        raise


def _destination(
    home: Path, name: str, revision: str, *, state_home: Path, root: Caller, created: list[Path],
) -> Path:
    for directory in (state_home / TREES_HOME.name, state_home / TAGS_HOME.name):
        if _mkdir(directory, 0o700, root, exist_ok=True):
            created.append(directory)
    parent = state_home / home.name / name
    if _mkdir(parent, 0o755, root, exist_ok=True):
        created.append(parent)
    return parent / revision


def _copy_worktree(
    slug: str, fd: int, *, state_home: Path, caller: Caller, root: Caller,
    max_entries: int, max_bytes: int,
) -> Source:
    with _staging(state_home=state_home, root=root) as (temporary, created):
        candidate = temporary / "tree"
        _mkdir(candidate, 0o755, root)
        copy = _Copy(candidate, caller=caller, root=root, max_entries=max_entries, max_bytes=max_bytes)
        for name in sorted((*FILES, *TREES)):
            copy.read(fd, name)
        destination = _destination(TREES_HOME, slug, copy.digest(), state_home=state_home, root=root, created=created)
        try:
            _check_directory(destination, 0o755, root)
        except FileNotFoundError:
            try:
                candidate.rename(destination)
            except OSError as exc:
                if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                    raise
                _check_directory(destination, 0o755, root)
        return Source("worktree", slug, destination)


def _verify_tag(
    tag: str, ref: str, *, fd: int, signers: Path, root: Caller, git: Path,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    kind = _git(("cat-file", "-t", ref), fd=fd, owner=root, root=root, git=git, run=run,
                failure=Refusal("cannot read the release tag object.", _TAG_FIX))
    if kind.strip() != "tag":
        raise Refusal("release tag is not an annotated tag.", _TAG_FIX)
    contents = _git(("for-each-ref", "--format=%(tag)%00%(contents:signature)", ref),
                    fd=fd, owner=root, root=root, git=git, run=run,
                    failure=Refusal("cannot read the annotated release tag.", _TAG_FIX))
    name, separator, signature = contents.partition("\0")
    if not separator or name != tag:
        raise Refusal("the annotated tag name differs from the requested tag.", _TAG_FIX)
    # The signers file authorizes SSH keys. Select that signature format before
    # asking Git to verify, so a key in root's other trust stores cannot suffice.
    if not signature.startswith("-----BEGIN SSH SIGNATURE-----\n"):
        raise Refusal("the release tag has no SSH signature.", _TAG_FIX)
    _git(("-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", tag),
         fd=fd, owner=root, root=root, git=git, run=run,
         failure=Refusal("the release tag signature could not be verified.", _TAG_FIX))
    commit = _git(("rev-parse", "--verify", f"{ref}^{{commit}}"), fd=fd, owner=root, root=root, git=git, run=run,
                  failure=Refusal("the release tag does not name a commit.", _TAG_FIX)).strip()
    if not COMMIT_RE.fullmatch(commit):
        raise Refusal("the release tag does not name a commit.", _TAG_FIX)
    return commit


def _tag_files(
    commit: str, *, fd: int, index: Path, root: Caller, git: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], entrypoint: Path = _CISTACK_ENTRY,
) -> set[Path]:
    failure = Refusal("cannot read the release tag's index.", _TAG_TREE_FIX)
    _git(("read-tree", commit), fd=fd, owner=root, root=root, git=git, run=run, index=index, failure=failure)
    listing = _git(("ls-files", "--stage", "-z"), fd=fd, owner=root, root=root, git=git, run=run,
                   index=index, failure=failure)
    if listing and not listing.endswith("\0"):
        raise failure
    files = set()
    for entry in listing.split("\0")[:-1]:
        metadata, separator, name = entry.partition("\t")
        fields = metadata.split()
        path = Path(name)
        if (not separator or len(fields) != 3 or fields[0] not in {"100644", "100755"} or fields[2] != "0"
                or not COMMIT_RE.fullmatch(fields[1]) or not path.parts or path.is_absolute()
                or path.as_posix() != name or ".." in path.parts or ".git" in path.parts
                or path.parts[0] == MARKER):
            raise Refusal("release tag tracks an unsafe entry or the reserved marker.", _TAG_TREE_FIX)
        files.add(path)
    if entrypoint not in files:
        module = ".".join(entrypoint.parent.parts)
        raise Refusal(f"release tag lacks the {module} entrypoint.", _TAG_TREE_FIX)
    return files


def _tag_tree(tree: Path, files: set[Path], *, root: Caller, normalize: bool) -> None:
    """Hold the export to the tracked paths and root's ownership rules."""

    expected = {Path("."): 0o755}
    for file in files:
        expected[file] = 0o644
        expected.update((parent, 0o755) for parent in file.parents)
    pending = [tree]
    seen = set()
    fix = _TAG_TREE_FIX if normalize else _TAG_COPY_FIX
    while pending:
        path = pending.pop()
        relative = path.relative_to(tree)
        info = path.lstat()
        mode = expected.get(relative)
        directory = stat.S_ISDIR(info.st_mode)
        if (mode is None or (directory and mode != 0o755)
                or (not directory and (not stat.S_ISREG(info.st_mode) or mode != 0o644))):
            raise Refusal("tag tree holds an unsafe or untracked entry.", fix)
        if normalize:
            os.chown(path, root.uid, root.gid)
            path.chmod(mode)
        elif (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (root.uid, root.gid, mode):
            raise Refusal("tag tree has unsafe ownership or modes.", fix)
        seen.add(relative)
        if directory:
            pending.extend(path.iterdir())
    if seen != expected.keys():
        raise Refusal("tag tree is missing a tracked entry.", fix)


@contextmanager
def _intake_tag(
    tag: str, primary_fd: int, *, state_home: Path, release_copy: Path, caller: Caller, root: Caller,
    git: Path, run: Callable[..., subprocess.CompletedProcess[str]], max_bundle_bytes: int,
) -> Iterator[tuple[Path, int, str, list[Path]]]:
    signers = release_copy / RELEASE_SIGNERS
    if not signers.is_file():
        raise Refusal("the installed release signers file is missing.", _RELEASE_FIX)
    ref = f"refs/tags/{tag}"
    with _staging(state_home=state_home, root=root) as (temporary, created), ExitStack() as fds:
        bundle = temporary / "bundle"
        with bundle.open("xb") as output:
            os.fchown(output.fileno(), root.uid, root.gid)
            os.fchmod(output.fileno(), 0o600)
            _git(("bundle", "create", "-", ref), fd=primary_fd, owner=caller, root=root, git=git, run=run,
                 output=output, file_limit=max_bundle_bytes,
                 failure=Refusal("cannot bundle the requested release tag within the bundle ceiling.", _TAG_FIX))

        stage_fd = os.open(temporary, _DIRECTORY_FLAGS)
        fds.callback(os.close, stage_fd)
        heads = _git(("bundle", "list-heads", str(bundle)), fd=stage_fd, owner=root, root=root, git=git, run=run,
                     failure=Refusal("cannot read the release tag bundle.", _TAG_FIX)).split()
        if len(heads) != 2 or heads[1] != ref or not COMMIT_RE.fullmatch(heads[0]):
            raise Refusal("release tag bundle does not name exactly the requested ref.", _TAG_FIX)
        object_format = "sha1" if len(heads[0]) == 40 else "sha256"
        repository = temporary / "repository"
        _git(("init", "--bare", f"--object-format={object_format}", "--template=", str(repository)),
             fd=stage_fd, owner=root, root=root, git=git, run=run,
             failure=Refusal("cannot create the private tag repository.", _STATE_FIX, 1))
        repo_fd = os.open(repository, _DIRECTORY_FLAGS)
        fds.callback(os.close, repo_fd)
        # One kept pack, never loose objects, so the file ceiling bounds the whole fetch.
        _git(("-c", "transfer.fsckObjects=true", "-c", "fetch.unpackLimit=1", "-c", "transfer.unpackLimit=1",
              "fetch", "--no-tags", "--no-recurse-submodules", str(bundle), f"{ref}:{ref}"),
             fd=repo_fd, owner=root, root=root, git=git, run=run, file_limit=max_bundle_bytes,
             failure=Refusal("cannot fetch the release tag from its bundle.", _TAG_FIX))
        commit = _verify_tag(tag, ref, fd=repo_fd, signers=signers, root=root, git=git, run=run)
        yield temporary, repo_fd, commit, created


def _copy_tag(
    tag: str, primary_fd: int, *, state_home: Path, release_copy: Path, caller: Caller, root: Caller,
    git: Path, run: Callable[..., subprocess.CompletedProcess[str]], max_bundle_bytes: int,
) -> Source:
    with _intake_tag(tag, primary_fd, state_home=state_home, release_copy=release_copy, caller=caller,
                     root=root, git=git, run=run, max_bundle_bytes=max_bundle_bytes) as (
        temporary, repo_fd, commit, created,
    ):
        index = temporary / "index"
        files = _tag_files(commit, fd=repo_fd, index=index, root=root, git=git, run=run)
        destination = _destination(TAGS_HOME, tag, commit, state_home=state_home, root=root, created=created)
        marker = f"{tag}\n{commit}\n"
        try:
            destination.lstat()
        except FileNotFoundError:
            candidate = temporary / "tree"
            _mkdir(candidate, 0o755, root)
            _git((f"--work-tree={candidate}", "checkout-index", "--all", f"--prefix={candidate}/"),
                 fd=repo_fd, owner=root, root=root, git=git, run=run, index=index,
                 failure=Refusal("cannot write the release tag's tree.", _STATE_FIX, 1))
            _tag_tree(candidate, files, root=root, normalize=True)
            with (candidate / MARKER).open("x", encoding="utf-8") as stream:
                os.fchown(stream.fileno(), root.uid, root.gid)
                os.fchmod(stream.fileno(), 0o644)
                stream.write(marker)
            candidate.rename(destination)
        else:
            _tag_tree(destination, files | {Path(MARKER)}, root=root, normalize=False)
            try:
                matches = (destination / MARKER).read_text(encoding="utf-8") == marker
            except (OSError, UnicodeError):
                matches = False
            if not matches:
                raise Refusal("the tag tree has an invalid release marker.", _TAG_COPY_FIX)
        return Source("tag", tag, destination)


@contextmanager
def _interrupts() -> Iterator[None]:
    """Let a termination unwind the locked work."""

    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _child(
    verb: str, words: Sequence[str], *, checkout: Path, python: Path,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> int:
    try:
        result = run([str(python), "-B", "-s", "-m", "tools.cistack", verb, *words],
                     cwd=checkout, env=dict(CHILD_ENV), stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("cannot run tools.cistack.", _RELEASE_FIX, 1) from exc
    return result.returncode


@contextmanager
def _bounded_stdin(stdin: BinaryIO | None) -> Iterator[BinaryIO]:
    source = sys.stdin.buffer if stdin is None else stdin
    with tempfile.TemporaryFile(dir="/tmp") as output:
        remaining = MAX_STDIN_BYTES
        while True:
            try:
                block = source.read(min(65536, remaining + 1))
            except (OSError, ValueError) as exc:
                raise Refusal("cannot read standard input.", "Supply a readable file on standard input.") from exc
            if not block:
                break
            remaining -= len(block)
            if remaining < 0:
                raise Refusal("standard input exceeds the byte bound.", f"Supply at most {MAX_STDIN_BYTES} bytes.")
            output.write(block)
        output.seek(0)
        yield output


@contextmanager
def _stops() -> Iterator[Callable[[], int | None]]:
    """Remember the first stop, including one arriving while the child starts."""

    received: int | None = None

    def stop(signum: int, frame: object) -> None:
        nonlocal received
        if received is None:
            received = signal.SIGTERM if signum == signal.SIGHUP else signum

    previous = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        yield lambda: received
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def _adopt_orphans() -> Iterator[None]:
    """Reap the group's orphaned descendants even if the host's init is slow."""

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    zero = ctypes.c_ulong(0)

    def subreaper(value: int) -> int:
        # Linux PR_SET_CHILD_SUBREAPER; prctl is variadic over unsigned longs.
        return int(prctl(ctypes.c_int(36), ctypes.c_ulong(value), zero, zero, zero))

    previous = ctypes.c_int()
    # Linux PR_GET_CHILD_SUBREAPER.
    if prctl(ctypes.c_int(37), ctypes.byref(previous), zero, zero, zero) != 0 or subreaper(1) != 0:
        raise Refusal("cannot adopt the harness's orphaned children.", "Repair kernel access to prctl, then retry.", 1)
    try:
        yield
    finally:
        if subreaper(previous.value) != 0:
            raise Refusal("cannot restore the child subreaper setting.", "Repair kernel access to prctl, then retry.", 1)


def _group_signal(group: int, signum: int) -> bool:
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        return False
    return True


def _reap_group(group: int) -> None:
    # The leader has already been reaped by Popen. Collect adopted children
    # in this group alone, leaving other subprocesses' statuses to their owners.
    while True:
        try:
            pid, _ = os.waitpid(-group, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _harness_child(
    verb: str, words: Sequence[str], *, checkout: Path, python: Path,
    stdin: BinaryIO | int, stopped: Callable[[], int | None],
    popen: Callable[..., subprocess.Popen[bytes]],
) -> int:
    env = dict(CHILD_ENV, PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", GIDEON_SESSION_WRAPPER="1")
    with _adopt_orphans():
        try:
            child = popen([str(python), "-B", "-s", "-m", "tools.cistack", verb, *words],
                          cwd=checkout, env=env, stdin=stdin, start_new_session=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refusal("cannot run tools.cistack.", _RELEASE_FIX, 1) from exc
        forwarded = False
        deadline = None
        while True:
            received = stopped()
            if received is not None and not forwarded:
                _group_signal(child.pid, received)
                forwarded = True
                deadline = time.monotonic() + STOP_SECONDS
            code = child.poll()
            if code is not None:
                _reap_group(child.pid)
                if not _group_signal(child.pid, 0):
                    if forwarded or stopped() is not None:
                        raise KeyboardInterrupt
                    return code
            if deadline is not None and time.monotonic() >= deadline:
                _group_signal(child.pid, signal.SIGKILL)
                deadline = None
            time.sleep(0.05)


def _document(compose: Path) -> str:
    fix = "Restore read access to the sibling's rendered document, then retry."
    try:
        fd = os.open(compose, _FILE_FLAGS)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise Refusal("cannot read the sibling's rendered document.", fix, 1) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        with os.fdopen(fd, encoding="utf-8", closefd=False) as stream:
            text = stream.read()
            if not text.strip():
                raise ValueError
            return text
    except (OSError, ValueError) as exc:
        raise Refusal("cannot read the sibling's rendered document.", fix, 1) from exc
    finally:
        os.close(fd)


def _docker_read(
    words: Sequence[str], *, docker: Path, state_home: Path, run: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    try:
        result = run([str(docker), *words], cwd=state_home, env=dict(CHILD_ENV),
                     stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise Refusal("cannot run Docker to read the sibling's containers.", _DOCKER_FIX, 1) from exc
    if result.returncode != 0:
        raise Refusal("cannot read the sibling's containers from Docker.", _DOCKER_FIX, 1)
    return result.stdout


def _container_mounts(
    *, docker: Path, state_home: Path, run: Callable[..., subprocess.CompletedProcess[str]],
) -> set[Path]:
    ids = _docker_read(("ps", "--all", "--quiet", "--no-trunc", "--filter", f"label=com.docker.compose.project={CI_PROJECT}"),
                       docker=docker, state_home=state_home, run=run).split()
    if not ids:
        return set()
    if any(re.fullmatch(r"[0-9a-f]{64}", container) is None for container in ids):
        raise Refusal("Docker returned an unreadable container listing.", _DOCKER_FIX, 1)
    rows = _docker_read(("container", "inspect", "--format", "{{json .Mounts}}", *ids),
                        docker=docker, state_home=state_home, run=run).splitlines()
    if len(rows) != len(ids):
        raise Refusal("Docker returned an incomplete mount listing.", _DOCKER_FIX, 1)
    mounts = set()
    try:
        for row in rows:
            entries = json.loads(row)
            if not isinstance(entries, list):
                raise ValueError
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("Source"), str):
                    raise ValueError
                source = entry["Source"]
                if source:
                    path = Path(source)
                    if not path.is_absolute():
                        raise ValueError
                    mounts.add(path)
    except ValueError as exc:
        raise Refusal("Docker returned an unreadable mount listing.", _DOCKER_FIX, 1) from exc
    return mounts


def _prune(
    *, state_home: Path, compose: Path, docker: Path, root: Caller,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Keep every copy named by either reading, then remove obsolete copies."""

    document = _document(compose)
    mounts = _container_mounts(docker=docker, state_home=state_home, run=run)
    parents = []
    copies = []
    for home in (state_home / TREES_HOME.name, state_home / TAGS_HOME.name):
        try:
            _check_directory(home, 0o700, root)
        except FileNotFoundError:
            continue
        for parent in sorted(home.iterdir()):
            _check_directory(parent, 0o755, root)
            parents.append(parent)
            for path in sorted(parent.iterdir()):
                _check_directory(path, 0o755, root)
                copies.append(path)

    for path in copies:
        # Render's string scalars are JSON-quoted. Match a complete directory
        # name, including when the document names a file or directory beneath it.
        name = re.escape(json.dumps(str(path), ensure_ascii=False)[1:-1])
        if re.search(rf"(?<![\w/.-]){name}(?=$|[/:\s\"'])", document):
            continue
        if any(mount.is_relative_to(path) or path.is_relative_to(mount) for mount in mounts):
            continue
        shutil.rmtree(path)
    for parent in parents:
        if not any(parent.iterdir()):
            parent.rmdir()


def main(
    verb: str, words: Sequence[str], *, push_checkout: Path | None = None, release_copy: Path = RELEASE_COPY,
    state_home: Path = STATE_HOME, walk_root: Path = Path("/"),
    compose: Path = CI_COMPOSE, git: Path = Path("/usr/bin/git"), python: Path = Path("/usr/bin/python3"),
    docker: Path = Path("/usr/bin/docker"),
    root: Caller = _ROOT, geteuid: Callable[[], int] = os.geteuid,
    environ: Mapping[str, str] = os.environ, getpwuid: Callable[[int], pwd.struct_passwd] = pwd.getpwuid,
    getgrgid: Callable[[int], grp.struct_group] = grp.getgrgid,
    getpwall: Callable[[], list[pwd.struct_passwd]] = pwd.getpwall,
    getcwd: Callable[[], str] = os.getcwd,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    stdin: BinaryIO | None = None, popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_BYTES, max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    after_check: Callable[[], None] | None = None,
) -> int:
    """Run the bound verb, with fixed defaults for all host access."""

    spec = VERBS.get(verb)
    bound = verb in {"up", "smoke", "down"} or spec is not None
    wrapper = f"gideon-dev-ci-{verb}" if bound else "siblingtree"
    usage = " [--wipe]" if verb == "down" else " (--worktree PATH | --tag TAG)"
    if spec is not None:
        usage += "".join(f" [{flag} <value>]{'...' if flag in spec.repeatable_flags else ''}"
                         for flag in spec.valued_flags)
        usage += "".join(f" [{flag}]" for flag in sorted(spec.switches | spec.stdin_flags))
        usage += "".join(f" ({pattern.pattern})" for pattern in spec.positionals)
    fix = f"Run sudo {WRAPPER_HOME / (wrapper if bound else 'gideon-dev-ci-up')}{usage}."
    if push_checkout is not None:
        wrapper = "gideon-ci-smoke"
        fix = f"Run sudo {WRAPPER_HOME / wrapper} without arguments."
    try:
        arguments: list[str] = []
        passes_stdin = False
        if push_checkout is not None:
            valid = verb == "smoke" and not words
        elif verb == "down":
            valid = tuple(words) in ((), ("--wipe",))
        else:
            valid = (bound and len(words) >= 2 and (spec is not None or len(words) == 2)
                     and (words[0] == "--worktree" or (words[0] == "--tag" and TAG_RE.fullmatch(words[1]) is not None)))
        if not valid:
            raise Refusal("arguments are outside the permitted grammar.", fix)
        if spec is not None:
            parsed = _arguments(spec, words[2:])
            if parsed is None:
                raise Refusal("arguments are outside the permitted grammar.", fix)
            arguments, passes_stdin = parsed
        caller = _caller(root=root, geteuid=geteuid, environ=environ, getpwuid=getpwuid, fix=fix)
        if not (release_copy / _CISTACK_ENTRY).is_file():
            raise Refusal("the release copy is unavailable.", _RELEASE_FIX)
        with ExitStack() as stack:
            child_stdin = stack.enter_context(_bounded_stdin(stdin)) if passes_stdin else subprocess.DEVNULL
            checked = None
            primary_fd = None
            if verb != "down":
                closed = _private_writer(caller, getgrgid=getgrgid, getpwall=getpwall)
                if push_checkout is not None:
                    checked = (PUSH_TREE_NAME, stack.enter_context(_push_checkout(
                        push_checkout, caller=caller, root=root, walk_root=walk_root, closed=closed,
                    )))
                elif words[0] == "--worktree":
                    checked = stack.enter_context(_worktree(
                        _normal_path(words[1]), caller=caller, root=root,
                        walk_root=walk_root, git=git, closed=closed, run=run,
                    ))
                else:
                    try:
                        primary = _normal_path(getcwd())
                    except OSError as exc:
                        raise Refusal("cannot read the caller's working directory.", _PATH_FIX) from exc
                    primary_fd = stack.enter_context(_primary(
                        primary, caller=caller, root=root, walk_root=walk_root, closed=closed,
                    ))
            stopped = stack.enter_context(_stops()) if spec is not None else None
            if stopped is None:
                stack.enter_context(_interrupts())
            try:
                stack.enter_context(_state_lock(state_home=state_home, root=root, walk_root=walk_root))
            except LockHeld:
                if push_checkout is None:
                    raise
                print(f"preconditions: ok — {push_checkout} checked; the release copy present")
                print(f"skipped: ok — {_SKIP_DETAIL}")
                return 0
            child_words = words
            checkout = release_copy
            source = None
            if checked is not None:
                slug, fd = checked
                if after_check is not None:
                    after_check()
                source = _copy_worktree(slug, fd, state_home=state_home, caller=caller, root=root,
                                        max_entries=max_entries, max_bytes=max_bytes)
            elif primary_fd is not None:
                source = _copy_tag(words[1], primary_fd, state_home=state_home, release_copy=release_copy,
                                   caller=caller, root=root, git=git, run=run, max_bundle_bytes=max_bundle_bytes)
            if source is not None:
                child_words = ("--checkout", str(source.root), *arguments)
                if source.kind == "tag":
                    checkout = source.root
            if verb == "program" and not (checkout / _CISTACK_PROGRAM).is_file():
                program_fix = ("Use a signed release tag that carries the program verb."
                               if source is not None and source.kind == "tag"
                               else "Upgrade to a release that carries the program verb.")
                raise Refusal("the selected release lacks the program verb.", program_fix, 1)
            if stopped is None:
                code = _child(verb, child_words, checkout=checkout, python=python, run=run)
            else:
                if stopped() is not None:
                    raise KeyboardInterrupt
                code = _harness_child(verb, child_words, checkout=checkout, python=python,
                                      stdin=child_stdin, stopped=stopped, popen=popen)
                if stopped() is not None:
                    raise KeyboardInterrupt
            if code == 0:
                try:
                    _prune(state_home=state_home, compose=compose, docker=docker, root=root, run=run)
                except Refusal as exc:
                    # The child's work stands; an unread prune only leaves copies for the next one.
                    print(f"{wrapper}: kept every copy: {exc.problem} Fix: {exc.fix}", file=sys.stderr)
            return code
    except Refusal as exc:
        print(f"{wrapper}: {exc.problem} Fix: {exc.fix}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        print(f"{wrapper}: interrupted. Fix: Retry the wrapper.", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, RecursionError):
        print(f"{wrapper}: cannot complete the sibling command. Fix: Repair access to the state home and retry.", file=sys.stderr)
        return 1


if __name__ == "__main__" and Path(__file__).name == "siblingtree.py":
    raise SystemExit(main("", sys.argv[1:]))
