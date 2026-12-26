"""Member wire framing, validation, and shared scratch accounting."""

import json
import unittest
from io import BytesIO

from gideon.parse.allowlist import ACCEPTED_TYPES, REFUSAL_REASONS
from gideon.parse.limits import LimitExceeded
from gideon.parse.members import (
    MAX_PATH_CHARS,
    MEMBER_REASONS,
    MEMBER_WIRE_VERSION,
    Closing,
    Member,
    MemberError,
    MemberWriter,
    Splitter,
)

# Invented scratch space, paths and member data.
_CEILING = 500_000
_PATH = "Invented café/notes.txt"
_KEY = next(iter(ACCEPTED_TYPES))


def _line(**fields: object) -> bytes:
    return json.dumps(fields).encode() + b"\n"


_HEADER = _line(kind="header", version=MEMBER_WIRE_VERSION)
_MEMBER = {"kind": "member", "position": 0, "path": _PATH, "key": _KEY, "length": 3}
_CLOSING = {"kind": "closing", "carried": 1, "refused": {}, "directories": 0}
_END = _line(**_CLOSING)
_BODY = _line(**_MEMBER) + b"abc"


def _read(wire: bytes, limit: int = _CEILING) -> list[tuple[Member, bytes]]:
    return [(line, b"".join(blocks)) for line, blocks in Splitter(BytesIO(wire), limit)]


