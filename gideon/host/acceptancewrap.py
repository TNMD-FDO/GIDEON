"""Run a signed release tag's acceptance harness as root.

The tag and harness options are checked before the caller's account and
repository. The shared intake reads the caller's tag as that account and
verifies its signature in the acceptance home's own staging. Root checks out
the verified tag in a repository with that one ref and checks its ownership
and permissions.
The tag's image pin is checked and its image fetched into a private cache
when needed. A record precedes any image swap, so the image set aside can
be restored after the run or when the next run finds a leftover record.

The acceptance home and its output are root-only. Each run has a separate
directory under acceptance-runs for relayed rows and bounded copies of the
root-owned, regular transcripts matching the transcript name rule. A
non-blocking lock records the run and covers intake, the harness and cleanup.
The harness inherits the lock and runs in a new session with empty stdin and
a fixed environment. A stop interrupts the harness, bounds its teardown and
runs its own preconditions again. The wrapper then checks that the VM, its
run directory and its firewall rule are gone. The close returns the image,
keeps the newest runs and releases the lock. Argument, caller, path and tag
refusals exit 2, operational failures and stops exit 1, and otherwise the
harness's code stands.
"""

import errno
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Final, Literal, TextIO
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]

# In the installed wrapper the sibling program's source defines these names above.
if __name__ != "__main__":
    from gideon.host.siblingtree import (
        _DIRECTORY_FLAGS,
        _FILE_FLAGS,
        _PATH_FIX,
        _RELEASE_FIX,
        _ROOT,
        _STATE_FIX,
        _TAG_FIX,
        CHILD_ENV,
        MAX_BUNDLE_BYTES,
        RELEASE_COPY,
        STAGING_HOME,
        STATE_HOME,
        TAG_RE,
        WRAPPER_HOME,
        Caller,
        Refusal,
        _caller,
        _check_directory,
        _file_limit,
        _git,
        _intake_tag,
        _mkdir,
        _normal_path,
        _primary,
        _private_writer,
        _root_only,
        _tag_files,
        _walk,
    )

_ACCEPTANCE_WRAPPER: Final = "gideon-dev-acceptance"
_ACCEPTANCE_ENTRY: Final = Path("tools/acceptance/__main__.py")
_ACCEPTANCE_USAGE: Final = (
    f"Run sudo {WRAPPER_HOME / _ACCEPTANCE_WRAPPER} TAG "
    "[--full-restore | --cotenant before|after | --pair before|after [--transcribe-tag TAG]] "
    "[--until STAGE]."
)
HARNESS_ROOT: Final = Path("/data/acceptance")
ACCEPTANCE_UFW_COMMENT: Final = "gideon-acceptance"
_TRANSCRIPT_RE: Final = re.compile(r"[0-9]{2}-[a-z0-9-]+\.txt")
MAX_TRANSCRIPT_BYTES: Final = 16 * 1024 * 1024  # exempt: a wrapper's housekeeping bound, no product figure
MAX_PUBLISHED_BYTES: Final = 256 * 1024 * 1024  # exempt: a wrapper's housekeeping bound, no product figure
RUN_RETENTION: Final = 12  # exempt: a wrapper's housekeeping bound, no product figure
TEARDOWN_TIMEOUT: Final = 600  # exempt: a wrapper's housekeeping bound, no product figure
SWEEP_TIMEOUT: Final = 600  # exempt: a wrapper's housekeeping bound, no product figure
STOP_READ_TIMEOUT: Final = 30  # exempt: a wrapper's housekeeping bound, no product figure
LOCK_RECORD_LIMIT: Final = 4096  # exempt: a wrapper's housekeeping bound, no product figure
MAX_IMAGE_BYTES: Final = 4 * 1024 * 1024 * 1024  # exempt: a wrapper's housekeeping bound, no product figure
IMAGE_FETCH_TIMEOUT: Final = 1800  # exempt: a wrapper's housekeeping bound, no product figure
IMAGE_CACHE_RETENTION: Final = 2  # exempt: a wrapper's housekeeping bound, no product figure
IMAGE_METADATA_LIMIT: Final = 1024 * 1024  # exempt: a wrapper's housekeeping bound, no product figure
IMAGE_RECORD_LIMIT: Final = 4096  # exempt: a wrapper's housekeeping bound, no product figure
IMAGE_DIR: Final = Path("/var/lib/libvirt/images")
_IMAGE_NAME_RE: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.img")
_IMAGE_DIGEST_RE: Final = re.compile(r"[0-9a-f]{64}")
_IMAGE_RECORD_NAME: Final = "image.json"
_IMAGE_RECORD_TEMP: Final = ".image.json.tmp"
_IMAGE_FETCH_PREFIX: Final = ".fetch-"
_IMAGE_ASIDE_PREFIX: Final = ".gideon-acceptance-aside-"
_IMAGE_COPY_PREFIX: Final = ".gideon-acceptance-copy-"
_IMAGE_DIRECTORY_FIX: Final = "Run sudo python3 -m gideon host provision --only kvm from the checkout."
_IMAGE_RETURN_FIX: Final = "A person must inspect and restore the acceptance VM image before retrying."
_STAMP_FORMAT: Final = "%Y%m%dT%H%M%SZ"
_STAMP_RE: Final = r"[0-9]{8}T[0-9]{6}Z"


@dataclass(frozen=True, slots=True)
class AcceptanceForm:
    words: tuple[str, ...]
    name: str
    vm_name: str


_ACCEPTANCE_FORMS: Final = (
    AcceptanceForm((), "install", "gideon-acceptance"),
    AcceptanceForm(("--full-restore",), "full-restore", "gideon-acceptance-restore"),
    AcceptanceForm(("--cotenant", "before"), "cotenant-before", "gideon-acceptance-cotenant-before"),
    AcceptanceForm(("--cotenant", "after"), "cotenant-after", "gideon-acceptance-cotenant-after"),
    AcceptanceForm(("--pair", "before"), "pair-before", "gideon-acceptance-pair-before"),
    AcceptanceForm(("--pair", "after"), "pair-after", "gideon-acceptance-pair-after"),
)
_RUN_ID_RE: Final = re.compile(
    rf"{TAG_RE.pattern}-(?:{'|'.join(re.escape(form.name) for form in _ACCEPTANCE_FORMS)})-(?P<stamp>{_STAMP_RE})"
)


