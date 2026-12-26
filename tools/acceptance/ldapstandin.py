"""A bounded LDAPS directory serving one acceptance run's groups and users."""

from __future__ import annotations

import contextlib
import hmac
import socket
import socketserver
import ssl
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import BinaryIO, cast

_MAX_MESSAGE = 65536  # exempt: bounds memory per directory request
_MAX_LENGTH_BYTES = 4  # exempt: bounds BER length headers
_MAX_DEPTH = 12  # exempt: bounds filter recursion
_MAX_NODES = 128  # exempt: bounds filter evaluation per entry
_IDLE_SECONDS = 10  # exempt: releases stalled handshakes and reads
_MAX_OPERATIONS = 64  # exempt: bounds work per connection
_MAX_CONNECTIONS = 16  # exempt: bounds concurrent TLS workers
_JOIN_SECONDS = 5  # exempt: limits teardown wait

_SEQUENCE = 0x30
_STRING = 0x04
_ENUM = 0x0A
_BIND = 0x60
_BIND_RESPONSE = 0x61
_SEARCH = 0x63
_ENTRY = 0x64
_DONE = 0x65
_EXTENDED = 0x77
_EXTENDED_RESPONSE = 0x78


def _normalize(value: str) -> str:
    return value.strip().casefold()


@dataclass(frozen=True)
class User:
    dn: str
    sam_account_name: str
    user_principal_name: str


@dataclass(frozen=True)
class Tree:
    base: str
    bind_identity: str
    groups: Mapping[str, tuple[str, ...]]
    users: tuple[User, ...]

    def entries(self) -> Iterator[tuple[str, dict[str, tuple[str, ...]]]]:
        memberships: dict[str, list[str]] = {}
        for group, members in self.groups.items():
            for member in members:
                memberships.setdefault(_normalize(member), []).append(group)
            yield group, {"objectClass": ("group",), "member": members}
        for user in self.users:
            yield (
                user.dn,
                {
                    "objectClass": ("user",),
                    "memberOf": tuple(memberships.get(_normalize(user.dn), ())),
                    "sAMAccountName": (user.sam_account_name,),
                    "userPrincipalName": (user.user_principal_name,),
                },
            )


def _length(first: int, read: Callable[[int], bytes]) -> int:
    if first < 128:
        return first
    count = first & 127
    if not 1 <= count <= _MAX_LENGTH_BYTES:
        raise ValueError
    size = int.from_bytes(read(count), "big")
    if size > _MAX_MESSAGE:
        raise ValueError
    return size


def _read_message(stream: BinaryIO) -> bytes | None:
    header = stream.read(2)
    if not header:
        return None
    if len(header) != 2 or header[0] != _SEQUENCE:
        raise ValueError

    def read(size: int) -> bytes:
        if size > _MAX_MESSAGE - len(frame):
            raise ValueError
        data = stream.read(size)
        if len(data) != size:
            raise ValueError
        frame.extend(data)
        return data

    frame = bytearray(header)
    size = _length(header[1], read)
    read(size)
    return bytes(frame)


class _Reader:
    """A cursor confined to the contents of one definite-length BER value."""

    def __init__(self, data: bytes) -> None:
        if len(data) > _MAX_MESSAGE:
            raise ValueError
        self.data = data
        self.offset = 0

    def __bool__(self) -> bool:
        return self.offset < len(self.data)

    def finish(self) -> None:
        if self:
            raise ValueError

    def _take(self, size: int) -> bytes:
        if size > _MAX_MESSAGE or size > len(self.data) - self.offset:
            raise ValueError
        start = self.offset
        self.offset += size
        return self.data[start : self.offset]

    def peek(self) -> int:
        if not self:
            raise ValueError
        return self.data[self.offset]

    def field(self) -> tuple[int, bytes]:
        tag, first = self._take(2)
        if tag == 0 or tag & 31 == 31:
            raise ValueError
        return tag, self._take(_length(first, self._take))

    def value(self, expected: int) -> bytes:
        tag, data = self.field()
        if tag != expected:
            raise ValueError
        return data

    def text(self, tag: int = _STRING) -> str:
        return self.value(tag).decode()

    def integer(self, tag: int = 2) -> int:
        return _number(self.value(tag))

    def boolean(self) -> bool:
        value = self.value(1)
        if value not in (b"\x00", b"\xff"):
            raise ValueError
        return value == b"\xff"


def _number(data: bytes) -> int:
    if (
        not 1 <= len(data) <= 4
        or data[0] >= 128
        or (len(data) > 1 and data[:2] < b"\x00\x80")
    ):
        raise ValueError
    return int.from_bytes(data, "big")


def _tlv(tag: int, data: bytes) -> bytes:
    size = len(data)
    if size < 128:
        return bytes([tag, size]) + data
    width = (size.bit_length() + 7) // 8
    return bytes([tag, 128 | width]) + size.to_bytes(width, "big") + data


