"""Shared encoding facts and the boundary between a text header and its body."""

import json
import unittest

from gideon.parse import textwire
from gideon.parse.encoding import WORDS, settle


class ParseTextWire(unittest.TestCase):
    def test_shared_facts_round_trip_for_every_word(self) -> None:
        for word in WORDS:
            with self.subTest(word=word):
                facts = textwire.EncodingFacts(word, False, 0)
                self.assertEqual(textwire.read_facts(textwire.facts_object(facts)), facts)

    def test_facts_refuse_bad_members(self) -> None:
        valid = textwire.facts_object(settle(b"fiction").facts)
        invalid: tuple[object, ...] = (
            None, [], {}, valid | {"extra": "fiction"},
            valid | {"word": "UTF-8"}, valid | {"word": "fiction"},
            valid | {"word": "a" * 500}, valid | {"word": []},
            valid | {"assumed": True}, valid | {"assumed": 1},
            valid | {"replaced": -1}, valid | {"replaced": True},
            valid | {"replaced": 1.0}, valid | {"replaced": "1"},
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(textwire.TextWireError):
                textwire.read_facts(value)

    def test_wire_preserves_body_to_end_and_carries_facts(self) -> None:
        for data in (b"", b"fiction\n\n\x81\x80\n", "新\n{}".encode()):
            with self.subTest(data=data):
                reading = settle(data)
                wire = textwire.write_text(reading)
                header, body = wire.split(b"\n", 1)
                self.assertEqual(json.loads(header), {
                    "version": textwire.TEXT_WIRE_VERSION,
                    "facts": textwire.facts_object(reading.facts),
                })
                self.assertEqual(body, reading.text.encode())
                self.assertEqual(textwire.read_text(wire), reading)
                self.assertNotIn("fiction", repr(reading))

    def test_refusals_have_one_content_free_error(self) -> None:
        header = textwire.write_text(settle(b"fiction")).split(b"\n")[0]
        for wire in (
            b"", b"fiction", header, b"\nfiction", b"\xff\nfiction",
            b"fiction\n", b"[]\n", b"{}\n", b"{" + b'"word":1,"word":2}\n',
            header + b"\nfiction\xff", b"[" * 2000 + b"\n",
            header.replace(b'"version"', b'"version":1,"version"') + b"\n",
            header.replace(b"utf-8", b"fiction") + b"\n",
            header.replace(b'"facts"', b'"other"') + b"\n",
        ):
            with self.subTest(wire=wire), self.assertRaises(textwire.TextWireError) as raised:
                textwire.read_text(wire)
            self.assertEqual(str(raised.exception), "")

    def test_version_must_be_the_wire_integer(self) -> None:
        header = json.loads(textwire.write_text(settle(b"")).split(b"\n")[0])
        version = header["version"]
        for invalid in (version + 1, str(version), float(version), True, None):
            header["version"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(textwire.TextWireError):
                textwire.read_text(json.dumps(header).encode() + b"\nfiction")