@dataclass(frozen=True, slots=True)
class AcceptanceArguments:
    tag: str
    form: AcceptanceForm
    until: str | None
    transcribe_tag: str | None


def _parse_acceptance(words: Sequence[str]) -> AcceptanceArguments:
    failure = Refusal("arguments are outside the permitted grammar.", _ACCEPTANCE_USAGE)
    if not words or TAG_RE.fullmatch(words[0]) is None:
        raise failure
    form = _ACCEPTANCE_FORMS[0]
    remaining = tuple(words[1:])
    options: dict[str, str] = {}
    patterns = {"--until": r"[a-z][a-z0-9-]{0,39}", "--transcribe-tag": r"v[0-9]+\.[0-9]+\.[0-9]+"}
    while remaining:
        candidate = next((candidate for candidate in _ACCEPTANCE_FORMS[1:]
                          if remaining[:len(candidate.words)] == candidate.words), None)
        if candidate is not None:
            if form.words:
                raise failure
            form = candidate
            remaining = remaining[len(form.words):]
        else:
            flag = remaining[0]
            if (len(remaining) < 2 or flag not in patterns or flag in options
                    or re.fullmatch(patterns[flag], remaining[1]) is None):
                raise failure
            options[flag] = remaining[1]
            remaining = remaining[2:]
    if "--transcribe-tag" in options and form.words[:1] != ("--pair",):
        raise failure
    return AcceptanceArguments(words[0], form, options.get("--until"), options.get("--transcribe-tag"))


def _acceptance_line(line: str, *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    # A caller's locale may hold no form for a row's punctuation, which is no reason to stop a run.
    encoding = stream.encoding or "utf-8"
    line = line.encode(encoding, "backslashreplace").decode(encoding)
    try:
        print(line, file=stream, end="" if line.endswith("\n") else "\n", flush=True)
    except OSError:
        # A closed reader must not prevent the run or the interpreter's final flush.
        try:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), stream.fileno())
        except (OSError, ValueError, AttributeError):
            pass


def _acceptance_refusal(failure: Refusal) -> None:
    _acceptance_line(f"{_ACCEPTANCE_WRAPPER}: {failure.problem} Fix: {failure.fix}", error=True)


@contextmanager
def _collect_acceptance_failure(failures: list[Refusal], problem: str, fix: str = _STATE_FIX) -> Iterator[None]:
    try:
        yield
    except Refusal as exc:
        failures.append(exc)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001  # every remaining cleanup step must run
        failures.append(Refusal(problem, fix, 1))


class _AcceptanceSignals:
    def __init__(self) -> None:
        self.phase: Literal["preparing", "running", "deaf"] = "preparing"
        self.stopped = False

    def _handle(self, signum: int, frame: object) -> None:
        if self.phase == "deaf":
            return
        self.stopped = True
        if self.phase == "preparing":
            self.phase = "deaf"
            raise KeyboardInterrupt

    @contextmanager
    def installed(self) -> Iterator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        try:
            for sig in previous:
                signal.signal(sig, self._handle)
            yield
        finally:
            self.phase = "deaf"
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _valid_acceptance_stamp(stamp: str) -> bool:
    if re.fullmatch(_STAMP_RE, stamp) is None:
        return False
    try:
        datetime.strptime(stamp, _STAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return False
    return True


def _acceptance_lock_holder(fd: int) -> str:
    try:
        data = os.pread(fd, LOCK_RECORD_LIMIT + 1, 0)
        if len(data) > LOCK_RECORD_LIMIT or not data.endswith(b"\n"):
            return ""
        tag, form, stamp, run_id = data[:-1].decode("ascii").split(" ")
        if (TAG_RE.fullmatch(tag) is None or form not in {item.name for item in _ACCEPTANCE_FORMS}
                or not _valid_acceptance_stamp(stamp) or run_id != f"{tag}-{form}-{stamp}"):
            return ""
    except (OSError, ValueError):
        return ""
    return f" Tag {tag}, form {form}, start {stamp}, run {run_id}."


def _write_acceptance_record(fd: int, args: AcceptanceArguments, stamp: str, run_id: str) -> None:
    data = f"{args.tag} {args.form.name} {stamp} {run_id}\n".encode("ascii")
    os.ftruncate(fd, 0)
    if os.pwrite(fd, data, 0) != len(data):
        raise Refusal("cannot write the acceptance lock record.", _STATE_FIX, 1)


@contextmanager
def _acceptance_lock(*, state_home: Path, root: Caller, walk_root: Path, failures: list[Refusal]) -> Iterator[int]:
    try:
        with _walk(state_home.parent, start=walk_root, owners=(root.uid,), closed=_root_only):
            pass
    except Refusal as exc:
        raise Refusal("unsafe state home parent.", _STATE_FIX, 1) from exc
    _mkdir(state_home, 0o755, root, exist_ok=True)
    home = state_home / "acceptance"
    _mkdir(home, 0o700, root, exist_ok=True)
    fd = os.open(home / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode)
                or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (root.uid, root.gid, 0o600)):
            raise Refusal("unsafe acceptance lock file.", _STATE_FIX, 1)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            detail = _acceptance_lock_holder(fd)
            raise Refusal(f"another acceptance wrapper holds the lock.{detail}", "Wait for it to finish, then retry.", 1) from exc
        try:
            yield fd
        finally:
            with _collect_acceptance_failure(failures, "cannot clear the acceptance lock record."):
                os.ftruncate(fd, 0)
    finally:
        # The child keeps the lock if the wrapper is killed.
        os.close(fd)


def _remove_acceptance_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise Refusal(f"acceptance {path.name} is not a real directory.", _STATE_FIX, 1)
    shutil.rmtree(path)


def _check_acceptance_repository(repository: Path, root: Caller) -> None:
    pending = [repository]
    while pending:
        path = pending.pop()
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if ((info.st_uid, info.st_gid) != (root.uid, root.gid) or not _root_only(info)
                or not (directory or stat.S_ISREG(info.st_mode))):
            raise Refusal("acceptance repository holds an unsafe entry.", _STATE_FIX, 1)
        if directory:
            pending.extend(path.iterdir())