def _string(value: str) -> bytes:
    return _tlv(_STRING, value.encode())


def _result(tag: int, code: int) -> bytes:
    return _tlv(tag, _tlv(_ENUM, bytes([code])) + _string("") + _string(""))


def _critical_controls(message: _Reader) -> bool:
    if not message:
        return False
    controls = _Reader(message.value(0xA0))
    message.finish()
    if not controls:
        raise ValueError
    critical = False
    while controls:
        control = _Reader(controls.value(_SEQUENCE))
        control.text()
        if control and control.peek() == 1:
            critical |= control.boolean()
        if control:
            control.value(_STRING)
        control.finish()
    return critical


class _UnsupportedFilter(Exception):
    pass


class _Filter:
    def __init__(self) -> None:
        self.nodes = 0

    def parse(
        self, tag: int, data: bytes, depth: int = 1
    ) -> Callable[[dict[str, set[str]]], bool]:
        self.nodes += 1
        if depth > _MAX_DEPTH or self.nodes > _MAX_NODES:
            raise _UnsupportedFilter
        if tag == 0x87:  # present
            name = _normalize(data.decode())
            return lambda attrs: bool(attrs.get(name))
        body = _Reader(data)
        if tag == 0xA3:  # equalityMatch
            name = _normalize(body.text())
            value = _normalize(body.text())
            body.finish()
            return lambda attrs: value in attrs.get(name, set())
        if tag == 0xA0:  # and
            if not body:
                raise ValueError
            children = []
            while body:
                children.append(self.parse(*body.field(), depth + 1))
            return lambda attrs: all(child(attrs) for child in children)
        if tag not in (0xA1, 0xA2, 0xA4, 0xA5, 0xA6, 0xA8, 0xA9) or not body:
            raise ValueError
        self._check_fields(body, depth)
        raise _UnsupportedFilter

    def _check_fields(self, reader: _Reader, depth: int) -> None:
        """Check nested lengths even in a filter we refuse."""
        while reader:
            self.nodes += 1
            if depth >= _MAX_DEPTH or self.nodes > _MAX_NODES:
                raise _UnsupportedFilter
            tag, data = reader.field()
            if tag & 0x20:
                self._check_fields(_Reader(data), depth + 1)


def _entry(
    dn: str, attrs: dict[str, tuple[str, ...]], requested: set[str], types_only: bool
) -> bytes:
    fields = bytearray()
    for name, values in attrs.items():
        if not values or (requested and _normalize(name) not in requested):
            continue
        encoded = b"" if types_only else b"".join(map(_string, values))
        fields.extend(_tlv(_SEQUENCE, _string(name) + _tlv(0x31, encoded)))
    return _tlv(_ENTRY, _string(dn) + _tlv(_SEQUENCE, bytes(fields)))