class MemberWireTests(unittest.TestCase):
    def test_mixed_wire(self) -> None:
        output = BytesIO()
        writer = MemberWriter(output, _CEILING)
        data = b"\x00\n" + _END + b"x" * 100_000
        writer.carry(_PATH, _KEY, BytesIO(data))
        writer.refuse("../private", "path")
        writer.refuse(_PATH, "ratio")
        writer.refuse(_PATH, "ratio")
        writer.carry("other", _KEY, BytesIO(b"end"))
        writer.finish(4)
        self.assertNotIn(b"private", output.getvalue())
        self.assertNotIn(_PATH, repr(Member(0, _PATH, _KEY, len(data))))
        output.seek(0)
        splitter = Splitter(output, len(data))
        members = iter(splitter)
        first, blocks = next(members)
        self.assertEqual(first, Member(0, _PATH, _KEY, len(data)))
        block = next(blocks)
        self.assertLess(len(block), len(data))
        self.assertEqual(block + b"".join(blocks), data)
        self.assertEqual([(line, b"".join(parts)) for line, parts in members], [
            (Member(1, reason="path"), b""),
            (Member(2, _PATH, reason="ratio"), b""),
            (Member(3, _PATH, reason="ratio"), b""),
            (Member(4, "other", _KEY, 3), b"end"),
        ])
        self.assertEqual(splitter.closing, Closing(2, {"path": 1, "ratio": 2}, 4))

    def test_wire_vocabulary(self) -> None:
        output = BytesIO()
        writer = MemberWriter(output, _CEILING)
        reasons = sorted(REFUSAL_REASONS | {"path", "ratio", "too-large", "damaged", "unsupported"})
        self.assertEqual(MEMBER_REASONS, set(reasons) | {"nesting", "room"})
        for reason in reasons:
            writer.refuse(_PATH, reason)
        for key in ACCEPTED_TYPES:
            writer.carry(_PATH, key, BytesIO(b"x"))
        writer.finish(0)
        lines = [line for line, _ in _read(output.getvalue())]
        self.assertEqual([line.reason for line in lines if line.reason], reasons)
        self.assertEqual([line.key for line in lines if line.key], list(ACCEPTED_TYPES))

    def assert_invalid(self, wire: bytes, limit: int = _CEILING) -> None:
        with self.assertRaises(MemberError) as caught:
            _read(wire, limit)
        self.assertEqual(caught.exception.args, ())

    def test_framing(self) -> None:
        for header in (b"", b"\xff\n", b"[]\n", b'{"kind":"header"}\n',
                       _line(kind="header", version=True),
                       _line(kind="header", version=MEMBER_WIRE_VERSION + 1)):
            self.assert_invalid(header + _BODY + _END)
        for body in (_HEADER, b"", _BODY + _BODY, _BODY[:-1], _BODY + b"x",
                     _BODY.replace(b'"position":', b'"position": 0, "position":')):
            self.assert_invalid(_HEADER + body + _END)
        for ending in (b"", _END[:-1], _END + b"x", _END + _END):
            self.assert_invalid(_HEADER + _BODY + ending)
        self.assert_invalid(_HEADER + _BODY[:-1])
        self.assert_invalid(_HEADER + _BODY + _END, 2)
        self.assertEqual(_read(_HEADER + _BODY + _END, 3)[0][1], b"abc")

    def test_unread_bytes_are_passed_over(self) -> None:
        splitter = Splitter(BytesIO(_HEADER + _BODY + _END), 3)
        members = iter(splitter)
        next(members)
        self.assertIsNone(next(members, None))
        self.assertEqual(splitter.closing, Closing(1, {}, 0))
        members = iter(Splitter(BytesIO(_HEADER + _BODY[:-1] + _END), 3))
        next(members)
        with self.assertRaises(MemberError):
            next(members)

    def test_member_fields(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {"position": False}, {"position": 1}, {"position": -1},
            {"key": "invented"}, {"key": []}, {"length": -1}, {"length": 3.0},
            {"length": True}, {"length": 0}, {"length": 4}, {"reason": "ratio"},
            {"path": None}, {"extra": "invented"},
        )
        for changes in cases:
            self.assert_invalid(_HEADER + _line(**(_MEMBER | changes)) + b"abc" + _END)

    def test_paths(self) -> None:
        for path in ("", "/root", "\\root", "C:notes", "//share/a", r"\\host\share",
                     "..", "a/../b", r"a\..\b", "a\x00", "a\r", "a\n", "a\t", "a\x7f",
                     "a\u2028", "a\u2029", "\ud800", "a" * (MAX_PATH_CHARS + 1)):
            self.assert_invalid(_HEADER + _line(**(_MEMBER | {"path": path})) + b"abc" + _END)
            refused = _line(kind="member", position=0, path=path, reason="damaged")
            self.assert_invalid(_HEADER + refused + _line(
                kind="closing", carried=0, refused={"damaged": 1}, directories=0,
            ))
        path = "😀" * MAX_PATH_CHARS
        wire = _HEADER + _line(**(_MEMBER | {"path": path})) + b"abc" + _END
        self.assertEqual(_read(wire)[0][0].path, path)

    def test_refusal_shape_and_counts(self) -> None:
        for reason in ("nesting", "room", "invented", "ratio", "path"):
            fields = {"kind": "member", "position": 0, "reason": reason}
            if reason != "ratio":
                fields["path"] = _PATH
            end = _line(kind="closing", carried=0, refused={reason: 1}, directories=0)
            self.assert_invalid(_HEADER + _line(**fields) + end)
        refused = _line(kind="member", position=0, path=_PATH, reason="ratio")
        for counts in ({}, {"ratio": True}, {"ratio": 2}, {"room": 1}, {"ratio": 1, "path": 0}):
            self.assert_invalid(_HEADER + refused + _line(
                kind="closing", carried=0, refused=counts, directories=0,
            ))
        cases: tuple[dict[str, object], ...] = (
            {"directories": -1}, {"directories": False}, {"carried": True},
            {"carried": 0}, {"refused": []}, {"extra": 0},
        )
        for changes in cases:
            self.assert_invalid(_HEADER + _BODY + _line(**(_CLOSING | changes)))

    def test_shared_scratch_bound(self) -> None:
        output = BytesIO()
        writer = MemberWriter(output, _CEILING)
        writer.refuse(None, "path")
        remaining = _CEILING - len(output.getvalue())
        writer.budget.check(remaining)
        with self.assertRaises(LimitExceeded) as caught:
            writer.budget.check(remaining + 1)
        self.assertEqual(caught.exception.reason, "written")

    def test_wire_charges_scratch_until_copy_finishes(self) -> None:
        data = b"example"
        reference = BytesIO()
        MemberWriter(reference, _CEILING).carry(_PATH, _KEY, BytesIO(data))
        peak = len(reference.getvalue()) + len(data)
        output = BytesIO()
        writer = MemberWriter(output, peak - 1)
        with self.assertRaises(LimitExceeded) as caught:
            writer.carry(_PATH, _KEY, BytesIO(data))
        self.assertEqual(caught.exception.reason, "written")
        self.assertEqual(output.getvalue(), reference.getvalue()[:-len(data)])
        writer = MemberWriter(BytesIO(), peak)
        writer.carry(_PATH, _KEY, BytesIO(data))
        with self.assertRaises(LimitExceeded):
            writer.finish(0)
        with self.assertRaises(LimitExceeded):
            MemberWriter(BytesIO(), 0)