def _acceptance_repository(
    tag: str, primary_fd: int, *, repository: Path, state_home: Path, release_copy: Path,
    caller: Caller, root: Caller, git: Path, run: Callable[..., subprocess.CompletedProcess[str]],
    max_bundle_bytes: int,
) -> None:
    with _intake_tag(tag, primary_fd, state_home=state_home, release_copy=release_copy, caller=caller,
                     root=root, git=git, run=run, max_bundle_bytes=max_bundle_bytes) as (
        temporary, bare_fd, commit, _,
    ):
        _tag_files(commit, fd=bare_fd, index=temporary / "index", root=root, git=git, run=run,
                   entrypoint=_ACCEPTANCE_ENTRY)
        _mkdir(repository, 0o700, root)
        object_format = "sha1" if len(commit) == 40 else "sha256"
        ref = f"refs/tags/{tag}"
        with _walk(repository, start=repository.parent, owners=(root.uid,), closed=_root_only) as fd:
            _git(("init", f"--object-format={object_format}", "--template="),
                 fd=fd, owner=root, root=root, git=git, run=run,
                 failure=Refusal("cannot initialize the acceptance repository.", _STATE_FIX, 1))
            # An empty repository and an explicit refspec leave only the tag, with no remote.
            _git(("fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                  str(temporary / "repository"), f"{ref}:{ref}"),
                 fd=fd, owner=root, root=root, git=git, run=run,
                 failure=Refusal("cannot fetch the verified acceptance tag.", _STATE_FIX, 1))
            _git(("checkout", "--detach", commit), fd=fd, owner=root, root=root, git=git, run=run,
                 failure=Refusal("cannot check out the acceptance tag.", _STATE_FIX, 1))
        _check_acceptance_repository(repository, root)


@dataclass(frozen=True, slots=True)
class ImagePin:
    url: str
    sha256: str
    name: str


@dataclass(frozen=True, slots=True)
class _ImageSwap:
    name: str
    displaced: str | None
    placed: str


@dataclass(frozen=True, slots=True)
class _ImageContents:
    sha256: str
    size: int


def _private_image_file(info: os.stat_result, root: Caller) -> bool:
    return stat.S_ISREG(info.st_mode) and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (
        root.uid, root.gid, 0o600,
    )


@contextmanager
def _image_input(path: Path, *, private_owner: Caller | None = None) -> Iterator[BinaryIO]:
    def check(info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        if private_owner is not None and not _private_image_file(info, private_owner):
            raise ValueError("unsafe private file")

    check(path.lstat())
    fd = os.open(path, _FILE_FLAGS)
    try:
        check(os.fstat(fd))
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _read_image_metadata(path: Path, limit: int, *, private_owner: Caller | None = None) -> bytes:
    with _image_input(path, private_owner=private_owner) as stream:
        if os.fstat(stream.fileno()).st_size > limit:
            raise ValueError("image metadata exceeds the read ceiling")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("image metadata exceeds the read ceiling")
        return data


def _read_image_pin(checkout: Path, *, installed: bool = False) -> ImagePin:
    try:
        document = yaml.safe_load(_read_image_metadata(checkout / "host.lock", IMAGE_METADATA_LIMIT))
        pin = document.get("acceptance_vm_image") if isinstance(document, dict) else None
        if not isinstance(pin, dict) or set(pin) != {"url", "sha256"}:
            raise ValueError("invalid acceptance image mapping")
        url, digest = pin["url"], pin["sha256"]
        if (not isinstance(url, str) or not isinstance(digest, str) or _IMAGE_DIGEST_RE.fullmatch(digest) is None
                or any(not char.isprintable() or char.isspace() for char in url)
                or any(char in url for char in "?#\\")):
            raise ValueError("invalid acceptance image pin")
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme != "https" or not host or parsed.username is not None or parsed.port is not None:
            raise ValueError("invalid acceptance image URL")
        authority = f"[{host}]" if parsed.netloc.startswith("[") else host
        name = parsed.path.rsplit("/", 1)[-1]
        if parsed.netloc.lower() != authority.lower() or _IMAGE_NAME_RE.fullmatch(name) is None:
            raise ValueError("invalid acceptance image name or authority")
        return ImagePin(url, digest, name)
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
        if installed:
            raise Refusal("cannot read the installed release's acceptance image pin.", _RELEASE_FIX, 1) from exc
        raise Refusal("the release tag has an unsafe or unreadable acceptance image pin.", _TAG_FIX) from exc


def _check_image_directory(image_dir: Path, root: Caller) -> None:
    try:
        info = image_dir.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == root.uid and _root_only(info):
            return
    except OSError:
        pass
    raise Refusal(f"unsafe or missing libvirt image directory {str(image_dir)!r}.", _IMAGE_DIRECTORY_FIX, 1)


def _hash_image_bytes(stream: BinaryIO, *, output: BinaryIO | None = None) -> _ImageContents:
    before = os.fstat(stream.fileno())
    if before.st_size > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds the size ceiling")
    digest = hashlib.sha256()
    size = 0
    while block := stream.read(min(1024 * 1024, MAX_IMAGE_BYTES - size + 1)):
        size += len(block)
        if size > MAX_IMAGE_BYTES:
            raise ValueError("image exceeds the size ceiling")
        digest.update(block)
        if output is not None:
            output.write(block)
    after = os.fstat(stream.fileno())
    if size != before.st_size or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
        before.st_size, before.st_mtime_ns, before.st_ctime_ns,
    ):
        raise ValueError("image changed during its read")
    return _ImageContents(digest.hexdigest(), size)


def _image_digest(path: Path, *, private_owner: Caller | None = None) -> _ImageContents | None:
    try:
        with _image_input(path, private_owner=private_owner) as stream:
            return _hash_image_bytes(stream)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        fix = _STATE_FIX if private_owner is not None else _IMAGE_RETURN_FIX
        raise Refusal(f"unsafe or unreadable acceptance image {str(path)!r}.", fix, 1) from exc


def _image_fetch_environment(site_path: Path) -> dict[str, str]:
    environment = dict(CHILD_ENV)
    try:
        document = yaml.safe_load(_read_image_metadata(site_path, IMAGE_METADATA_LIMIT))
        if not isinstance(document, dict):
            raise ValueError("site file is not a mapping")
        proxy = document.get("egress_proxy", "")
        if not isinstance(proxy, str) or "\0" in proxy:
            raise ValueError("egress proxy is not a usable string")
    except FileNotFoundError:
        return environment
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
        raise Refusal("cannot read the site's egress proxy setting.", "Repair the site file as root.", 1) from exc
    if proxy:
        environment.update(https_proxy=proxy, http_proxy=proxy)
    return environment


def _fetch_acceptance_image(
    pin: ImagePin, *, cache: Path, root: Caller, repository: Path, site_path: Path, wget: Path, timeout: float,
) -> _ImageContents:
    environment = _image_fetch_environment(site_path)
    fd, filename = tempfile.mkstemp(prefix=_IMAGE_FETCH_PREFIX, dir=cache)
    temporary = Path(filename)
    fix = f"Repair access to the tag's pinned image {pin.name} ({pin.sha256}), then retry."
    try:
        try:
            os.fchown(fd, root.uid, root.gid)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        try:
            child = subprocess.Popen([str(wget), "--no-config", "-qO", str(temporary), "--", pin.url],
                                     cwd=repository, stdin=subprocess.DEVNULL, env=environment,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     preexec_fn=_file_limit(MAX_IMAGE_BYTES))
            try:
                returncode = child.wait(timeout=timeout)
            except BaseException:
                # A stop during the fetch raises here; the child is reaped before the interrupt goes on.
                child.kill()
                child.wait()
                raise
        except (OSError, UnicodeError, subprocess.SubprocessError, ValueError) as exc:
            raise Refusal("cannot fetch the tag's pinned acceptance image.", fix, 1) from exc
        if returncode != 0:
            raise Refusal(f"the acceptance image fetch exited {returncode}.", fix, 1)
        contents = _image_digest(temporary, private_owner=root)
        if contents is None or contents.sha256 != pin.sha256:
            raise Refusal("the fetched acceptance image does not match the tag's pin.", fix, 1)
        temporary.rename(cache / pin.sha256)
        return contents
    finally:
        temporary.unlink(missing_ok=True)


def _prune_acceptance_image_cache(cache: Path, *, current: str, root: Caller) -> None:
    entries = []
    for path in cache.iterdir():
        if _IMAGE_DIGEST_RE.fullmatch(path.name) is None:
            continue
        info = path.lstat()
        if not _private_image_file(info, root):
            raise Refusal(f"unsafe cached acceptance image {str(path)!r}.", _STATE_FIX, 1)
        entries.append((path.name == current, info.st_mtime_ns, path))
    entries.sort(reverse=True)
    for _, _, path in entries[IMAGE_CACHE_RETENTION:]:
        path.unlink()


def _remove_private_image_temporary(path: Path, root: Caller) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not _private_image_file(info, root):
        raise Refusal(f"unsafe acceptance temporary file {str(path)!r}.", _STATE_FIX, 1)
    path.unlink()


def _clear_image_staging(home: Path, root: Caller) -> None:
    _remove_private_image_temporary(home / _IMAGE_RECORD_TEMP, root)
    cache = home / "images"
    try:
        _check_directory(cache, 0o700, root)
    except FileNotFoundError:
        return
    for path in cache.iterdir():
        if path.name.startswith(_IMAGE_FETCH_PREFIX) and re.fullmatch(r"[a-z0-9_]+", path.name.removeprefix(_IMAGE_FETCH_PREFIX)):
            _remove_private_image_temporary(path, root)


def _image_paths(image_dir: Path, name: str) -> tuple[Path, Path, Path]:
    return image_dir / name, image_dir / f"{_IMAGE_ASIDE_PREFIX}{name}", image_dir / f"{_IMAGE_COPY_PREFIX}{name}"


def _image_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _sync_image_directory(path: Path) -> None:
    fd = os.open(path, _DIRECTORY_FLAGS)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_image_swap(home: Path, root: Caller) -> _ImageSwap | None:
    record = home / _IMAGE_RECORD_NAME
    try:
        document = json.loads(_read_image_metadata(record, IMAGE_RECORD_LIMIT, private_owner=root))
        if not isinstance(document, dict) or set(document) != {"name", "displaced", "placed"}:
            raise ValueError("invalid image record mapping")
        name, displaced, placed = document["name"], document["displaced"], document["placed"]
        if (not isinstance(name, str) or _IMAGE_NAME_RE.fullmatch(name) is None
                or not isinstance(placed, str) or _IMAGE_DIGEST_RE.fullmatch(placed) is None
                or (displaced is not None and (not isinstance(displaced, str) or _IMAGE_DIGEST_RE.fullmatch(displaced) is None))):
            raise ValueError("invalid image record fields")
        return _ImageSwap(name, displaced, placed)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise Refusal(f"unreadable acceptance image record {str(record)!r}.", _IMAGE_RETURN_FIX, 1) from exc


def _write_image_swap(home: Path, swap: _ImageSwap, root: Caller) -> None:
    record = home / _IMAGE_RECORD_NAME
    if _image_exists(record):
        raise Refusal(f"an acceptance image record still exists at {str(record)!r}.", _IMAGE_RETURN_FIX, 1)
    temporary = home / _IMAGE_RECORD_TEMP
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchown(stream.fileno(), root.uid, root.gid)
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"name": swap.name, "displaced": swap.displaced, "placed": swap.placed}, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.rename(record)
        _sync_image_directory(home)
    finally:
        temporary.unlink(missing_ok=True)


