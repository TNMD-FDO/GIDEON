"""Serve one isolated parse at a time over a Unix stream socket."""

import ctypes
import errno
import hashlib
import io
import json
import os
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import BinaryIO, Literal, Protocol

from . import protocol
from .child import CHILD_STATUS, INPUT_FILE, LIMITS_FILE, OUTPUT_FILE
from .limits import (
    PEER_CEILING,
    SCRATCH_ENTRIES,
    STALL_SECONDS,
    STOP_DRAIN_SECONDS,
    WATCH_SECONDS,
    Limits,
)
from .readers import READERS
from .settings import (
    HUB_OFFLINE_ENV,
    HUB_OFFLINE_VALUE,
    MODEL_SNAPSHOTS_ENV,
    ModelSnapshot,
    write_model_snapshots,
)
from .watch import CgroupCounters, Watch, hold_own_counters, scratch_usage


def protect_server() -> None:
    """Refuse startup unless the server is protected and adopts orphans."""

    # The mark below closes the server's own write counter to a new open.
    hold_own_counters()
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    prctl.restype = ctypes.c_int
    # exempt: Linux prctl operation numbers and their enabling values.
    for option, value, name in (
        (4, 0, "PR_SET_DUMPABLE"),
        (36, 1, "PR_SET_CHILD_SUBREAPER"),
    ):
        if prctl(option, value, 0, 0, 0) != 0:
            raise OSError(
                ctypes.get_errno(),
                f"parse {name} failed. Fix: check kernel and runtime permissions for prctl.",
            )


def _clear_paths(
    roots: Sequence[Path], keep: Mapping[Path, int], socket_path: Path | None
) -> None:
    """Empty dedicated writable directories without following reader-created links."""

    pending = [(path, False) for path in roots]
    while pending:
        path, visited = pending.pop()
        if visited:
            path.rmdir()
            continue
        if path == socket_path:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path in keep:
                raise OSError("parse writable directory missing") from None
            continue
        if not stat.S_ISDIR(info.st_mode):
            if path in keep:
                raise OSError("parse writable directory replaced")
            path.unlink()
            continue
        mode = stat.S_IMODE(info.st_mode)
        if path in keep:
            wanted = keep[path]
        else:
            # A reader can remove permissions on a directory it created.
            wanted = mode | stat.S_IRWXU if info.st_uid == os.geteuid() else mode
            pending.append((path, True))
        if mode != wanted:
            path.chmod(wanted, follow_symlinks=False)
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(descriptor) as entries:
                pending.extend((path / entry.name, False) for entry in entries)
        finally:
            os.close(descriptor)


def bind_listener(path: Path, mode: int) -> socket.socket:
    """Remove a leftover socket path and bind the sole service listener."""

    if not stat.S_ISDIR(path.parent.lstat().st_mode):
        raise OSError("parse socket directory replaced")
    _clear_paths((path,), {}, None)
    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listening.bind(str(path))
        path.chmod(mode, follow_symlinks=False)
        listening.listen()
        return listening
    except BaseException:
        listening.close()
        raise


class ProcessWatch(Protocol):
    """Read counters and kill and reap a parse's processes.

    Each watch is created before the child starts, and read once more after
    kill has reaped the child.
    """

    def read(
        self, child: subprocess.Popen[bytes]
    ) -> tuple[protocol.Usage, str | None]: ...

    def kill(self, child: subprocess.Popen[bytes]) -> None: ...


class StopEvent(Protocol):
    def is_set(self) -> bool: ...


def _child_command(target: str) -> Sequence[str]:
    return (sys.executable, "-B", "-m", "gideon.parse.child", target)


def _exit_reason(status: int) -> str | None:
    if status == 0:
        return None
    if status == -signal.SIGXCPU:
        return "cpu"
    if status == -signal.SIGXFSZ:
        return "written"
    return next(
        (reason for reason, code in CHILD_STATUS.items() if code == status), "reader"
    )


def _open_output(scratch: Path, maximum: int) -> tuple[BinaryIO, int]:
    directory = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(
            OUTPUT_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    finally:
        os.close(directory)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > maximum
        ):
            raise ValueError("invalid reader output")
        return os.fdopen(descriptor, "rb"), info.st_size
    except BaseException:
        os.close(descriptor)
        raise


