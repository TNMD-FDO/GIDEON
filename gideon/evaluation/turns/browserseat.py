"""Exclusive production browser seat and the account's between-run cleanup."""

import os
import secrets
import stat
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final, Protocol

from gideon.host import grafana, report, site
from gideon.host.report import Problem
from gideon.host.steps.browserenv import (
    ACCOUNT,
    HOME,
    PYTHON,
    RUN_HOME,
    SEAT_LOCK,
    SESSION_RECORD,
    SHELL,
)
from gideon.host.sysio import Host, LockingHost, LstatHost, PathLike, ReadBytesHost

PRIVATE_HOME: Final = "home"

# exempt: a development tool's child deadline, never a product figure.
_CLEAN_TIMEOUT: Final = 30.0
# exempt: allow a killed process to leave the process table.
_EXIT_WAIT: Final = 3.0
# exempt: cadence of the bounded process-table read.
_POLL: Final = 0.05
_SHARED: Final = ("/tmp", "/var/tmp", "/dev/shm")

# Only the dropped child sees names under the shared roots. It cannot remove
# someone else's entry in a sticky directory even when a concurrent rename
# wins the race between stat and unlink. Never pass a name back to root.
_CLEAR_SHARED: Final = """\
import os, stat, sys

uid, gid = map(int, sys.argv[1:3])
if not uid or os.getresuid() != (uid,) * 3 or os.getresgid() != (gid,) * 3 or os.getgroups():
    sys.exit(1)

def writable(entry):
    # The account writes only in its own directories, its group's, or open ones.
    mode = entry.st_mode
    return entry.st_uid == uid or mode & 0o002 or (entry.st_gid == gid and mode & 0o020)

def clear(fd):
    for name in os.listdir(fd):
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except (FileNotFoundError, PermissionError):
            # Another account's entry went or cannot be searched; none is ours.
            continue
        owned = entry.st_uid == uid
        if stat.S_ISDIR(entry.st_mode):
            if not writable(entry):
                continue
            try:
                sub = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                if owned:
                    raise
                continue
            try:
                clear(sub)
            finally:
                os.close(sub)
            if owned:
                os.rmdir(name, dir_fd=fd)
        elif owned:
            os.unlink(name, dir_fd=fd)

for path in sys.argv[3:]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        clear(fd)
    finally:
        os.close(fd)
"""

# Only the root-owned parent is stable. Pin it by descriptor and use the
# standard library's fd-relative tree removal even for a planted directory.
_CLEAR_HOME: Final = """\
import os, shutil, stat, sys

fd = os.open(sys.argv[1], os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    home = os.fstat(fd)
    if (home.st_dev, home.st_ino) != tuple(map(int, sys.argv[2:])) or not shutil.rmtree.avoids_symlink_attacks:
        sys.exit(1)
    for name in os.listdir(fd):
        if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)
    if os.listdir(fd):
        sys.exit(1)
finally:
    os.close(fd)
"""


class SeatHost(LstatHost, LockingHost, ReadBytesHost, Protocol):
    """The production harness locks the seat and copies the binary trust store."""

    def write_bytes(self, path: PathLike, data: bytes, *, mode: int = 0o644) -> None: ...


class SeatFailure(Exception):
    """A browser row's safe failure and repair, including at close."""

    def __init__(self, detail: str, fix: str = "") -> None:
        super().__init__(detail)
        self.problem = Problem(detail, fix or f"Run {report.command('host provision --only browser-env')}, then retry.")


def identity(host: Host) -> tuple[int, int]:
    """Only the provisioned non-root account may be the subject of a kill or a drop."""
    try:
        result = host.run(["getent", "passwd", ACCOUNT], timeout=_CLEAN_TIMEOUT)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise SeatFailure(f"cannot inspect {ACCOUNT}") from exc
    if result.returncode:
        raise SeatFailure(f"lookup of {ACCOUNT} failed (exit {result.returncode})")
    fields = result.stdout.removesuffix("\n").split(":")
    if (len(fields) != 7 or fields[0] != ACCOUNT or fields[5:] != [str(HOME), SHELL]
            or any(not value.isdecimal() or len(value) > 10 or not 0 < int(value) < 2**32 - 1
                   for value in fields[2:4])):
        raise SeatFailure(f"browser account {ACCOUNT} is missing or incorrect")
    return int(fields[2]), int(fields[3])