def _copy_cached_image(cached: Path, temporary: Path, pin: ImagePin, root: Caller) -> None:
    try:
        with _image_input(cached, private_owner=root) as source, temporary.open("xb") as output:
            os.fchown(output.fileno(), root.uid, root.gid)
            os.fchmod(output.fileno(), 0o644)
            contents = _hash_image_bytes(source, output=output)
            if contents.sha256 != pin.sha256:
                raise ValueError("copied image does not match the pin")
            output.flush()
            os.fsync(output.fileno())
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot copy the pinned acceptance image {pin.name} ({pin.sha256}).",
                      "Inspect the cached image and free space as root, then retry.", 1) from exc


def _check_unrecorded_aside(aside: Path) -> None:
    if _image_exists(aside):
        raise Refusal(f"unrecorded acceptance image aside {str(aside)!r}.", _IMAGE_RETURN_FIX, 1)


def _acceptance_image_line(source: str, contents: _ImageContents) -> None:
    _acceptance_line(f"image: {source}, {contents.size} bytes, digest matches the tag's pin")


def _prepare_acceptance_image(
    *, home: Path, repository: Path, image_dir: Path, root: Caller, site_path: Path, wget: Path, timeout: float,
) -> None:
    pin = _read_image_pin(repository)
    _check_image_directory(image_dir, root)
    path, aside, temporary = _image_paths(image_dir, pin.name)
    _check_unrecorded_aside(aside)
    standing = _image_digest(path)
    temporary.unlink(missing_ok=True)
    cache = home / "images"
    _mkdir(cache, 0o700, root, exist_ok=True)
    if standing is not None and standing.sha256 == pin.sha256:
        _prune_acceptance_image_cache(cache, current=pin.sha256, root=root)
        _acceptance_image_line("present", standing)
        return
    cached = cache / pin.sha256
    contents = _image_digest(cached, private_owner=root)
    source = "cached"
    if contents is None:
        contents = _fetch_acceptance_image(pin, cache=cache, root=root, repository=repository, site_path=site_path,
                                           wget=wget, timeout=timeout)
        source = "fetched"
    elif contents.sha256 != pin.sha256:
        raise Refusal(f"cached acceptance image does not match the tag's pin {pin.sha256}.",
                      f"Remove the invalid cached image {str(cached)!r} as root, then retry.", 1)
    os.utime(cached, follow_symlinks=False)
    _prune_acceptance_image_cache(cache, current=pin.sha256, root=root)

    # The fetch may have taken time. Record what stands at the path now.
    standing = _image_digest(path)
    _check_unrecorded_aside(aside)
    if standing is not None and standing.sha256 == pin.sha256:
        _acceptance_image_line("present", standing)
        return
    _write_image_swap(home, _ImageSwap(pin.name, standing.sha256 if standing is not None else None, pin.sha256), root)
    if standing is not None:
        path.rename(aside)
        _sync_image_directory(image_dir)
    _copy_cached_image(cached, temporary, pin, root)
    if _image_exists(path):
        raise Refusal(f"an acceptance image appeared at {str(path)!r} during the swap.", _IMAGE_RETURN_FIX, 1)
    temporary.rename(path)
    _sync_image_directory(image_dir)
    _acceptance_image_line(source, contents)


