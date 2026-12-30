"""The injectable system-I/O seam for bare-host operations.

Only this module is allowed to call :mod:`subprocess` or perform filesystem
operations for the host path.  Provisioning code can therefore be exercised
against a recording or replaying fixture without requiring root or a Linux
host.  The seam also owns the one advisory lock shared by the ordered backup
and restore commands, and the write-once byte operations the
content-addressed store is built on.
"""

import codecs
import contextlib
import errno
import fcntl
import os
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import termios
import time
from collections import deque
from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from gideon.host.report import GIDEON_PASSTHROUGH_CHILD

type PathLike = str | os.PathLike[str]
type Command = Sequence[str]
type CompletedText = subprocess.CompletedProcess[str]
type _StreamName = Literal["stdout", "stderr"]
type StreamLine = tuple[_StreamName, str]
type TerminalEvent = tuple[Literal["screen", "plain"], str]

_PLAIN_COPY_FD = "GIDEON_PLAIN_COPY_FD"
# The plain-copy descriptor a passthrough child inherits, held while plain_copy has it; module state
# rather than a context variable, so a passthrough child started from a worker thread still gets it.
_passthrough_copy: int | None = None
_STREAM_STDERR_LIMIT = 4096
_STREAM_TERMINATE_TIMEOUT = 1.0
# exempt: match subprocess's grace period for a child that also received SIGINT.
_STREAM_INTERRUPT_GRACE = 0.25
# exempt: one read from a child's pipe.
_STREAM_READ_SIZE = 64 * 1024
# exempt: the live line's redraw interval, in seconds.
_TERMINAL_WAIT = 0.1


class Host(Protocol):
    """The system operations used by the bare-host implementation."""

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
    ) -> CompletedText: ...

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str: ...

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None: ...

    def exists(self, path: PathLike) -> bool: ...

    def listdir(self, path: PathLike) -> list[str]: ...

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None: ...

    def stat(self, path: PathLike) -> os.stat_result: ...

    def chmod(self, path: PathLike, mode: int) -> None: ...

    def chown(self, path: PathLike, uid: int, gid: int) -> None: ...

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None: ...

    def geteuid(self) -> int: ...


class LstatHost(Host, Protocol):
    """The host operations plus stat that inspects a symbolic link itself."""

    def lstat(self, path: PathLike) -> os.stat_result: ...


class LchownHost(Host, Protocol):
    """Re-own a symbolic link itself without touching its referent."""

    def lchown(self, path: PathLike, uid: int, gid: int) -> None: ...


@dataclass(frozen=True, slots=True)
class WalkDirectory:
    descriptor: int
    stat: os.stat_result
    mount_id: int


@dataclass(frozen=True, slots=True)
class WalkEntry:
    name: bytes = field(repr=False)
    stat: os.stat_result
    mount_id: int | None


@dataclass(frozen=True, slots=True)
class WalkFile:
    stat: os.stat_result
    mount_id: int
    pieces: Iterator[bytes] = field(repr=False)


class WalkHost(LstatHost, Protocol):
    """Walk from a pinned folder. The caller checks each open before listing or reading."""

    def access_acl(self, path: PathLike) -> bytes | None: ...

    def open_directory(self, path: PathLike) -> WalkDirectory: ...

    def open_directory_at(self, parent: WalkDirectory, name: bytes) -> WalkDirectory: ...

    def list_directory(
        self, directory: WalkDirectory, *, stopped: Callable[[], bool] | None = None,
    ) -> list[WalkEntry]:
        """List every entry, or return early with a partial list once *stopped* answers true."""

    def open_file_at(
        self, parent: WalkDirectory, name: bytes, piece_size: int,
    ) -> contextlib.AbstractContextManager[WalkFile]: ...

    def close_directory(self, directory: WalkDirectory) -> None: ...


