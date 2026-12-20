"""The injectable system-I/O seam for bare-host operations.

Only this module is allowed to call :mod:`subprocess` or perform filesystem
operations for the host path.  Provisioning code can therefore be exercised
against a recording or replaying fixture without requiring root or a Linux
host.  The seam also owns the one advisory lock shared by the ordered backup
and restore commands, and the write-once byte operations the
content-addressed store is built on.
"""

import contextlib
import fcntl
import os
import selectors
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from gideon.host.report import GIDEON_PASSTHROUGH_CHILD

type PathLike = str | os.PathLike[str]
type Command = Sequence[str]
type CompletedText = subprocess.CompletedProcess[str]
type _StreamName = Literal["stdout", "stderr"]
type StreamLine = tuple[_StreamName, str]

_STREAM_STDERR_LIMIT = 4096
_STREAM_TERMINATE_TIMEOUT = 1.0
# exempt: match subprocess's grace period for a child that also received SIGINT.
_STREAM_INTERRUPT_GRACE = 0.25
# exempt: one read from a child's pipe.
_STREAM_READ_SIZE = 64 * 1024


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
    """A child's lines, with returncode and any separately captured stderr set at exhaustion."""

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


class MergedStreamingHost(Host, Protocol):
    """The host operations plus a context-managed read of both child streams."""

    def stream_merged(
        self, argv: Command, *, cwd: PathLike, env: Mapping[str, str] | None = None,
    ) -> contextlib.AbstractContextManager[CommandStream[str]]: ...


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
        if passthrough:
            # The child writes to the same descriptors; anything this process has
            # buffered must land first or the rows interleave out of order.
            sys.stdout.flush()
            sys.stderr.flush()
            env = {**(os.environ if env is None else env), GIDEON_PASSTHROUGH_CHILD: "1"}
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

    def chmod(self, path: PathLike, mode: int) -> None:
        os.chmod(path, mode)

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        os.chown(path, uid, gid)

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