def _remove_unreadable_image_copies(image_dir: Path, root: Caller) -> None:
    if not _image_exists(image_dir):
        return
    _check_image_directory(image_dir, root)
    for path in image_dir.iterdir():
        if path.name.startswith(_IMAGE_COPY_PREFIX) and _IMAGE_NAME_RE.fullmatch(path.name.removeprefix(_IMAGE_COPY_PREFIX)):
            path.unlink(missing_ok=True)


def _return_acceptance_image(*, home: Path, release_copy: Path, image_dir: Path, root: Caller) -> None:
    try:
        swap = _read_image_swap(home, root)
    except Refusal as exc:
        # A damaged record cannot safely choose one name. Only the wrapper's
        # reserved copy names can be removed without that record.
        try:
            _remove_unreadable_image_copies(image_dir, root)
        except (OSError, Refusal) as cleanup:
            raise Refusal(f"{exc.problem} Cannot remove the acceptance image temporary copy.", _IMAGE_RETURN_FIX, 1) from cleanup
        raise
    if swap is None:
        return
    _check_image_directory(image_dir, root)
    path, aside, temporary = _image_paths(image_dir, swap.name)
    refusal = Refusal(f"unexplained acceptance image state at {str(path)!r}.", _IMAGE_RETURN_FIX, 1)
    try:
        try:
            installed = _read_image_pin(release_copy, installed=True)
            standing = _image_digest(path)
            current = standing.sha256 if standing is not None else None
            aside_present = _image_exists(aside)
            if installed.name == swap.name and current == installed.sha256:
                aside.unlink(missing_ok=True)
            elif not aside_present and current is not None and current == swap.displaced:
                # The original image never moved, or was already restored.
                pass
            elif current is None or current == swap.placed:
                if aside_present:
                    displaced = _image_digest(aside)
                    if displaced is None or displaced.sha256 != swap.displaced:
                        raise refusal
                    aside.replace(path)
                elif swap.displaced is not None:
                    raise refusal
            else:
                raise refusal
        finally:
            temporary.unlink(missing_ok=True)
        _sync_image_directory(image_dir)
        (home / _IMAGE_RECORD_NAME).unlink()
        _sync_image_directory(home)
    except OSError as exc:
        raise refusal from exc


@dataclass(frozen=True, slots=True)
class _TranscriptVersion:
    size: int
    modified: int
    changed: int
    device: int
    inode: int

    @classmethod
    def read(cls, info: os.stat_result) -> "_TranscriptVersion":
        return cls(info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


class _AcceptancePublication:
    def __init__(self, out: Path, published: Path, root: Caller):
        self.out = out
        self.published = published
        self.root = root
        self.versions: dict[str, _TranscriptVersion] = {}
        self.total = 0
        self.held_back = 0

    def _copy_transcript(self, fd: int, name: str, version: _TranscriptVersion, limit: int) -> bool:
        temporary_fd, filename = tempfile.mkstemp(prefix=".transcript-", dir=self.published)
        temporary = Path(filename)
        try:
            with os.fdopen(temporary_fd, "wb") as output:
                copied = 0
                while block := os.read(fd, min(65536, limit - copied + 1)):
                    copied += len(block)
                    if copied > limit:
                        return False
                    output.write(block)
                if copied != version.size or _TranscriptVersion.read(os.fstat(fd)) != version:
                    return False
                os.fchown(output.fileno(), self.root.uid, self.root.gid)
                os.fchmod(output.fileno(), 0o644)
            temporary.replace(self.published / name)
            return True
        finally:
            temporary.unlink(missing_ok=True)

    def _publish_transcript(self, directory: int, name: str, info: os.stat_result) -> bool:
        if (not _TRANSCRIPT_RE.fullmatch(name) or not stat.S_ISREG(info.st_mode)
                or info.st_uid != self.root.uid):
            return False
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ELOOP}:
                return False
            raise
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_uid != self.root.uid:
                return False
            version = _TranscriptVersion.read(opened)
            previous = self.versions.get(name)
            if previous == version:
                return True
            other_bytes = self.total - (previous.size if previous is not None else 0)
            limit = min(MAX_TRANSCRIPT_BYTES, MAX_PUBLISHED_BYTES - other_bytes)
            if version.size > limit or not self._copy_transcript(fd, name, version, limit):
                return False
            self.total = other_bytes + version.size
            self.versions[name] = version
            return True
        finally:
            os.close(fd)

    def refresh(self) -> None:
        _check_directory(self.published, 0o755, self.root)
        directory = os.open(self.out, _DIRECTORY_FLAGS)
        try:
            info = os.fstat(directory)
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (self.root.uid, self.root.gid, 0o700):
                raise Refusal("unsafe private acceptance output directory.", _STATE_FIX, 1)
            entries = []
            for name in sorted(os.listdir(directory)):
                if name == "console.log":
                    continue
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    entries.append((name, info))
            self.held_back = len(entries)
            failure = None
            for name, info in entries:
                try:
                    if self._publish_transcript(directory, name, info):
                        self.held_back -= 1
                except (OSError, Refusal) as exc:
                    if failure is None:
                        failure = exc
            if failure is not None:
                raise failure
        finally:
            os.close(directory)