class LockingHost(Host, Protocol):
    """The host operations plus the shared advisory lock pair."""

    def take_lock(self, path: PathLike, record: str) -> str | None:
        """Return ``None`` when *path* is taken, else the holder's record."""

    def release_lock(self, path: PathLike) -> None:
        """Release *path* by closing its descriptor; never unlink the file."""


@runtime_checkable
class ReadBytesHost(Host, Protocol):
    """The host operations including read-only byte access."""

    def read_bytes(self, path: PathLike) -> bytes: ...


class BytesHost(ReadBytesHost, Protocol):
    """The host operations for reading and durably creating byte objects."""

    def create_exclusive(self, path: PathLike, data: bytes, *, mode: int) -> bool:
        """Create *path* once; return whether this call created it."""

    def sync_directory(self, path: PathLike) -> None:
        """Flush a directory's entries to disk."""


class WritableBytesHost(BytesHost, Protocol):
    """The host operations for writing arbitrary bytes by rename."""

    def write_bytes(self, path: PathLike, data: bytes, *, mode: int = 0o644) -> None: ...


class StreamingReadBytesHost(ReadBytesHost, Protocol):
    """Read an open byte object in bounded pieces."""

    def read_pieces(self, path: PathLike, piece_size: int) -> Generator[bytes, None, None]: ...


class StreamingBytesHost(BytesHost, Protocol):
    """Stage a byte stream and publish it through an exclusive link."""

    def staged_bytes(
        self, directory: PathLike, pieces: Iterable[bytes], *, mode: int,
    ) -> contextlib.AbstractContextManager[Path]: ...

    def link_exclusive(self, source: PathLike, target: PathLike) -> bool:
        """Link the staged file once, returning whether the link was created."""


class CommandStream[Line](Iterator[Line]):
    """A child's output, with returncode and any separately captured stderr set at exhaustion."""

    def __init__(
        self, lines: Iterator[Line], finish: Callable[[], tuple[int, str]]
    ) -> None:
        self._lines = lines
        self._finish = finish
        self.returncode: int | None = None
        self.stderr = ""

    def __next__(self) -> Line:
        if self.returncode is not None:
            raise StopIteration
        try:
            return next(self._lines)
        except StopIteration:
            self.returncode, self.stderr = self._finish()
            raise


class StreamingHost(Host, Protocol):
    """The host operations plus a context-managed read of a child's stdout."""

    def stream(self, argv: Command) -> contextlib.AbstractContextManager[CommandStream[str]]: ...


class BoundedOutputHost(Host, Protocol):
    """The host operations plus a fixed byte bound on a child's reply."""

    def run_bounded(
        self, argv: Command, *, input: bytes, limit: int, timeout: float,
    ) -> subprocess.CompletedProcess[bytes]: ...


class MergedStreamingHost(Host, Protocol):
    """The host operations plus a context-managed read of both child streams."""

    def stream_merged(
        self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None,
    ) -> contextlib.AbstractContextManager[CommandStream[str]]: ...


class TerminalStreamingHost(Host, Protocol):
    """The host operations plus a child's terminal output and plain copy."""

    def stream_terminal(
        self, argv: Command, *, cwd: PathLike, window: Callable[[], tuple[int, int]],
        env: Mapping[str, str] | None = None,
    ) -> contextlib.AbstractContextManager[CommandStream[TerminalEvent]]: ...


class SplitStreamingHost(Host, Protocol):
    """The host operations plus a context-managed read of separate child streams."""

    def stream_split(
        self, argv: Command, *, cwd: PathLike,
    ) -> contextlib.AbstractContextManager[CommandStream[StreamLine]]: ...


class TerminalHost(Host, Protocol):
    """The host operations plus a child with inherited terminal streams."""

    def run_attached(self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None) -> int: ...