def _empty(host: Host, uid: int) -> None:
    """pgrep's one means no match. A failed reader cannot certify an empty seat."""
    deadline = time.monotonic() + _EXIT_WAIT
    while True:
        result = host.run(["/usr/bin/pgrep", "--euid", str(uid)], timeout=_CLEAN_TIMEOUT)
        if result.returncode == 1 and not result.stdout and not result.stderr:
            return
        if result.returncode or result.stderr or time.monotonic() >= deadline:
            raise SeatFailure(f"cannot confirm that {ACCOUNT} has no processes")
        time.sleep(_POLL)


def _clear(host: SeatHost, uid: int, gid: int) -> None:
    killed = host.run(["/usr/bin/pkill", "--signal", "KILL", "--euid", str(uid)], timeout=_CLEAN_TIMEOUT)
    # pkill also exits one when there was nothing to signal. Always read back.
    if killed.returncode not in (0, 1) or killed.stderr:
        raise SeatFailure(f"cannot end the processes of {ACCOUNT}")
    _empty(host, uid)
    try:
        shared = host.run([
            "/usr/bin/setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--no-new-privs",
            PYTHON, "-I", "-S", "-c", _CLEAR_SHARED, str(uid), str(gid), *_SHARED,
        ], env={}, cwd="/", timeout=_CLEAN_TIMEOUT)
    finally:
        _empty(host, uid)
    if shared.returncode:
        raise SeatFailure(f"shared temporary cleanup failed (exit {shared.returncode})")

    try:
        home = host.lstat(RUN_HOME)
    except FileNotFoundError:
        host.mkdir(RUN_HOME, mode=0o755)
        host.chown(RUN_HOME, 0, 0)
        host.chmod(RUN_HOME, 0o755)
        home = host.lstat(RUN_HOME)
    if (not stat.S_ISDIR(home.st_mode) or stat.S_IMODE(home.st_mode) != 0o755
            or home.st_uid != 0 or home.st_gid != 0):
        raise SeatFailure(f"{RUN_HOME} must be a root-owned directory at 0755")
    cleared = host.run([
        PYTHON, "-I", "-S", "-c", _CLEAR_HOME, str(RUN_HOME), str(home.st_dev), str(home.st_ino),
    ], env={}, cwd="/", timeout=_CLEAN_TIMEOUT)
    if cleared.returncode:
        raise SeatFailure(f"private browser cleanup failed (exit {cleared.returncode})")
    if host.listdir(RUN_HOME):
        raise SeatFailure("the private browser run home is not empty")


def _end_recorded_session(host: Host, admin: grafana.Administrator[grafana.Client], token_id: int) -> None:
    grafana.end_session(admin, token_id)
    host.unlink(SESSION_RECORD)


@contextmanager
def board_session(host: Host, admin: grafana.Administrator[grafana.Client]) -> Iterator[grafana.BrowserSession]:
    """Under the seat lock, record the id before the driver receives the cookie."""

    session = grafana.sign_in(admin)
    try:
        host.write_text(SESSION_RECORD, f"{session.token_id}\n", mode=0o600)
    except OSError:
        grafana.end_session(admin, session.token_id)
        raise
    try:
        yield session
    finally:
        _end_recorded_session(host, admin, session.token_id)