def _acceptance_child(
    args: AcceptanceArguments, *, repository: Path, out: Path, lock_fd: int, python: Path,
    popen: Callable[..., subprocess.Popen[bytes]],
) -> subprocess.Popen[bytes]:
    words = [args.tag, *args.form.words]
    if args.until is not None:
        words.extend(("--until", args.until))
    if args.transcribe_tag is not None:
        words.extend(("--transcribe-tag", args.transcribe_tag))
    try:
        return popen([str(python), "-B", "-s", "-u", "-m", "tools.acceptance", *words, "--out", str(out)],
                     cwd=repository, env=dict(CHILD_ENV), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     start_new_session=True, umask=0o022, pass_fds=(lock_fd,), text=False)
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise Refusal("cannot run tools.acceptance.", _RELEASE_FIX, 1) from exc


class _AcceptanceRelay:
    def __init__(self, rows: TextIO, publication: _AcceptancePublication, failures: list[Refusal]):
        self.rows = rows
        self.publication = publication
        self.failures = failures
        self.rows_available = True
        self.publication_available = True

    def line(self, data: bytes, signals: _AcceptanceSignals) -> None:
        row = data.decode("utf-8", "replace")
        if not row.endswith("\n"):
            row += "\n"
        _acceptance_line(row)
        before = len(self.failures)
        if self.rows_available:
            with _collect_acceptance_failure(self.failures, "cannot append the acceptance rows."):
                self.rows.write(row)
                self.rows.flush()
            self.rows_available = len(self.failures) == before
        if self.publication_available:
            previous = len(self.failures)
            with _collect_acceptance_failure(self.failures, "cannot publish the acceptance transcripts."):
                self.publication.refresh()
            self.publication_available = len(self.failures) == previous
        if len(self.failures) != before and signals.phase == "running":
            signals.stopped = True


def _kill_acceptance_group(child: subprocess.Popen[bytes], killpg: Callable[[int, int], None]) -> int:
    try:
        killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        child.kill()
        child.wait()
        raise
    return child.wait()


def _relay_acceptance(
    child: subprocess.Popen[bytes], *, relay: _AcceptanceRelay, signals: _AcceptanceSignals,
    teardown_timeout: float, sweep_timeout: float | None, monotonic: Callable[[], float],
    killpg: Callable[[int, int], None],
) -> int:
    interrupted = False
    deadline = None
    code: int | None = None
    pending = bytearray()
    try:
        if sweep_timeout is not None:
            deadline = monotonic() + sweep_timeout
        if child.stdout is None:
            raise Refusal("the acceptance child has no output pipe.", _RELEASE_FIX, 1)
        fd = child.stdout.fileno()
        reading = True
        while True:
            code = child.poll()
            if code is not None:
                signals.phase = "deaf"
            else:
                if sweep_timeout is None and signals.stopped and not interrupted:
                    interrupted = True
                    deadline = monotonic() + teardown_timeout
                    child.send_signal(signal.SIGINT)
                if deadline is not None and monotonic() >= deadline:
                    code = _kill_acceptance_group(child, killpg)
                    signals.phase = "deaf"
                    if sweep_timeout is not None:
                        relay.failures.append(Refusal("the acceptance sweep exceeded its time bound.", _STATE_FIX, 1))
            if (end := pending.find(b"\n")) != -1:
                relay.line(bytes(pending[:end + 1]), signals)
                del pending[:end + 1]
                continue
            if code is not None and not reading:
                break
            timeout = 0.5 if code is None else 0
            if deadline is not None:
                timeout = min(timeout, max(0, deadline - monotonic()))
            readable, _, _ = select.select([fd] if reading else [], [], [], timeout)
            if not readable:
                if code is not None:
                    break
                continue
            block = os.read(fd, 65536)
            if not block:
                reading = False
                continue
            pending.extend(block)
        if pending:
            relay.line(bytes(pending), signals)
    except Refusal as exc:
        relay.failures.append(exc)
        if signals.phase == "running":
            signals.stopped = True
    except (Exception, KeyboardInterrupt):  # noqa: BLE001  # a relay failure must stop and reap the child
        relay.failures.append(Refusal("cannot relay the acceptance child's output.", _STATE_FIX, 1))
        if signals.phase == "running":
            signals.stopped = True
    finally:
        signals.phase = "deaf"
        if child.poll() is None:
            with _collect_acceptance_failure(relay.failures, "cannot stop the acceptance child."):
                try:
                    if sweep_timeout is None and not interrupted:
                        deadline = monotonic() + teardown_timeout
                        child.send_signal(signal.SIGINT)
                    if child.stdout is not None:
                        child.stdout.close()
                    remaining = max(0, deadline - monotonic()) if deadline is not None else 0
                    child.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    if child.poll() is None:
                        _kill_acceptance_group(child, killpg)
        with _collect_acceptance_failure(relay.failures, "cannot close the acceptance child's output pipe."):
            if child.stdout is not None:
                child.stdout.close()
        with _collect_acceptance_failure(relay.failures, "cannot read the acceptance child's exit code."):
            code = child.wait()
    return code if code is not None else 1


def ufw_comment(vm_name: str) -> str:
    if vm_name == _ACCEPTANCE_FORMS[0].vm_name:
        return ACCEPTANCE_UFW_COMMENT
    return f"{ACCEPTANCE_UFW_COMMENT}-{vm_name}"