class RealHost:
    """The production host operations, advisory lock, and byte-object I/O."""

    def __init__(self) -> None:
        self._lock_descriptors: dict[str, int] = {}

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
    ) -> CompletedText:
        env = _without_plain_copy(env)
        pass_fds: tuple[int, ...] = ()
        if passthrough:
            # The child writes to the same descriptors; anything this process has
            # buffered must land first or the rows interleave out of order.
            sys.stdout.flush()
            sys.stderr.flush()
            child_env = {**(os.environ if env is None else env), GIDEON_PASSTHROUGH_CHILD: "1"}
            descriptor = _passthrough_copy
            if descriptor is not None:
                child_env[_PLAIN_COPY_FD] = str(descriptor)
                pass_fds = (descriptor,)
            env = child_env
        try:
            # The one interactive command the menu starts goes through
            # run_attached; every other child keeps the terminal off stdin.
            # With no tty on any descriptor a nested sudo allocates no pty and
            # docker compose exec reads nothing, avoiding the SIGTTIN that
            # stopped an upgrade's readiness probe.
            completed = subprocess.run(
                list(argv),
                check=check,
                input=input,
                stdin=subprocess.DEVNULL if input is None else None,
                capture_output=not passthrough,
                cwd=cwd,
                env=env,
                pass_fds=pass_fds,
                shell=False,
                text=True,
                timeout=timeout,
            )
            if passthrough:
                return subprocess.CompletedProcess(
                    completed.args, completed.returncode, "", ""
                )
            return completed
        except FileNotFoundError:
            # An absent binary is a normal pre-converge state (docker, nvidia-ctk
            # before their steps run); degrade to the shell's 127, never a crash.
            returncode, stderr = _command_not_found(argv)
            result: CompletedText = subprocess.CompletedProcess(
                list(argv), returncode, "", stderr
            )
            if check:
                raise subprocess.CalledProcessError(
                    result.returncode, list(argv), result.stdout, result.stderr
                ) from None
            return result

    def run_bounded(
        self, argv: Command, *, input: bytes, limit: int, timeout: float,
    ) -> subprocess.CompletedProcess[bytes]:
        """Read at most one byte past the reply bound, under one deadline."""

        args = list(argv)
        deadline = time.monotonic() + timeout
        with tempfile.TemporaryFile() as request:
            request.write(input)
            request.seek(0)
            with subprocess.Popen(
                args, stdin=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=_without_plain_copy(None),
            ) as process:
                assert process.stdout is not None
                reply = bytearray()
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0 or not selector.select(remaining):
                                raise subprocess.TimeoutExpired(args, timeout)
                            block = os.read(process.stdout.fileno(), limit - len(reply) + 1)
                            if not block:
                                break
                            reply.extend(block)
                            if len(reply) > limit:
                                raise ValueError("child reply exceeds its byte bound")
                    code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
                    return subprocess.CompletedProcess(args, code, bytes(reply), b"")
                finally:
                    _end_stream_process(process)

    def run_attached(self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None) -> int:
        """Run a child with the caller's stdin, stdout, and stderr."""

        sys.stdout.flush()
        sys.stderr.flush()
        args = list(argv)
        try:
            process = subprocess.Popen(args, cwd=cwd, env=env)
        except FileNotFoundError as exc:
            if exc.filename != args[0]:
                raise
            code, message = _command_not_found(args)
            print(message, file=sys.stderr)
            return code

        while True:
            try:
                return process.wait()
            except KeyboardInterrupt:
                # The child shares the terminal and handles its own interrupt.
                continue

    @contextlib.contextmanager
    def stream(self, argv: Command) -> Iterator[CommandStream[str]]:
        args = list(argv)
        with tempfile.TemporaryFile() as stderr:
            try:
                process = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=stderr,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError:
                yield CommandStream(iter(()), lambda: _command_not_found(args))
                return

            def finish() -> tuple[int, str]:
                returncode = process.wait()
                stderr.seek(0)
                return returncode, stderr.read(_STREAM_STDERR_LIMIT).decode(
                    "utf-8", errors="replace"
                )

            with process:
                assert process.stdout is not None
                try:
                    yield CommandStream(process.stdout, finish)
                finally:
                    _end_stream_process(process)

    @contextlib.contextmanager
    def stream_merged(
        self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None,
    ) -> Iterator[CommandStream[str]]:
        """Read a child's stdout and stderr from one pipe in the order written."""

        args = list(argv)
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
                shell=False,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            if exc.filename != args[0]:
                raise
            returncode, message = _command_not_found(args)
            yield CommandStream(iter((f"{message}\n",)), lambda: (returncode, ""))
            return

        with process:
            assert process.stdout is not None
            try:
                yield CommandStream(process.stdout, lambda: (process.wait(), ""))
            finally:
                _end_stream_process(process)

    @contextlib.contextmanager
    def stream_terminal(
        self, argv: Command, *, cwd: PathLike, window: Callable[[], tuple[int, int]],
        env: Mapping[str, str] | None = None,
    ) -> Iterator[CommandStream[TerminalEvent]]:
        """Read a child's screen chunks and plain lines until both streams end."""

        args = list(argv)
        opened = _open_terminal(window)
        if opened is None:
            # With no terminal to draw on, the run is plain and whole: each line is both outputs.
            with self.stream_merged(args, cwd=cwd, env=_without_plain_copy(env)) as merged:
                def finish() -> tuple[int, str]:
                    assert merged.returncode is not None
                    return merged.returncode, merged.stderr

                yield CommandStream(_BothOutputs(merged), finish)
            return

        master, slave, size = opened
        with contextlib.ExitStack() as resources:
            resources.callback(os.close, master)
            with contextlib.ExitStack() as child_ends:
                child_ends.callback(os.close, slave)
                plain_read, plain_write = os.pipe()
                resources.callback(os.close, plain_read)
                child_ends.callback(os.close, plain_write)
                child_env = {**(os.environ if env is None else env), _PLAIN_COPY_FD: str(plain_write)}
                try:
                    process = subprocess.Popen(
                        args, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                        cwd=cwd, env=child_env, pass_fds=(plain_write,),
                    )
                    resources.callback(_end_stream_process, process)
                except FileNotFoundError as exc:
                    if exc.filename != args[0]:
                        raise
                    process = None

            if process is None:
                returncode, message = _command_not_found(args)
                yield CommandStream(iter(_terminal_events(f"{message}\n")), lambda: (returncode, ""))
                return

            selector = resources.enter_context(selectors.DefaultSelector())
            reader = _TerminalReader(selector, master, plain_read, window, size)
            yield CommandStream(reader, lambda: (process.wait(), ""))

    @contextlib.contextmanager
    def stream_split(self, argv: Command, *, cwd: PathLike) -> Iterator[CommandStream[StreamLine]]:
        """Read a child's lines with their stream names, giving stdout priority."""

        sys.stdout.flush()
        sys.stderr.flush()
        args = list(argv)
        try:
            process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        except FileNotFoundError as exc:
            if exc.filename != args[0]:
                raise
            returncode, message = _command_not_found(args)
            missing: StreamLine = ("stderr", f"{message}\n")
            yield CommandStream(iter((missing,)), lambda: (returncode, ""))
            return

        waiting_for_exit = False

        def finish() -> tuple[int, str]:
            nonlocal waiting_for_exit
            waiting_for_exit = True
            return process.wait(), ""

        with process:
            try:
                assert process.stdout is not None and process.stderr is not None
                with contextlib.closing(_split_lines(process.stdout.fileno(), process.stderr.fileno())) as lines:
                    yield CommandStream(lines, finish)
            except KeyboardInterrupt:
                # Popen.wait has already given the child its grace period if it was interrupted there.
                if not waiting_for_exit:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=_STREAM_INTERRUPT_GRACE)
                raise
            finally:
                _end_stream_process(process)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        return Path(path).read_text(encoding=encoding)

    def read_bytes(self, path: PathLike) -> bytes:
        return Path(path).read_bytes()

    def read_pieces(self, path: PathLike, piece_size: int) -> Generator[bytes, None, None]:
        with Path(path).open("rb") as handle:
            while piece := handle.read(piece_size):
                yield piece

    def write_bytes(self, path: PathLike, data: bytes, *, mode: int = 0o644) -> None:
        """Write bytes through a same-directory temporary and rename."""

        target = Path(path)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, mode)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            if descriptor != -1:
                os.close(descriptor)
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            raise

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        """Write *text* through a same-directory temporary and rename."""

        target = Path(path)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent
        )
        temporary = Path(temporary_name)
        try:
            os.chmod(temporary, mode)
            with os.fdopen(descriptor, "w", encoding=encoding) as handle:
                descriptor = -1
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            if descriptor != -1:
                os.close(descriptor)
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            raise

    @contextlib.contextmanager
    def staged_bytes(
        self, directory: PathLike, pieces: Iterable[bytes], *, mode: int, prefix: str = ".stage.",
    ) -> Iterator[Path]:
        """Yield a durable temporary file, removing its name on every exit."""

        descriptor, temporary_name = tempfile.mkstemp(
            prefix=prefix, dir=directory,
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                for piece in pieces:
                    if handle.write(piece) != len(piece):
                        raise OSError("short staged write")
                handle.flush()
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
            yield temporary
        finally:
            try:
                if descriptor != -1:
                    os.close(descriptor)
            finally:
                temporary.unlink(missing_ok=True)

    def link_exclusive(self, source: PathLike, target: PathLike) -> bool:
        try:
            os.link(source, target)
        except FileExistsError:
            return False
        return True

    def create_exclusive(self, path: PathLike, data: bytes, *, mode: int) -> bool:
        """Write through a same-directory temporary and hard-link it into place.

        A link refuses an existing path where a rename would replace it, so an
        existing file is never touched.  The directory is flushed on both
        outcomes.
        """

        target = Path(path)
        with self.staged_bytes(target.parent, (data,), mode=mode, prefix=f".{target.name}.") as temporary:
            created = self.link_exclusive(temporary, target)
        self.sync_directory(target.parent)
        return created

    def sync_directory(self, path: PathLike) -> None:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def exists(self, path: PathLike) -> bool:
        return Path(path).exists()

    def listdir(self, path: PathLike) -> list[str]:
        return os.listdir(os.fspath(path))

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        Path(path).unlink(missing_ok=missing_ok)

    def rmtree(self, path: PathLike) -> None:
        shutil.rmtree(path)

    def stat(self, path: PathLike) -> os.stat_result:
        return os.stat(path)

    def lstat(self, path: PathLike) -> os.stat_result:
        return os.lstat(path)

    def access_acl(self, path: PathLike) -> bytes | None:
        """Read the access ACL without following a link.

        Absence is the kernel's ENODATA, or EOPNOTSUPP from a file system that
        holds no ACL at all; any other error is unknown and is raised.
        """

        try:
            return os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
        except OSError as error:
            if error.errno in (errno.ENODATA, errno.EOPNOTSUPP):
                return None
            raise OSError(error.errno, "cannot inspect the access ACL") from None

    def open_directory(self, path: PathLike) -> WalkDirectory:
        # O_NOFOLLOW covers only the final component of each open.
        if not os.fspath(path):
            raise ValueError("empty folder name")
        parts = Path(path).parts or (".",)
        with contextlib.ExitStack() as parents:
            parent = None
            for part in parts[:-1]:
                parent = _walk_open(part, os.O_PATH | os.O_DIRECTORY, parent)
                parents.callback(os.close, parent)
            return _walk_directory(parts[-1], parent)

    def open_directory_at(self, parent: WalkDirectory, name: bytes) -> WalkDirectory:
        _check_walk_name(name)
        return _walk_directory(name, parent.descriptor)

    def list_directory(
        self, directory: WalkDirectory, *, stopped: Callable[[], bool] | None = None,
    ) -> list[WalkEntry]:
        entries = []
        for decoded in os.listdir(directory.descriptor):
            if stopped is not None and stopped():
                break
            name = os.fsencode(decoded)
            # O_PATH with O_NOFOLLOW pins even a link itself. Its fstat is
            # the lstat and refers to the same object as the mount reading.
            try:
                descriptor = _walk_open(name, os.O_PATH, directory.descriptor)
            except FileNotFoundError:
                continue  # removed since the listing: nothing is left to record
            try:
                info = os.fstat(descriptor)
                mount_id = None if stat.S_ISLNK(info.st_mode) else _mount_id(descriptor)
                entries.append(WalkEntry(name, info, mount_id))
            finally:
                os.close(descriptor)
        return entries

    @contextlib.contextmanager
    def open_file_at(self, parent: WalkDirectory, name: bytes, piece_size: int) -> Iterator[WalkFile]:
        _check_walk_name(name)
        if piece_size <= 0:
            raise ValueError("invalid read piece size")
        # The entry may have become a device or a pipe since the listing, and
        # opening one for reading can act on it, so only a regular file is
        # reopened for reading, through the pinned descriptor itself.
        pinned = _walk_open(name, os.O_PATH, parent.descriptor)
        try:
            info = os.fstat(pinned)
            if stat.S_ISLNK(info.st_mode):
                raise OSError(errno.ELOOP, "unable to open walk entry")
            mount_id = _mount_id(pinned)
            if not stat.S_ISREG(info.st_mode):
                yield WalkFile(info, mount_id, iter(()))
                return
            descriptor = _walk_reopen(pinned)
            try:
                with contextlib.closing(_walk_pieces(descriptor, piece_size)) as pieces:
                    yield WalkFile(info, mount_id, pieces)
            finally:
                os.close(descriptor)
        finally:
            os.close(pinned)

    def close_directory(self, directory: WalkDirectory) -> None:
        os.close(directory.descriptor)

    def chmod(self, path: PathLike, mode: int) -> None:
        os.chmod(path, mode)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        os.chown(path, uid, gid)

    def lchown(self, path: PathLike, uid: int, gid: int) -> None:
        os.lchown(path, uid, gid)

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        Path(path).mkdir(mode=mode, parents=parents, exist_ok=exist_ok)

    def geteuid(self) -> int:
        return os.geteuid()

    def take_lock(self, path: PathLike, record: str) -> str | None:
        # Root's alone: any process that can open the file can take the flock.
        # os.open's descriptor is non-inheritable, so no child outlives the
        # holder with the lock.
        key = os.fspath(path)
        descriptor = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                return _read_descriptor(descriptor)
            finally:
                os.close(descriptor)
        try:
            os.ftruncate(descriptor, 0)
            os.write(descriptor, record.encode())
        except BaseException:
            os.close(descriptor)
            raise
        self._lock_descriptors[key] = descriptor
        return None

    def release_lock(self, path: PathLike) -> None:
        descriptor = self._lock_descriptors.pop(os.fspath(path), None)
        if descriptor is not None:
            os.close(descriptor)


def _check_walk_name(name: bytes) -> None:
    if name in (b"", b".", b"..") or b"/" in name or b"\x00" in name:
        raise ValueError("invalid directory entry")


def _walk_open(path: PathLike | bytes, flags: int, parent: int | None = None) -> int:
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    except OSError as exc:
        # os.open includes the client's name in both str and repr.
        raise OSError(exc.errno, "unable to open walk entry") from None
    except ValueError:
        raise ValueError("invalid walk entry") from None


def _walk_reopen(pinned: int) -> int:
    # The descriptor's own entry names the pinned inode, never a path again.
    try:
        return os.open(f"/proc/self/fd/{pinned}", os.O_RDONLY | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError as exc:
        raise OSError(exc.errno, "unable to open walk entry") from None


def _walk_directory(path: PathLike | bytes, parent: int | None) -> WalkDirectory:
    descriptor = _walk_open(path, os.O_RDONLY | os.O_DIRECTORY, parent)
    try:
        return WalkDirectory(descriptor, os.fstat(descriptor), _mount_id(descriptor))
    except BaseException:
        os.close(descriptor)
        raise


def _mount_id(descriptor: int) -> int:
    """Linux distinguishes same-device bind mounts by the open descriptor's mount id."""

    try:
        with open(f"/proc/self/fdinfo/{descriptor}", "rb", opener=_walk_open) as info:
            for line in info:
                if line.startswith(b"mnt_id:"):
                    value = line.removeprefix(b"mnt_id:").strip()
                    if value.isdigit():
                        return int(value)
                    break
    except OSError as exc:
        raise OSError(exc.errno, "cannot read mount identity") from None
    raise OSError(errno.EIO, "missing mount identity")


def _walk_pieces(descriptor: int, piece_size: int) -> Generator[bytes, None, None]:
    while piece := os.read(descriptor, piece_size):
        yield piece


@contextlib.contextmanager
def plain_copy(environment: MutableMapping[str, str]) -> Iterator[Callable[[str], None] | None]:
    """Take ownership of the inherited plain-copy pipe for this command."""

    global _passthrough_copy
    descriptor = _writable_pipe_descriptor(environment.pop(_PLAIN_COPY_FD, ""))
    previous, _passthrough_copy = _passthrough_copy, descriptor
    copying = True
    try:
        if descriptor is None:
            yield None
            return

        def copy(text: str) -> None:
            nonlocal copying
            if copying:
                remaining = memoryview(text.encode("utf-8", errors="replace"))
                try:
                    while remaining:
                        remaining = remaining[os.write(descriptor, remaining):]
                except OSError:
                    copying = False

        yield copy
    finally:
        copying = False
        _passthrough_copy = previous
        if descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(descriptor)


def _writable_pipe_descriptor(value: str) -> int | None:
    try:
        descriptor = int(value)
        if descriptor > 2 and stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            access = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
            if access in (os.O_WRONLY, os.O_RDWR):
                return descriptor
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _open_terminal(window: Callable[[], tuple[int, int]]) -> tuple[int, int, tuple[int, int]] | None:
    """A pseudo-terminal at the window's size with output processing off, or None when none can be had."""

    try:
        master, slave = os.openpty()
    except OSError:
        return None
    try:
        columns, rows = window()
        termios.tcsetwinsize(slave, (rows, columns))
        attributes = termios.tcgetattr(slave)
        # The person's terminal alone turns a newline into a carriage return and newline.
        attributes[1] &= ~termios.OPOST
        termios.tcsetattr(slave, termios.TCSANOW, attributes)
    except BaseException as exc:
        os.close(master)
        os.close(slave)
        if isinstance(exc, OSError | termios.error):
            return None
        raise
    return master, slave, (columns, rows)


def _without_plain_copy(environment: Mapping[str, str] | None) -> Mapping[str, str] | None:
    values = os.environ if environment is None else environment
    if _PLAIN_COPY_FD not in values:
        return environment
    child_env = dict(values)
    child_env.pop(_PLAIN_COPY_FD)
    return child_env


def _command_not_found(argv: Command) -> tuple[int, str]:
    return 127, f"{argv[0]}: command not found"


def _end_stream_process(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
    """Terminate a live child, escalating to kill if it does not exit."""

    if process.poll() is None:
        try:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=_STREAM_TERMINATE_TIMEOUT)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _terminal_events(line: str) -> tuple[TerminalEvent, TerminalEvent]:
    return ("screen", line), ("plain", line)


class _BothOutputs(Iterator[TerminalEvent]):
    """Each merged line as both outputs, still readable after an interrupt between lines."""

    def __init__(self, lines: Iterator[str]) -> None:
        self._lines = lines
        self._pending: deque[TerminalEvent] = deque()

    def __next__(self) -> TerminalEvent:
        if not self._pending:
            self._pending.extend(_terminal_events(next(self._lines)))
        return self._pending.popleft()


class _TerminalReader(Iterator[TerminalEvent]):
    """Drain the PTY and pipe while keeping the reader usable after an interrupt."""

    def __init__(
        self, selector: selectors.BaseSelector, master: int, plain_read: int,
        window: Callable[[], tuple[int, int]], size: tuple[int, int],
    ) -> None:
        self._selector = selector
        self._master = master
        self._window = window
        self._size = size
        self._screen_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._plain_buffer = bytearray()
        self._pending: deque[TerminalEvent] = deque()
        for descriptor in (master, plain_read):
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ)

    def __next__(self) -> TerminalEvent:
        while not self._pending:
            if not self._selector.get_map():
                raise StopIteration
            ready = self._selector.select(_TERMINAL_WAIT)
            self._resize()
            for key, _ in ready:
                self._read(key.fd)
        return self._pending.popleft()

    def _resize(self) -> None:
        with contextlib.suppress(OSError, termios.error):
            columns, rows = self._window()
            if (columns, rows) != self._size:
                termios.tcsetwinsize(self._master, (rows, columns))
                self._size = columns, rows

    def _read(self, descriptor: int) -> None:
        screen = descriptor == self._master
        try:
            chunk = os.read(descriptor, _STREAM_READ_SIZE)
        except BlockingIOError:
            return
        except OSError as exc:
            if not screen or exc.errno != errno.EIO:
                raise
            chunk = b""

        if not chunk:
            self._selector.unregister(descriptor)
        if screen:
            text = self._screen_decoder.decode(chunk, final=not chunk)
            if text:
                self._pending.append(("screen", text))
        elif chunk:
            *lines, fragment = chunk.split(b"\n")
            for line in lines:
                self._plain_buffer.extend(line)
                text = self._plain_buffer.decode("utf-8", errors="replace")
                self._plain_buffer.clear()
                self._pending.append(("plain", text + "\n"))
            self._plain_buffer.extend(fragment)
        elif self._plain_buffer:
            self._pending.append(("plain", self._plain_buffer.decode("utf-8", errors="replace")))
            self._plain_buffer.clear()


def _split_lines(stdout: int, stderr: int) -> Generator[StreamLine, None, None]:
    """Wait for either pipe, then read stdout again before taking anything from stderr."""

    pending = {stdout: bytearray(), stderr: bytearray()}
    with selectors.DefaultSelector() as selector:
        for descriptor in pending:
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ)
        while pending:
            if not selector.select():
                continue
            # Read stdout even if the scan saw only stderr. Stdout may have become ready during it.
            for descriptor in (stdout, stderr):
                if descriptor not in pending:
                    continue
                try:
                    chunk = os.read(descriptor, _STREAM_READ_SIZE)
                except BlockingIOError:
                    continue
                stream: _StreamName = "stdout" if descriptor == stdout else "stderr"
                buffer = pending[descriptor]
                if chunk:
                    start = 0
                    while (newline := chunk.find(b"\n", start)) != -1:
                        buffer.extend(chunk[start:newline + 1])
                        yield stream, buffer.decode("utf-8", errors="replace")
                        buffer.clear()
                        start = newline + 1
                    buffer.extend(chunk[start:])
                else:
                    selector.unregister(descriptor)
                    del pending[descriptor]
                    if buffer:
                        yield stream, buffer.decode("utf-8", errors="replace")
                break


def _read_descriptor(descriptor: int) -> str:
    """The text behind *descriptor* from offset zero; empty when unreadable."""

    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 4096):
            chunks.append(chunk)
        return b"".join(chunks).decode()
    except (OSError, UnicodeDecodeError):
        return ""