def end_stale_grafana_session(host: LstatHost) -> None:
    """Confirm a killed harness's session is gone before starting the driver."""

    try:
        info = host.lstat(SESSION_RECORD)
    except FileNotFoundError:
        return
    if info.st_mode != stat.S_IFREG | 0o600 or info.st_uid or info.st_nlink != 1:
        raise SeatFailure("unsafe Grafana session record")
    value = host.read_text(SESSION_RECORD).removesuffix("\n")
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or value.startswith("0"):
        raise SeatFailure("invalid Grafana session record")
    loaded = site.load_site(Path("/etc/gideon/site.yaml"), host=host)
    if loaded.errors or loaded.config is None:
        raise SeatFailure("cannot read the site for Grafana session cleanup", "Correct /etc/gideon/site.yaml, then retry.")
    admin = grafana.administrator(host, loaded.config.hostname)
    if isinstance(admin, Problem):
        raise SeatFailure(admin.problem, admin.fix)
    try:
        _end_recorded_session(host, admin, int(value))
    except grafana.GrafanaError as exc:
        raise SeatFailure(exc.problem, exc.fix) from exc


@contextmanager
def _operation() -> Iterator[None]:
    """Translate host failures alone. Never mistake a driver error for a seat failure."""
    try:
        yield
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise SeatFailure("cannot confirm browser seat cleanup") from exc


def _protected_directory(host: SeatHost, path: Path, fix: str = "") -> bool:
    """False when absent. A link, another owner, or a group or other write bit refuses."""
    try:
        info = host.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise SeatFailure("the browser trust store is not under protected root-owned directories", fix)
    return True


def _store_present(host: SeatHost, home: Path, store: Path, fix: str) -> bool:
    """Walk from the home down, so no component of the store's path can be a link."""
    if not _protected_directory(host, home):
        return False
    path = home
    for part in store.parts:
        path /= part
        if not _protected_directory(host, path, fix):
            return False
    return True


def store_fix(home: Path, store: Path) -> str:
    """The provision step repairs the home; only the trust step rebuilds the store.

    The fix names the entry directly under the checked home, never a path through a link.
    """
    return f"Remove {home / store.parts[0]} with sudo, then rerun with --trust-ca, which rebuilds the store."


def _copy_store(host: SeatHost, run: Path, home: Path, store: Path, uid: int, gid: int) -> None:
    """Chromium needs a writable NSS database, so only the run's copy changes hands."""
    destination = run / PRIVATE_HOME
    host.mkdir(destination, mode=0o700)
    directories = [destination]
    source = home / store
    fix = store_fix(home, store)
    if _store_present(host, home, store, fix):
        for part in store.parts:
            destination /= part
            host.mkdir(destination, mode=0o700)
            directories.append(destination)
        for name in sorted(host.listdir(source)):
            info = host.lstat(source / name)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid or info.st_mode & 0o022):
                raise SeatFailure("the browser trust store contains an unsafe file", fix)
            target = destination / name
            host.write_bytes(target, host.read_bytes(source / name), mode=0o600)
            host.chmod(target, 0o600)
            host.chown(target, uid, gid)
    for path in reversed(directories):
        host.chmod(path, 0o700)
        host.chown(path, uid, gid)


@contextmanager
def hold(host: SeatHost, home: Path, store: Path) -> Iterator[Path]:
    """Clear before yielding a private run directory and again before unlocking."""
    with _operation():
        holder = host.take_lock(SEAT_LOCK, f"{os.getpid()}\n")
    if holder is not None:
        raise SeatFailure("the browser seat is busy", "Wait for the other browser run to finish, then retry.")
    try:
        with _operation():
            uid, gid = identity(host)
            _clear(host, uid, gid)
            end_stale_grafana_session(host)
        try:
            with _operation():
                run = RUN_HOME / secrets.token_hex(16)
                host.mkdir(run, mode=0o700)
                host.chmod(run, 0o700)
                _copy_store(host, run, home, store, uid, gid)
                host.chown(run, uid, gid)
                details = host.lstat(run)
                if (not stat.S_ISDIR(details.st_mode) or stat.S_IMODE(details.st_mode) != 0o700
                        or details.st_uid != uid or details.st_gid != gid):
                    raise SeatFailure("browser run directory is not private")
            yield run
        finally:
            with _operation():
                _clear(host, uid, gid)
    finally:
        with _operation():
            host.release_lock(SEAT_LOCK)
