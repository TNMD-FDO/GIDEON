"""Send a file to the parse service and publish a verified whole output."""

import fcntl
import hashlib
import io
import os
import select
import socket
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Final

from . import protocol
from .limits import REASON_CODES, STALL_SECONDS, WALL_SECONDS

# exempt: a 128-bit key keeps listener-specific Unix socket names short.
_LINK_KEY_BYTES: Final = 16


class ParseFailure(Exception):
    """A content-free parse failure and the figures the service returned."""

    def __init__(self, reason: str, usage: protocol.Usage | None = None) -> None:
        if reason not in REASON_CODES:
            raise ValueError("unknown parse failure reason")
        self.reason = reason
        self.usage = usage if usage is not None else protocol.Usage()
        super().__init__(reason)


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


def _connect_link(link: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(STALL_SECONDS)
        sock.connect(str(link))
        return sock
    except BaseException:
        sock.close()
        raise


def _connect(spool_socket: Path, link: Path) -> socket.socket:
    try:
        linked = link.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(linked.st_mode):
            raise ParseFailure("local")
        try:
            return _connect_link(link)
        except ConnectionRefusedError:
            link.unlink()
    os.link(spool_socket, link, follow_symlinks=False)
    if not stat.S_ISSOCK(link.lstat().st_mode):
        link.unlink()
        raise ParseFailure("local")
    return _connect_link(link)


def _receive(sock: socket.socket, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ValueError("short parse response")
        data.extend(chunk)
    return bytes(data)


def _send_input(sock: socket.socket, source: BinaryIO, length: int) -> bool:
    """Send the input, returning False if the server answered before taking it all.

    A bound can end the parse while the input is still arriving; the server
    then answers and reads no more, so the caller reads that answer instead
    of failing on its next write.
    """

    remaining = length
    pending = b""
    while remaining or pending:
        if not pending:
            pending = source.read(min(io.DEFAULT_BUFFER_SIZE, remaining))
            if not pending or len(pending) > remaining:
                raise ValueError("input length changed")
            remaining -= len(pending)
        readable, writable, _ = select.select([sock], [sock], [], STALL_SECONDS)
        if readable:
            return False
        if not writable:
            raise TimeoutError("parse input stalled")
        try:
            sent = sock.send(pending, socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        except (BrokenPipeError, ConnectionResetError):
            return False
        pending = pending[sent:]
    return True


def _verify_end(
    sock: socket.socket, digest: bytes, *, reset_ends: bool = False
) -> None:
    if _receive(sock, protocol.DIGEST_SIZE) != digest:
        raise ValueError("invalid parse output digest or length")
    try:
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
    sock: socket.socket, response: protocol.Response, destination: Path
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
                chunk = _receive(sock, min(io.DEFAULT_BUFFER_SIZE, remaining))
                if file.write(chunk) != len(chunk):
                    raise OSError("short staging write")
                digest.update(chunk)
                remaining -= len(chunk)
            _verify_end(sock, digest.digest())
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
) -> protocol.Usage:
    """Parse the bytes from the source's current position to its end."""

    usage = protocol.Usage()
    # Each listener has its own lock and link. Keep the name short for the
    # kernel's Unix socket path limit.
    key = hashlib.blake2b(
        os.fsencode(os.path.abspath(spool_socket)), digest_size=_LINK_KEY_BYTES
    ).hexdigest()
    lock = client_directory / f"{key}.lock"
    link = client_directory / f"{key}.sock"
    try:
        with _locked(lock):
            position = source.tell()
            length = source.seek(0, os.SEEK_END) - position
            source.seek(position)
            try:
                header = protocol.encode_header(
                    protocol.Header(protocol.Operation.PARSE, reader, length)
                )
            except ValueError:
                raise ParseFailure("invalid") from None
            with _connect(spool_socket, link) as sock:
                sock.sendall(header)
                refusal = protocol.decode_answer(_receive(sock, protocol.ANSWER_SIZE))
                if refusal is not None:
                    raise ParseFailure(refusal)
                whole_input = _send_input(sock, source, length)
                # The server may be silent while the reader runs. Once its reply
                # begins, the ordinary transfer stall interval applies again.
                sock.settimeout(WALL_SECONDS + STALL_SECONDS)
                first = _receive(sock, 1)
                sock.settimeout(STALL_SECONDS)
                response = protocol.decode_response(
                    first + _receive(sock, protocol.RESPONSE_SIZE - 1)
                )
                usage = response.usage
                if response.reason is not None:
                    _verify_end(sock, hashlib.sha256().digest(), reset_ends=True)
                    raise ParseFailure(response.reason, usage)
                if not whole_input:
                    raise ValueError("parse succeeded before its input arrived")
                _publish(sock, response, destination)
                return usage
    except (OSError, ValueError):
        raise ParseFailure("local", usage) from None