def _response_chunks(
    response: protocol.Response, output: BinaryIO | None
) -> Iterator[bytes]:
    yield protocol.encode_response(response)
    digest = hashlib.sha256()
    remaining = response.output_length
    while remaining:
        assert output is not None
        chunk = output.read(min(io.DEFAULT_BUFFER_SIZE, remaining))
        if not chunk:
            raise OSError("short reader output")
        remaining -= len(chunk)
        digest.update(chunk)
        yield chunk
    yield digest.digest()


@dataclass
class _Request:
    number: int
    reader: str
    workdir: Path
    remaining: int
    started: float
    input: BinaryIO | None
    child: subprocess.Popen[bytes] | None = None
    watch: ProcessWatch | None = None
    usage: protocol.Usage = field(default_factory=protocol.Usage)
    finished: bool = False


@dataclass
class _Peer:
    sock: socket.socket
    last_progress: float
    phase: Literal["header", "go", "input", "running", "response"] = "header"
    buffer: bytearray = field(default_factory=bytearray)
    request: _Request | None = None
    output: BinaryIO | None = None
    reply: Iterator[bytes] | None = None


class ParseServer:
    """Drive all connections and the active parse from one selector loop."""

    def __init__(
        self,
        scratch_root: Path,
        *,
        readers: Mapping[str, str] = READERS,
        limits: Limits | None = None,
        writable_locations: Sequence[Path] | None = None,
        model_snapshots: tuple[ModelSnapshot, ...] = (),
        watch_factory: Callable[[], ProcessWatch] | None = None,
        clock: Callable[[], float] = time.monotonic,
        child_command: Callable[[str], Sequence[str]] = _child_command,
    ) -> None:
        self.scratch_root = Path(os.path.abspath(scratch_root))
        self.writable_locations = tuple(
            dict.fromkeys(
                (
                    self.scratch_root,
                    *(Path(os.path.abspath(path)) for path in writable_locations or ()),
                )
            )
        )
        self.model_snapshots = model_snapshots
        self.readers = readers
        self.limits = limits if limits is not None else Limits()
        self.watch_factory = (
            watch_factory
            if watch_factory is not None
            else (lambda: Watch(self.limits, counters=CgroupCounters.current()))
        )
        self.clock = clock
        self.child_command = child_command
        self._active: _Peer | None = None
        self._peers: dict[socket.socket, _Peer] = {}
        self._number = 0
        self._unusable = False

    def serve(self, listening: socket.socket, stop: StopEvent) -> None:
        name = listening.getsockname()
        if not isinstance(name, str) or not name or name.startswith("\0"):
            raise ValueError("parse requires a filesystem Unix socket")
        self._socket_path = Path(os.path.abspath(name))
        self._listening = listening
        # The filesystem socket inode differs from the listener fd's inode.
        # Pin the filesystem inode so unlinking its name cannot recycle it.
        self._socket_inode = os.open(self._socket_path, os.O_PATH | os.O_NOFOLLOW)
        try:
            info = os.fstat(self._socket_inode)
            if not stat.S_ISSOCK(info.st_mode):
                raise ValueError("parse listener path must be a socket")
            self._socket_mode = stat.S_IMODE(info.st_mode)
            self._serve(stop)
        finally:
            self._listening.close()
            os.close(self._socket_inode)

    def _serve(self, stop: StopEvent) -> None:
        protected = {
            ancestor
            for location in (*self.writable_locations, self._socket_path.parent)
            for ancestor in (location, *location.parents)
            if any(ancestor.is_relative_to(root) for root in self.writable_locations)
        }
        self._directory_modes = {}
        for path in protected:
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("parse writable location must be a directory")
            self._directory_modes[path] = stat.S_IMODE(info.st_mode)
        self._cleanup_roots = tuple(
            path
            for path in self.writable_locations
            if not any(
                path != other and path.is_relative_to(other)
                for other in self.writable_locations
            )
        )
        self._listening.setblocking(False)
        with selectors.DefaultSelector() as self._selector:
            self._selector.register(self._listening, selectors.EVENT_READ)
            self._accepting = True
            if not self._cleanup():
                raise OSError(
                    "parse startup cleanup failed. Fix: check the writable locations and socket directory."
                )
            next_tick = self.clock()
            try:
                while not stop.is_set() and (
                    not self._unusable or self._active is not None
                ):
                    events = self._selector.select(max(0, next_tick - self.clock()))
                    if stop.is_set():
                        break
                    now = self.clock()
                    if now >= next_tick:
                        self._tick(now)
                        next_tick = now + WATCH_SECONDS
                    for key, mask in events:
                        if key.fileobj is self._listening:
                            self._accept(self._listening)
                        elif (
                            isinstance(key.data, _Peer) and key.data.sock in self._peers
                        ):
                            peer = key.data
                            if mask & selectors.EVENT_READ:
                                self._read(peer)
                            if (
                                peer.sock in self._peers
                                and mask & selectors.EVENT_WRITE
                            ):
                                self._send(peer)
            finally:
                active = self._active
                if active is not None:
                    # A stop still tells the connected caller its parse was
                    # cancelled, within a bound, before the connection closes.
                    request = active.request
                    if request is not None and not request.finished:
                        self._finish(active, "cancelled")
                    self._drain(active)
                    self._close(active)
                for peer in tuple(self._peers.values()):
                    self._close(peer)

    @property
    def unusable(self) -> bool:
        """True once a cleanup failed, so the process must exit nonzero."""

        return self._unusable

    def _drain(self, peer: _Peer) -> None:
        if peer.reply is None and not peer.buffer:
            return
        # One deadline for the whole drain, so a slow caller that keeps
        # taking bytes cannot hold the stop past the bound.
        deadline = time.monotonic() + STOP_DRAIN_SECONDS
        try:
            while True:
                if peer.buffer:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    peer.sock.settimeout(remaining)
                    sent = peer.sock.send(peer.buffer)
                    del peer.buffer[:sent]
                    continue
                if peer.reply is None:
                    return
                peer.buffer.extend(next(peer.reply))
        except (OSError, StopIteration):
            return

    def _pause_accepting(self) -> None:
        if self._accepting:
            self._selector.unregister(self._listening)
            self._accepting = False

    def _resume_accepting(self) -> None:
        if not self._accepting and len(self._peers) < PEER_CEILING:
            self._selector.register(self._listening, selectors.EVENT_READ)
            self._accepting = True

    def _accept(self, listening: socket.socket) -> None:
        try:
            sock, _ = listening.accept()
        except BlockingIOError:
            return
        except OSError as exc:
            # Out of descriptors or buffers: stop accepting until a peer
            # closes, leaving new callers in the kernel's backlog.
            if exc.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                self._pause_accepting()
                return
            raise
        sock.setblocking(False)
        peer = _Peer(sock, self.clock())
        self._peers[sock] = peer
        self._selector.register(sock, selectors.EVENT_READ, peer)
        if len(self._peers) >= PEER_CEILING:
            self._pause_accepting()

    def _answer(self, peer: _Peer, reason: str | None, *, parse: bool = False) -> None:
        peer.phase = "go" if parse else "response"
        peer.buffer = bytearray(protocol.encode_answer(reason))
        peer.last_progress = self.clock()
        self._selector.modify(peer.sock, selectors.EVENT_WRITE, peer)

    def _header(self, peer: _Peer) -> None:
        try:
            header = protocol.decode_header(bytes(peer.buffer))
        except ValueError:
            self._answer(peer, "invalid")
            return
        if header.operation is protocol.Operation.PING:
            self._answer(peer, None)
            return
        if self._active is not None:
            self._answer(peer, "busy")
            return
        if header.reader not in self.readers:
            self._answer(peer, "invalid")
            return
        if header.input_length > self.limits.written_bytes:
            self._answer(peer, "written")
            return
        if self._unusable:
            self._answer(peer, "local")
            return
        scratch: Path | None = None
        try:
            scratch = Path(tempfile.mkdtemp(prefix="parse-", dir=self.scratch_root))
            input_file = (scratch / INPUT_FILE).open("xb")
        except OSError:
            if scratch is not None:
                self._cleanup()
            self._answer(peer, "local")
            return
        self._number += 1
        peer.request = _Request(
            self._number,
            header.reader,
            scratch,
            header.input_length,
            self.clock(),
            input_file,
        )
        self._active = peer
        print(
            f"parse: start request={self._number} reader={header.reader}",
            file=sys.stderr,
            flush=True,
        )
        self._answer(peer, None, parse=True)

    def _read(self, peer: _Peer) -> None:
        request = peer.request
        if peer.phase == "header":
            amount = protocol.HEADER_SIZE - len(peer.buffer)
        elif peer.phase == "input":
            assert request is not None
            amount = min(io.DEFAULT_BUFFER_SIZE, request.remaining)
        elif peer.phase == "running":
            amount = 1
        else:
            return
        try:
            chunk = peer.sock.recv(amount)
        except BlockingIOError:
            return
        except OSError:
            self._close(peer)
            return
        if not chunk:
            self._close(peer)
            return
        peer.last_progress = self.clock()
        if peer.phase == "header":
            peer.buffer.extend(chunk)
            if len(peer.buffer) == protocol.HEADER_SIZE:
                self._header(peer)
        elif peer.phase == "input":
            assert request is not None and request.input is not None
            try:
                if request.input.write(chunk) != len(chunk):
                    raise OSError("short input write")
            except OSError:
                self._finish(peer, "local")
                return
            request.remaining -= len(chunk)
            if not request.remaining:
                self._start_child(peer)
        else:
            self._finish(peer, "invalid")

    def _send(self, peer: _Peer) -> None:
        try:
            if not peer.buffer and peer.reply is not None:
                peer.buffer.extend(next(peer.reply))
            if peer.buffer:
                sent = peer.sock.send(peer.buffer)
                if not sent:
                    raise OSError("parse connection closed")
                del peer.buffer[:sent]
                peer.last_progress = self.clock()
        except BlockingIOError:
            return
        except (OSError, StopIteration):
            self._close(peer)
            return
        if peer.buffer:
            return
        if peer.phase == "go":
            peer.phase = "input"
            self._selector.modify(peer.sock, selectors.EVENT_READ, peer)
            assert peer.request is not None
            if not peer.request.remaining:
                self._start_child(peer)
        elif peer.reply is None:
            self._close(peer)

    def _start_child(self, peer: _Peer) -> None:
        request = peer.request
        assert request is not None and request.input is not None
        try:
            request.input.close()
            request.input = None
            (request.workdir / LIMITS_FILE).write_text(
                json.dumps(asdict(self.limits)), encoding="utf-8"
            )
            request.watch = self.watch_factory()
            env = {
                "PATH": os.defpath,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "HOME": str(request.workdir),
                "TMPDIR": str(request.workdir),
                "PYTHONDONTWRITEBYTECODE": "1",
                HUB_OFFLINE_ENV: HUB_OFFLINE_VALUE,
            }
            if self.model_snapshots:
                env[MODEL_SNAPSHOTS_ENV] = write_model_snapshots(self.model_snapshots)
            request.child = subprocess.Popen(
                self.child_command(self.readers[request.reader]),
                cwd=request.workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except (OSError, ValueError):
            self._finish(peer, "local")
            return
        peer.phase = "running"

    def _tick(self, now: float) -> None:
        # Admission paused by resource pressure is retried once a tick, so an
        # idle server with no peer to close still recovers.
        self._resume_accepting()
        for peer in tuple(self._peers.values()):
            request = peer.request
            if request is not None and not request.finished:
                exited = None
                if peer.phase == "running":
                    assert request.child is not None
                    # Keep the leader's PID reserved until its processes have been killed.
                    exited = os.waitid(
                        os.P_PID,
                        request.child.pid,
                        os.WEXITED | os.WNOHANG | os.WNOWAIT,
                    )
                # A child that exited before this tick is never charged the
                # wall bound for the tick's own delay.
                if exited is None and now - request.started >= self.limits.wall_seconds:
                    self._finish(peer, "wall")
                    continue
                if exited is not None:
                    self._finish(peer, None)
                    continue
                reason = self._sample(request)
                if reason is not None:
                    self._finish(peer, reason)
                    continue
                if peer.phase == "running":
                    continue
            if now - peer.last_progress >= STALL_SECONDS:
                self._close(peer)

    def _sample(self, request: _Request) -> str | None:
        reason = None
        peak_scratch = request.usage.peak_scratch_bytes
        if request.child is not None:
            assert request.watch is not None
            try:
                usage, reason = request.watch.read(request.child)
                request.usage = replace(usage, peak_scratch_bytes=peak_scratch)
            except (OSError, ValueError):
                reason = "local"
        try:
            size, entries = scratch_usage(self.writable_locations)
        except (OSError, ValueError):
            return reason or "local"
        request.usage = replace(
            request.usage, peak_scratch_bytes=max(peak_scratch, size)
        )
        if size > self.limits.scratch_bytes or entries > SCRATCH_ENTRIES:
            return reason or "scratch"
        return reason

    def _socket_matches(self) -> bool:
        try:
            current = self._socket_path.lstat()
        except FileNotFoundError:
            return False
        original = os.fstat(self._socket_inode)
        return stat.S_ISSOCK(current.st_mode) and os.path.samestat(original, current)

    def _restore_socket(self) -> None:
        if self._socket_matches():
            self._socket_path.chmod(self._socket_mode, follow_symlinks=False)
            return
        print("parse: socket replaced", file=sys.stderr, flush=True)
        replacement = bind_listener(self._socket_path, self._socket_mode)
        inode: int | None = None
        try:
            replacement.setblocking(False)
            inode = os.open(self._socket_path, os.O_PATH | os.O_NOFOLLOW)
            if self._accepting:
                self._selector.register(replacement, selectors.EVENT_READ)
        except BaseException:
            replacement.close()
            if inode is not None:
                os.close(inode)
            raise
        old, old_inode = self._listening, self._socket_inode
        assert inode is not None
        self._listening, self._socket_inode = replacement, inode
        # Publish the new listener before making the client's old link dead.
        if self._accepting:
            self._selector.unregister(old)
        old.close()
        os.close(old_inode)

    def _cleanup(self) -> bool:
        try:
            _clear_paths(self._cleanup_roots, self._directory_modes, self._socket_path)
            if any(
                not stat.S_ISDIR(path.lstat().st_mode) for path in self._directory_modes
            ):
                raise OSError("parse writable directory replaced")
            self._restore_socket()
        except OSError:
            if not self._unusable:
                print("parse: cleanup failed", file=sys.stderr, flush=True)
            self._unusable = True
            return False
        return True

    def _finish(self, peer: _Peer, reason: str | None, *, respond: bool = True) -> None:
        request = peer.request
        assert request is not None and not request.finished
        if request.child is not None:
            assert request.watch is not None
            request.watch.kill(request.child)
        if request.input is not None:
            try:
                request.input.close()
            except OSError:
                reason = reason or "local"
            request.input = None
        bound = self._sample(request)
        reason = reason or bound
        if request.child is not None:
            assert request.child.returncode is not None
            reason = reason or _exit_reason(request.child.returncode)
        elapsed = self.clock() - request.started
        usage = replace(request.usage, wall_ms=int(elapsed * 1000))
        length = 0
        if reason is None:
            try:
                peer.output, length = _open_output(
                    request.workdir, self.limits.written_bytes
                )
            except (OSError, ValueError):
                reason = "reader"
        if not self._cleanup():
            reason = reason or "local"
        if reason is not None:
            if peer.output is not None:
                peer.output.close()
                peer.output = None
            length = 0
        request.finished = True
        figures = " ".join(f"{key}={value}" for key, value in asdict(usage).items())
        print(
            f"parse: end request={request.number} reader={request.reader} "
            f"reason={reason or 'success'} {figures}",
            file=sys.stderr,
            flush=True,
        )
        if respond:
            peer.reply = _response_chunks(
                protocol.Response(reason, usage, length), peer.output
            )
            peer.phase = "response"
            peer.last_progress = self.clock()
            self._selector.modify(peer.sock, selectors.EVENT_WRITE, peer)

    def _close(self, peer: _Peer) -> None:
        try:
            if peer.request is not None and not peer.request.finished:
                self._finish(peer, "cancelled", respond=False)
            if peer.output is not None:
                peer.output.close()
        finally:
            self._selector.unregister(peer.sock)
            self._peers.pop(peer.sock)
            peer.sock.close()
            if self._active is peer:
                self._active = None
            self._resume_accepting()