class Session:
    """One client's bind state and replies. None ends the connection."""

    def __init__(self, standin: LdapStandIn) -> None:
        self.standin = standin
        self.bound = False

    def respond(self, data: bytes) -> bytes | None:
        envelope = _Reader(data)
        message = _Reader(envelope.value(_SEQUENCE))
        envelope.finish()
        identifier = message.value(2)
        if not _number(identifier):
            raise ValueError
        tag, payload = message.field()
        critical = _critical_controls(message)
        request = _Reader(payload)
        if tag == 0x42:  # unbind
            request.finish()
            return None
        if tag == 0x50:  # abandon
            _number(payload)
            return b""
        if tag == _BIND:
            reply = [self._bind(request, critical)]
        elif tag == _SEARCH:
            reply = self._search(request, critical)
            self.standin.count_search()
        elif tag == _EXTENDED:
            request.text(0x80)
            if request:
                request.value(0x81)
            reply = [_result(_EXTENDED_RESPONSE, 12 if critical else 2)]
        else:
            raise ValueError
        request.finish()
        prefix = _tlv(2, identifier)
        return b"".join(_tlv(_SEQUENCE, prefix + op) for op in reply)

    def _bind(self, request: _Reader, critical: bool) -> bytes:
        self.bound = False
        version = request.integer()
        identity = request.value(_STRING)
        method, password = request.field()
        request.finish()
        if method == 0xA3:
            sasl = _Reader(password)
            sasl.text()
            if sasl:
                sasl.value(_STRING)
            sasl.finish()
        elif method != 0x80:
            raise ValueError
        code = self.standin.bind(version, identity, method, password, critical)
        self.bound = code == 0
        return _result(_BIND_RESPONSE, code)

    def _search(self, request: _Reader, critical: bool) -> list[bytes]:
        base = _normalize(request.text())
        scope = request.integer(_ENUM)
        if request.integer(_ENUM) > 3:
            raise ValueError
        limit = request.integer()
        request.integer()  # time limit
        types_only = request.boolean()
        filter_tag, filter_data = request.field()
        attributes = _Reader(request.value(_SEQUENCE))
        request.finish()
        requested = set()
        while attributes:
            requested.add(_normalize(attributes.text()))
        try:
            matches = _Filter().parse(filter_tag, filter_data)
        except _UnsupportedFilter:
            matches = None
        if critical:
            return [_result(_DONE, 12)]
        if not self.bound:
            return [_result(_DONE, 1)]
        if matches is None or scope not in (0, 2):
            return [_result(_DONE, 53)]
        tree = self.standin.tree
        entries = tuple(tree.entries())
        if base != _normalize(tree.base) and all(
            _normalize(dn) != base for dn, _ in entries
        ):
            return [_result(_DONE, 32)]
        replies: list[bytes] = []
        for dn, attrs in entries:
            key = _normalize(dn)
            if key != base and not (scope == 2 and key.endswith("," + base)):
                continue
            if matches(
                {_normalize(k): {_normalize(v) for v in vs} for k, vs in attrs.items()}
            ):
                if limit and len(replies) >= limit:
                    return [*replies, _result(_DONE, 4)]
                replies.append(_entry(dn, attrs, requested, types_only))
        return [*replies, _result(_DONE, 0)]


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(self, standin: LdapStandIn) -> None:
        self.standin = standin
        self.slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self.active: set[socket.socket] = set()
        self.active_lock = threading.Lock()
        super().__init__((standin.address, standin.port), _Handler)

    def close_active(self) -> None:
        """End every open connection, so nothing answers once the listener stops."""

        with self.active_lock:
            connections = tuple(self.active)
        for connection in connections:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)

    def process_request(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        # A client gone, a refused handshake, and an idle client end quietly,
        # as the SMTP sink's do; anything else prints its type alone.
        if isinstance(sys.exception(), (ConnectionError, ssl.SSLError, TimeoutError)):
            return
        print(
            f"acceptance LDAP connection failed: {type(sys.exception()).__name__}",
            file=sys.stderr,
        )


class _Handler(socketserver.BaseRequestHandler):
    server: _Server
    request: socket.socket

    def handle(self) -> None:
        standin = self.server.standin
        self.request.settimeout(_IDLE_SECONDS)
        # Wrapping detaches the accepted socket, so the TLS socket is the one
        # registered for stop() to end; the handshake runs after, under the
        # idle timeout and in this connection's thread.
        with standin.ssl_context.wrap_socket(
            self.request, server_side=True, do_handshake_on_connect=False
        ) as tls:
            with self.server.active_lock:
                self.server.active.add(tls)
            try:
                tls.do_handshake()
                self._serve(standin, tls)
            finally:
                with self.server.active_lock:
                    self.server.active.discard(tls)

    def _serve(self, standin: LdapStandIn, tls: ssl.SSLSocket) -> None:
        with tls.makefile("rb") as stream:
            session = Session(standin)
            for _ in range(_MAX_OPERATIONS):
                message = _read_message(stream)
                if message is None:
                    return
                reply = session.respond(message)
                if reply is None:
                    return
                if reply:
                    tls.sendall(reply)


class LdapStandIn:
    """Threaded directory and aggregate operation counts for one run."""

    def __init__(
        self,
        *,
        address: str,
        port: int,
        certfile: str,
        keyfile: str,
        tree: Tree,
        password: str,
    ) -> None:
        self.address = address
        self.port = port
        self.tree = tree
        self._password = password.encode()
        self._lock = threading.Lock()
        self.binds_accepted = 0
        self.binds_refused = 0
        self.searches = 0
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ssl_context.load_cert_chain(certfile, keyfile)

    def bind(
        self,
        version: int,
        identity: bytes,
        method: int,
        password: bytes,
        critical: bool,
    ) -> int:
        identity_ok = hmac.compare_digest(identity, self.tree.bind_identity.encode())
        password_ok = hmac.compare_digest(password, self._password)
        if critical:
            code = 12
        elif version != 3:
            code = 2
        elif method != 0x80:
            code = 7
        elif not (identity_ok and password_ok and password):
            code = 49
        else:
            code = 0
        with self._lock:
            if code:
                self.binds_refused += 1
            else:
                self.binds_accepted += 1
        return code

    def count_search(self) -> None:
        with self._lock:
            self.searches += 1

    def start(self) -> None:
        if self._server is not None:
            raise RuntimeError("the LDAP stand-in is already running")
        server = _Server(self)
        self.port = cast(tuple[str, int], server.server_address)[1]
        thread = threading.Thread(
            target=self._serve,
            args=(server,),
            name="gideon-acceptance-ldap",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            server.server_close()
            raise
        self._server = server
        self._thread = thread

    def _serve(self, server: _Server) -> None:
        try:
            server.serve_forever()
        except Exception as exc:  # noqa: BLE001  # report only the failure type
            print(
                f"acceptance LDAP server failed: {type(exc).__name__}", file=sys.stderr
            )

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._server.close_active()
        if self._thread is not None:
            self._thread.join(timeout=_JOIN_SECONDS)
        self._server = None
        self._thread = None