def _acceptance_stop_read(
    words: Sequence[str], *, repository: Path, run: Callable[..., subprocess.CompletedProcess[str]], timeout: float,
) -> str | None:
    try:
        result = run(list(words), cwd=repository, env=dict(CHILD_ENV), stdin=subprocess.DEVNULL,
                     capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 and isinstance(result.stdout, str) else None


def _acceptance_firewall_state(listing: str | None, comment: str) -> str:
    if listing is None:
        return "unreadable"
    present = False
    for line in listing.splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            if comment in line:
                return "unreadable"
            continue
        if any(word == "comment" and value == comment for word, value in zip(words, words[1:], strict=False)):
            present = True
    return "present" if present else "absent"


def _acceptance_run_directory_state(harness_root: Path, vm_name: str, *, vm_absent: bool) -> str:
    try:
        try:
            fd = os.open(harness_root, _DIRECTORY_FLAGS)
        except FileNotFoundError:
            return "absent"
        try:
            try:
                info = os.stat(vm_name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return "absent"
            if not vm_absent or not stat.S_ISDIR(info.st_mode):
                return "present"
            with suppress(FileNotFoundError):
                shutil.rmtree(vm_name, dir_fd=fd)
            try:
                os.stat(vm_name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return "removed"
            return "present"
        finally:
            os.close(fd)
    except (OSError, RecursionError):
        return "unreadable"


def _acceptance_stop_states(
    form: AcceptanceForm, *, repository: Path, harness_root: Path, virsh: Path, ufw: Path,
    run: Callable[..., subprocess.CompletedProcess[str]], timeout: float,
) -> tuple[str, str, str]:
    vm_name = form.vm_name
    domains = _acceptance_stop_read((str(virsh), "list", "--all", "--name"), repository=repository, run=run, timeout=timeout)
    vm = "unreadable" if domains is None else "present" if vm_name in domains.splitlines() else "absent"
    directory = _acceptance_run_directory_state(harness_root, vm_name, vm_absent=vm == "absent")
    rules = _acceptance_stop_read((str(ufw), "show", "added"), repository=repository, run=run, timeout=timeout)
    firewall = _acceptance_firewall_state(rules, ufw_comment(vm_name))
    return vm, directory, firewall


def _acceptance_stop_line(states: tuple[str, str, str], failures: list[Refusal]) -> None:
    vm, directory, firewall = states
    _acceptance_line(f"stopped: VM {vm}, run directory {directory}, firewall rule {firewall}")
    remaining = [f"{name} {state}" for name, state in zip(("VM", "run directory", "firewall rule"), states, strict=True)
                 if state in {"present", "unreadable"}]
    if remaining:
        failures.append(Refusal(f"acceptance stop left {', '.join(remaining)}.",
                                "A person must inspect and remove the remaining acceptance state.", 1))


def _run_acceptance_children(
    args: AcceptanceArguments, *, repository: Path, out: Path, published: Path, root: Caller,
    lock_fd: int, python: Path, popen: Callable[..., subprocess.Popen[bytes]],
    signals: _AcceptanceSignals, failures: list[Refusal], monotonic: Callable[[], float],
    killpg: Callable[[int, int], None], teardown_timeout: float, sweep_timeout: float,
    harness_root: Path, virsh: Path, ufw: Path, run: Callable[..., subprocess.CompletedProcess[str]],
    read_timeout: float,
) -> int:
    publication = _AcceptancePublication(out, published, root)
    with (published / "rows.txt").open("x", encoding="utf-8", newline="") as rows:
        os.fchown(rows.fileno(), root.uid, root.gid)
        os.fchmod(rows.fileno(), 0o644)
        relay = _AcceptanceRelay(rows, publication, failures)
        signals.phase = "running"
        child = _acceptance_child(args, repository=repository, out=out, lock_fd=lock_fd, python=python, popen=popen)
        code = 1
        states = None
        try:
            code = _relay_acceptance(child, relay=relay, signals=signals, monotonic=monotonic, killpg=killpg,
                                     teardown_timeout=teardown_timeout, sweep_timeout=None)
            if signals.stopped:
                sweep_out = out.with_name(f"{out.name}-sweep")
                with _collect_acceptance_failure(failures, "cannot run the acceptance sweep.", _RELEASE_FIX):
                    _mkdir(sweep_out, 0o700, root)
                    sweep = _acceptance_child(replace(args, until="preconditions"), repository=repository,
                                              out=sweep_out, lock_fd=lock_fd, python=python, popen=popen)
                    before = len(failures)
                    sweep_code = _relay_acceptance(sweep, relay=relay, signals=signals, monotonic=monotonic, killpg=killpg,
                                                   teardown_timeout=teardown_timeout, sweep_timeout=sweep_timeout)
                    if sweep_code != 0 and len(failures) == before:
                        raise Refusal(f"the acceptance sweep exited {sweep_code}.", "Inspect the acceptance sweep as root.", 1)
                states = _acceptance_stop_states(args.form, repository=repository, harness_root=harness_root,
                                                 virsh=virsh, ufw=ufw, run=run, timeout=read_timeout)
        finally:
            signals.phase = "deaf"
            with _collect_acceptance_failure(failures, "cannot finish publishing the acceptance transcripts."):
                publication.refresh()
            _acceptance_line(f"closed: harness exit {code}, {len(publication.versions)} transcripts published, "
                             f"{publication.held_back} held back")
            if states is not None:
                _acceptance_stop_line(states, failures)
        return 1 if signals.stopped else code


def _retain_acceptance_runs(
    private_home: Path, published_home: Path, *, current: str | None, root: Caller, failures: list[Refusal],
) -> None:
    runs: dict[str, list[Path]] = {}
    stamps: dict[str, str] = {}
    before = len(failures)
    for home, mode in ((private_home, 0o700), (published_home, 0o755)):
        with _collect_acceptance_failure(failures, "cannot read the acceptance run directories."):
            try:
                _check_directory(home, mode, root)
            except FileNotFoundError:
                continue
            for path in home.iterdir():
                run_id = path.name.removesuffix("-sweep") if home == private_home else path.name
                match = _RUN_ID_RE.fullmatch(run_id)
                if match is None or not _valid_acceptance_stamp(match["stamp"]) or not stat.S_ISDIR(path.lstat().st_mode):
                    continue
                stamps[run_id] = match["stamp"]
                runs.setdefault(run_id, []).append(path)
    if len(failures) != before:
        return
    ordered = sorted(runs, key=lambda run_id: (run_id == current, stamps[run_id], run_id), reverse=True)
    for run_id in ordered[RUN_RETENTION:]:
        for path in runs[run_id]:
            with _collect_acceptance_failure(failures, "cannot remove an old acceptance run directory."):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(path)


def acceptance(
    words: Sequence[str], *, release_copy: Path = RELEASE_COPY, state_home: Path = STATE_HOME,
    walk_root: Path = Path("/"), git: Path = Path("/usr/bin/git"), python: Path = Path("/usr/bin/python3"),
    root: Caller = _ROOT, geteuid: Callable[[], int] = os.geteuid,
    environ: Mapping[str, str] = os.environ, getpwuid: Callable[[int], pwd.struct_passwd] = pwd.getpwuid,
    getgrgid: Callable[[int], grp.struct_group] = grp.getgrgid, getpwall: Callable[[], list[pwd.struct_passwd]] = pwd.getpwall,
    getcwd: Callable[[], str] = os.getcwd, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen, now: Callable[[], datetime] = lambda: datetime.now(UTC),
    max_bundle_bytes: int = MAX_BUNDLE_BYTES, harness_root: Path = HARNESS_ROOT,
    virsh: Path = Path("/usr/bin/virsh"), ufw: Path = Path("/usr/sbin/ufw"),
    monotonic: Callable[[], float] = time.monotonic, killpg: Callable[[int, int], None] = os.killpg,
    teardown_timeout: float = TEARDOWN_TIMEOUT, sweep_timeout: float = SWEEP_TIMEOUT, read_timeout: float = STOP_READ_TIMEOUT,
    image_dir: Path = IMAGE_DIR, site_path: Path = Path("/etc/gideon/site.yaml"), wget: Path = Path("/usr/bin/wget"),
    fetch_timeout: float = IMAGE_FETCH_TIMEOUT,
) -> int:
    """Run the wrapper with fixed defaults for all host access."""

    previous_mask = os.umask(0o022)
    signals = _AcceptanceSignals()
    failures: list[Refusal] = []
    code = 1
    with ExitStack() as stack:
        try:
            args = _parse_acceptance(words)
            caller = _caller(root=root, geteuid=geteuid, environ=environ, getpwuid=getpwuid, fix=_ACCEPTANCE_USAGE)
            closed = _private_writer(caller, getgrgid=getgrgid, getpwall=getpwall)
            try:
                primary = _normal_path(getcwd())
            except OSError as exc:
                raise Refusal("cannot read the caller's working directory.", _PATH_FIX) from exc
            stack.enter_context(signals.installed())
            with (
                _primary(primary, caller=caller, root=root, walk_root=walk_root, closed=closed) as primary_fd,
                _acceptance_lock(state_home=state_home, root=root, walk_root=walk_root, failures=failures) as lock_fd,
            ):
                home = state_home / "acceptance"
                repository = home / "repository"
                private_home = home / "out"
                published_home = state_home / "acceptance-runs"
                run_id = None
                return_at_close = True
                try:
                    stamp = now().astimezone(UTC).strftime(_STAMP_FORMAT)
                    run_id = f"{args.tag}-{args.form.name}-{stamp}"
                    _write_acceptance_record(lock_fd, args, stamp, run_id)
                    _clear_image_staging(home, root)
                    try:
                        _return_acceptance_image(home=home, release_copy=release_copy, image_dir=image_dir, root=root)
                    except Refusal:
                        return_at_close = False
                        raise
                    # A killed run leaves its checkout and its intake's bundle and fetched pack.
                    for leftover in (repository, home / STAGING_HOME.name):
                        _remove_acceptance_directory(leftover)
                    _mkdir(private_home, 0o700, root, exist_ok=True)
                    _mkdir(published_home, 0o755, root, exist_ok=True)
                    # The intake stages under this home, so only this lock's holder can reclaim it.
                    _acceptance_repository(args.tag, primary_fd, repository=repository, state_home=home,
                                           release_copy=release_copy, caller=caller, root=root, git=git, run=run,
                                           max_bundle_bytes=max_bundle_bytes)
                    out = private_home / run_id
                    published = published_home / run_id
                    _mkdir(out, 0o700, root)
                    _mkdir(published, 0o755, root)
                    _acceptance_line(f"run: {run_id}, transcripts: {published}")
                    try:
                        _prepare_acceptance_image(home=home, repository=repository, image_dir=image_dir, root=root,
                                                  site_path=site_path, wget=wget, timeout=fetch_timeout)
                    except OSError as exc:
                        raise Refusal("cannot prepare the acceptance VM image.",
                                      "Repair access to the image directory and cache as root, then retry.", 1) from exc
                    code = _run_acceptance_children(args, repository=repository, out=out, published=published,
                                                    root=root, lock_fd=lock_fd, python=python, popen=popen,
                                                    signals=signals, failures=failures, monotonic=monotonic, killpg=killpg,
                                                    teardown_timeout=teardown_timeout, sweep_timeout=sweep_timeout,
                                                    harness_root=harness_root, virsh=virsh, ufw=ufw, run=run,
                                                    read_timeout=read_timeout)
                finally:
                    signals.phase = "deaf"
                    if return_at_close:
                        with _collect_acceptance_failure(failures, "cannot return the acceptance VM image.", _IMAGE_RETURN_FIX):
                            _return_acceptance_image(home=home, release_copy=release_copy, image_dir=image_dir, root=root)
                    with _collect_acceptance_failure(failures, "cannot remove the acceptance repository."):
                        _remove_acceptance_directory(repository)
                    _retain_acceptance_runs(private_home, published_home, current=run_id, root=root, failures=failures)
        except Refusal as exc:
            signals.phase = "deaf"
            _acceptance_refusal(exc)
            code = exc.code
        except KeyboardInterrupt:
            signals.phase = "deaf"
            _acceptance_refusal(Refusal("interrupted.", "Retry the wrapper.", 1))
            code = 1
        except (OSError, UnicodeError, subprocess.SubprocessError, RecursionError):
            signals.phase = "deaf"
            _acceptance_refusal(Refusal("cannot complete the acceptance run.", _STATE_FIX, 1))
            code = 1
        finally:
            signals.phase = "deaf"
            for failure in failures:
                _acceptance_refusal(failure)
            os.umask(previous_mask)
    return 1 if failures else code
