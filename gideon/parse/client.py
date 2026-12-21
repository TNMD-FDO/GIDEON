"""Send a file to the parse service and publish a verified whole output."""

import fcntl
import hashlib
import io
import os
import select
import socket
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Final

from . import protocol
from .limits import REASON_CODES, STALL_SECONDS, WALL_SECONDS

# exempt: a 128-bit key keeps listener-specific Unix socket names short.
_LINK_KEY_BYTES: Final = 16


class ParseFailure(Exception):
    """A content-free failure, admission, and any figures the service returned."""

    def __init__(
        self, reason: str, usage: protocol.Usage | None = None, *, admitted: bool = False
    ) -> None:
        if reason not in REASON_CODES:
            raise ValueError("unknown parse failure reason")
        self.reason = reason
        self.usage = usage
        self.admitted = admitted
        super().__init__(reason)


class _DeadlineExpired(Exception):
    """The caller's time budget has ended."""


class _Deadline:
    """Bound each wait by the time left on the caller's monotonic clock."""

    def __init__(self, at: float | None, clock: Callable[[], float]) -> None:
        self.at = at
        self.clock = clock

    def _remaining(self) -> float | None:
        if self.at is None:
            return None
        remaining = self.at - self.clock()
        if remaining <= 0:
            raise _DeadlineExpired
        return remaining

    def check(self) -> None:
        self._remaining()

    @contextmanager
    def wait(
        self, sock: socket.socket | None = None, *, bound: float | None = None
    ) -> Iterator[float]:
        if bound is None:
            bound = STALL_SECONDS
        remaining = self._remaining()
        limited = remaining is not None and remaining <= bound
        timeout = bound if remaining is None else min(bound, remaining)
        if sock is not None:
            sock.settimeout(timeout)
        try:
            yield timeout
        except TimeoutError:
            # The kernel can return just before the clock reaches the deadline.
            if limited:
                raise _DeadlineExpired from None
            raise


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    descriptor = os.open(
        path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ParseFailure("local")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ParseFailure("busy") from None
        yield
    finally:
        # Keep the lock inode in place so two callers cannot lock different files.
        os.close(descriptor)


def _connect_link(link: Path, deadline: _Deadline) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with deadline.wait(sock):
            sock.connect(str(link))
        return sock
    except BaseException:
        sock.close()
        raise


def _connect(spool_socket: Path, link: Path, deadline: _Deadline) -> socket.socket:
    try:
        linked = link.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(linked.st_mode):
            raise ParseFailure("local")
        try:
            return _connect_link(link, deadline)
        except ConnectionRefusedError:
            link.unlink()
    os.link(spool_socket, link, follow_symlinks=False)
    if not stat.S_ISSOCK(link.lstat().st_mode):
        link.unlink()
        raise ParseFailure("local")
    return _connect_link(link, deadline)


def _receive(
    sock: socket.socket, length: int, deadline: _Deadline, *, bound: float | None = None
) -> bytes:
    data = bytearray()
    while len(data) < length:
        with deadline.wait(sock, bound=bound):
            chunk = sock.recv(length - len(data))
        if not chunk:
            raise ValueError("short parse response")
        data.extend(chunk)
    return bytes(data)


def _send_input(
    sock: socket.socket, source: BinaryIO, length: int, deadline: _Deadline
) -> bool:
    """Send the input, returning False if the server answered before taking it all.

    A bound can end the parse while the input is still arriving; the server
    then answers and reads no more, so the caller reads that answer instead
    of failing on its next write.
    """

    remaining = length
    pending = b""
    while remaining or pending:
        deadline.check()
        if not pending:
            pending = source.read(min(io.DEFAULT_BUFFER_SIZE, remaining))
            if not pending or len(pending) > remaining:
                raise ValueError("input length changed")
            remaining -= len(pending)
        with deadline.wait() as timeout:
            readable, writable, _ = select.select([sock], [sock], [], timeout)
            if readable:
                return False
            if not writable:
                raise TimeoutError("parse input stalled")
        try:
            with deadline.wait(sock):
                sent = sock.send(pending, socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        except (BrokenPipeError, ConnectionResetError):
            return False
        pending = pending[sent:]
    return True


def _verify_end(
    sock: socket.socket, digest: bytes, deadline: _Deadline, *, reset_ends: bool = False
) -> None:
    if _receive(sock, protocol.DIGEST_SIZE, deadline) != digest:
        raise ValueError("invalid parse output digest or length")
    try:
        with deadline.wait(sock):
            trailing = sock.recv(1)
    except ConnectionResetError:
        # A server that ends a parse mid-upload closes with the unread input
        # still queued, and the kernel reports that as a reset once its whole
        # frame has been read; for a failure frame that is its end.
        if not reset_ends:
            raise
        return
    if trailing:
        raise ValueError("invalid parse output digest or length")


def _publish(
    sock: socket.socket, response: protocol.Response, destination: Path, deadline: _Deadline
) -> None:
    staging: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent, prefix=".parse-", delete=False
        ) as file:
            staging = Path(file.name)
            digest = hashlib.sha256()
            remaining = response.output_length
            while remaining:
                chunk = _receive(sock, min(io.DEFAULT_BUFFER_SIZE, remaining), deadline)
                deadline.check()
                if file.write(chunk) != len(chunk):
                    raise OSError("short staging write")
                digest.update(chunk)
                remaining -= len(chunk)
            _verify_end(sock, digest.digest(), deadline)
        deadline.check()
        os.replace(staging, destination)
        staging = None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def parse(
    spool_socket: Path,
    client_directory: Path,
    reader: str,
    source: BinaryIO,
    destination: Path,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> protocol.Usage:
    """Parse the bytes from the source's current position to its end.

    The optional deadline is on the supplied monotonic clock.
    """

    usage: protocol.Usage | None = None
    admitted = False
    timing = _Deadline(deadline, clock)
    try:
        timing.check()
        # Each listener has its own lock and link. Keep the name short for the
        # kernel's Unix socket path limit.
        key = hashlib.blake2b(
            os.fsencode(os.path.abspath(spool_socket)), digest_size=_LINK_KEY_BYTES
        ).hexdigest()
        lock = client_directory / f"{key}.lock"
        link = client_directory / f"{key}.sock"
        with _locked(lock):
            timing.check()
            position = source.tell()
            length = source.seek(0, os.SEEK_END) - position
            source.seek(position)
            try:
                header = protocol.encode_header(
                    protocol.Header(protocol.Operation.PARSE, reader, length)
                )
            except ValueError:
                raise ParseFailure("invalid") from None
            with _connect(spool_socket, link, timing) as sock:
                with timing.wait(sock):
                    sock.sendall(header)
                refusal = protocol.decode_answer(_receive(sock, protocol.ANSWER_SIZE, timing))
                if refusal is not None:
                    timing.check()
                    raise ParseFailure(refusal)
                admitted = True
                whole_input = _send_input(sock, source, length, timing)
                # The server may be silent while the reader runs. Once its reply
                # begins, the ordinary transfer stall interval applies again.
                first = _receive(sock, 1, timing, bound=WALL_SECONDS + STALL_SECONDS)
                response = protocol.decode_response(
                    first + _receive(sock, protocol.RESPONSE_SIZE - 1, timing)
                )
                usage = response.usage
                if response.reason is not None:
                    _verify_end(sock, hashlib.sha256().digest(), timing, reset_ends=True)
                    timing.check()
                    raise ParseFailure(response.reason, usage, admitted=admitted)
                if not whole_input:
                    raise ValueError("parse succeeded before its input arrived")
                _publish(sock, response, destination, timing)
                return usage
    except _DeadlineExpired:
        raise ParseFailure("cancelled", usage, admitted=admitted) from None
    except (OSError, ValueError):
        raise ParseFailure("local", usage, admitted=admitted) from None
