"""Directory protocol, client recordings, and loopback LDAPS contracts."""

import ast
import io
import json
import socket
import ssl
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import ClassVar

from regenerate_ldapsearch_fixtures import (
    ADDRESS,
    BASE,
    FIXTURE,
    GROUP_ATTRIBUTES,
    GROUPS,
    NAMES,
    PASSWORD,
    TREE,
    USERS,
    calls,
    directory,
)
from test_smtpsink import mint_certificate

from tools.acceptance import ldapstandin as ldap


def field(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    if len(body) < 128:
        return bytes((tag, len(body))) + body
    return bytes((tag, 0x82)) + len(body).to_bytes(2, "big") + body


def string(value: str) -> bytes:
    return field(4, value.encode())


def message(operation: bytes, controls: bytes = b"") -> bytes:
    return field(0x30, b"\x02\x01\x01", operation, controls)


def bind(identity: str = TREE.bind_identity, password: str = PASSWORD) -> bytes:
    return message(
        field(0x60, b"\x02\x01\x03", string(identity), field(0x80, password.encode()))
    )


def equal(name: str, value: str) -> bytes:
    return field(0xA3, string(name), string(value))


GROUP_FILTER = equal("objectClass", "group")
PRESENT = field(0x87, b"objectClass")


def search(
    expression: bytes = GROUP_FILTER,
    *,
    base: str = USERS,
    scope: int = 0,
    attributes: tuple[str, ...] = GROUP_ATTRIBUTES,
    controls: bytes = b"",
) -> bytes:
    return message(
        field(
            0x63,
            string(base),
            field(10, bytes([scope])),
            b"\x0a\x01\x00\x02\x01\x00\x02\x01\x00\x01\x01\x00",
            expression,
            field(0x30, *map(string, attributes)),
        ),
        controls,
    )


def nested(depth: int) -> bytes:
    expression = PRESENT
    for _ in range(depth - 1):
        expression = field(0xA0, expression)
    return expression


class DirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = directory()
        self.session = ldap.Session(self.server)

    def check_reply(
        self,
        request: bytes,
        tag: int,
        code: int,
        expected: dict[str, dict[str, set[str]]] | None = None,
    ) -> None:
        response = self.session.respond(request)
        if response is None:
            self.fail("the session ended before sending a result")
        stream = io.BytesIO(response)
        identifier = ldap._Reader(ldap._Reader(request).value(0x30)).integer()
        entries: dict[str, dict[str, set[str]]] = {}
        while (frame := ldap._read_message(stream)) is not None:
            body = ldap._Reader(ldap._Reader(frame).value(0x30))
            self.assertEqual(body.integer(), identifier)
            kind, payload = body.field()
            body.finish()
            result = ldap._Reader(payload)
            if kind != 0x64:
                self.assertEqual(kind, tag)
                self.assertEqual(result.integer(10), code)
                self.assertEqual(result.text(), "")
                self.assertEqual(result.text(), "")
                result.finish()
                self.assertEqual(stream.read(), b"")
                self.assertEqual(entries, expected or {})
                return
            dn = result.text()
            self.assertNotIn(dn, entries)
            attributes = ldap._Reader(result.value(0x30))
            result.finish()
            entries[dn] = {}
            while attributes:
                attribute = ldap._Reader(attributes.value(0x30))
                name = attribute.text()
                values = ldap._Reader(attribute.value(0x31))
                attribute.finish()
                entries[dn][name] = set()
                while values:
                    entries[dn][name].add(values.text())
        self.fail("missing LDAP result")

    def check_group(self, request: bytes, dn: str) -> None:
        self.check_reply(request, 0x65, 0, {dn: {"member": set(TREE.groups[dn])}})

    def check_members(self, request: bytes, group: str) -> None:
        expected = {
            user.dn: {
                NAMES[0]: {user.sam_account_name},
                NAMES[1]: {user.user_principal_name},
            }
            for user in TREE.users
            if user.dn in TREE.groups[group]
        }
        self.assertEqual(set(expected), set(TREE.groups[group]))
        self.check_reply(request, 0x65, 0, expected)

    def test_group_entries_and_membership_agree(self) -> None:
        self.check_reply(bind(), 0x61, 0)
        for group in TREE.groups:
            with self.subTest(group=group):
                self.check_group(search(base=group), group)
                membership = equal("memberOf", group)
                self.check_members(
                    search(membership, base=BASE, scope=2, attributes=NAMES), group
                )
                reconcile = field(0xA0, equal("objectClass", "user"), membership)
                self.check_members(
                    search(reconcile, base=BASE, scope=2, attributes=NAMES), group
                )
        self.assertEqual(self.server.searches, 3 * len(TREE.groups))
        self.check_reply(search(base=f"CN=absent,{BASE}"), 0x65, 32)

    def test_bind_state_counts_and_privacy(self) -> None:
        self.check_reply(search(), 0x65, 1)
        for attempt in (
            bind(password="wrong"),
            bind(identity="other@example.invalid"),
            bind(password=""),
        ):
            self.check_reply(bind(), 0x61, 0)
            self.check_reply(attempt, 0x61, 49)
            self.check_reply(search(), 0x65, 1)
        self.assertEqual(self.server.binds_accepted, 3)
        self.assertEqual(self.server.binds_refused, 3)
        for value in (self.server, self.session, TREE):
            self.assertNotIn(PASSWORD, repr(value))

    def test_controls_authentication_and_session_end(self) -> None:
        identity = string(TREE.bind_identity)
        self.check_reply(
            message(field(0x60, b"\x02\x01\x02", identity, field(0x80))), 0x61, 2
        )
        self.check_reply(
            message(
                field(0x60, b"\x02\x01\x03", identity, field(0xA3, string("PLAIN")))
            ),
            0x61,
            7,
        )
        self.check_reply(bind(), 0x61, 0)
        critical = field(0xA0, field(0x30, string("1.2.3"), b"\x01\x01\xff"))
        self.check_reply(search(controls=critical), 0x65, 12)
        self.check_reply(message(field(0x77, field(0x80, b"1.2.3"))), 0x78, 2)
        self.assertEqual(self.session.respond(message(field(0x50, b"\x01"))), b"")
        self.assertIsNone(self.session.respond(message(field(0x42))))

    def test_presence_projection_and_case(self) -> None:
        self.check_reply(bind(), 0x61, 0)
        self.check_group(
            search(
                field(0x87, b" MEMBER "),
                base=f" {USERS.lower()} ",
                attributes=("MEMBER",),
            ),
            USERS,
        )
        self.check_reply(search(attributes=("dn",)), 0x65, 0, {USERS: {}})
        self.check_reply(
            search(attributes=()),
            0x65,
            0,
            {USERS: {"objectClass": {"group"}, "member": set(TREE.groups[USERS])}},
        )

    def test_unserved_searches_and_filter_bounds(self) -> None:
        self.check_reply(bind(), 0x61, 0)
        self.check_group(search(nested(ldap._MAX_DEPTH)), USERS)
        self.check_group(search(field(0xA0, PRESENT * (ldap._MAX_NODES - 1))), USERS)
        for name, request in {
            "substring": search(
                field(0xA4, string("member"), field(0x30, field(0x80, b"CN=")))
            ),
            "or": search(field(0xA1, PRESENT)),
            "not": search(field(0xA2, PRESENT)),
            "one": search(scope=1),
            "depth": search(nested(ldap._MAX_DEPTH + 1)),
            "nodes": search(field(0xA0, PRESENT * ldap._MAX_NODES)),
        }.items():
            with self.subTest(name=name):
                self.check_reply(request, 0x65, 53)

    def test_framing_and_nested_lengths(self) -> None:
        for header in (
            b"\x30\x80",
            bytes((0x30, 128 + ldap._MAX_LENGTH_BYTES + 1)),
            b"\x30\x82\x01",
            bind()[:-1],
        ):
            with self.subTest(size=len(header)), self.assertRaises(ValueError):
                ldap._read_message(io.BytesIO(header))
        full = (
            b"\x30\x84"
            + (ldap._MAX_MESSAGE - 6).to_bytes(4, "big")
            + bytes(ldap._MAX_MESSAGE - 6)
        )
        self.assertEqual(ldap._read_message(io.BytesIO(full)), full)
        for size in (ldap._MAX_MESSAGE - 5, ldap._MAX_MESSAGE + 1):
            stream = io.BytesIO(b"\x30\x84" + size.to_bytes(4, "big") + b"body")
            with self.assertRaises(ValueError):
                ldap._read_message(stream)
            self.assertEqual(stream.read(), b"body")
        for malformed in (
            message(b"\x60\x80"),
            message(b"\x60\x04\x02"),
            search(field(0xA3, b"\x04\x82\xff\xff")),
        ):
            with self.assertRaises(ValueError):
                self.session.respond(malformed)

    def test_standard_library_only(self) -> None:
        module = ast.parse(Path(ldap.__file__).read_text())
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(
                    (node.module or "").split(".")[0], sys.stdlib_module_names
                )

    def test_recorded_requests(self) -> None:
        recordings = json.loads(FIXTURE.read_text())
        self.assertEqual(set(recordings), set(calls()))
        for name, messages in recordings.items():
            with self.subTest(call=name):
                self.session = ldap.Session(self.server)
                wrong = name == "wrong-password"
                operations = []
                for encoded in messages:
                    request = bytes.fromhex(encoded)
                    body = ldap._Reader(ldap._Reader(request).value(0x30))
                    body.integer()
                    tag, _ = body.field()
                    if tag == 0x60:
                        self.check_reply(request, 0x61, 49 if wrong else 0)
                    elif tag == 0x63:
                        if name.startswith("group-"):
                            self.check_group(
                                request, GROUPS[name.removeprefix("group-")]
                            )
                        else:
                            group = (
                                USERS
                                if name == "membership"
                                else GROUPS[name.removeprefix("reconcile-")]
                            )
                            self.check_members(request, group)
                    elif tag == 0x42:
                        self.assertIsNone(self.session.respond(request))
                        continue
                    else:
                        self.fail("unexpected ldapsearch operation")
                    operations.append(tag)
                self.assertEqual(operations, [0x60] if wrong else [0x60, 0x63])


class ListenerTests(unittest.TestCase):
    context: ClassVar[ssl.SSLContext]
    certfile: ClassVar[Path]
    keyfile: ClassVar[Path]

    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.certfile, cls.keyfile = mint_certificate(Path(temporary.name))
        cls.context = ssl.create_default_context(cafile=str(cls.certfile))

    def setUp(self) -> None:
        self.server = ldap.LdapStandIn(
            address=ADDRESS,
            port=0,
            certfile=str(self.certfile),
            keyfile=str(self.keyfile),
            tree=TREE,
            password=PASSWORD,
        )
        self.addCleanup(self.server.stop)
        self.server.start()
        self.endpoint = (ADDRESS, self.server.port)

    def connect(self) -> ssl.SSLSocket:
        with socket.create_connection(self.endpoint, timeout=5) as raw:
            return self.context.wrap_socket(raw, server_hostname=ADDRESS)

    def check_bind(self, client: ssl.SSLSocket) -> None:
        client.sendall(bind())
        with client.makefile("rb") as stream:
            self.assertEqual(
                ldap._read_message(stream),
                message(field(0x61, b"\x0a\x01\x00", string(""), string(""))),
            )

    def check_closed(self, client: ssl.SSLSocket) -> None:
        try:
            self.assertEqual(client.recv(1), b"")
        except (ConnectionError, ssl.SSLEOFError):
            return

    def test_start_and_stop(self) -> None:
        with self.connect() as client:
            self.check_bind(client)
            self.assertEqual(self.server.binds_accepted, 1)
            self.server.stop()
            self.check_closed(client)
        self.server.stop()
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(self.endpoint, timeout=5).close()

    def test_stalled_handshake(self) -> None:
        with (
            socket.create_connection(self.endpoint, timeout=5),
            self.connect() as client,
        ):
            self.check_bind(client)

    def test_operations_cap(self) -> None:
        with self.connect() as client:
            for _ in range(ldap._MAX_OPERATIONS):
                self.check_bind(client)
            self.check_closed(client)
        self.assertEqual(self.server.binds_accepted, ldap._MAX_OPERATIONS)

    def test_connections_cap(self) -> None:
        with ExitStack() as clients:
            for _ in range(ldap._MAX_CONNECTIONS):
                self.check_bind(clients.enter_context(self.connect()))
            with self.assertRaises((ConnectionError, ssl.SSLError)):
                clients.enter_context(self.connect())
            self.assertEqual(self.server.binds_accepted, ldap._MAX_CONNECTIONS)

    def test_malformed_message_ends_connection(self) -> None:
        for bad in (
            b"\x30\x80",
            message(b"\x60\x05\x02"),
            search(field(0xA3, b"\x04\x7f")),
        ):
            with self.subTest(size=len(bad)), self.connect() as client:
                self.check_bind(client)
                client.sendall(bad)
                self.check_closed(client)
