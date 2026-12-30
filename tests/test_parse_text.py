"""Canonical text reading over invented bytes and the parse callable shape."""

import codecs
import tempfile
import unittest
from pathlib import Path

from gideon.parse import encoding, text, textwire
from gideon.parse.limits import Limits, ReaderRefusal
from gideon.parse.readers import READERS, Reader, load_reader

READABLE = (
    (b"An invented note.", "An invented note."),
    (codecs.BOM_UTF8 + b"An invented note.", "An invented note."),
    (b"  A\r\nB\rC\fD\n  ", "  A\nB\nC\nD\n  "),
    ("Cafe\u0301".encode(), "Caf\u00e9"),
    ("Café — €".encode("windows-1252"), "Café — €"),
    (codecs.BOM_UTF16_LE + "Cafe\u0301\r\n".encode("utf-16-le"), "Café\n"),
    (codecs.BOM_UTF16_BE + "Café\f".encode("utf-16-be"), "Café\n"),
    (b"fiction\xff", "fictionÿ"),
    (b"fiction\x81\r\n", "fiction\ufffd\n"),
)
REFUSED = (
    (codecs.BOM_UTF8 + b"fiction\xff", "undecodable"),
    (codecs.BOM_UTF16_LE + b"fiction", "undecodable"),
    (b"fiction\x00", "undecodable"),
    (b"", "empty"),
    (codecs.BOM_UTF8, "empty"),
    (" \r\n\f\t\u2003".encode(), "empty"),
)


class ParseText(unittest.TestCase):
    def test_reader_normalizes_and_preserves_text(self) -> None:
        for data, expected in READABLE:
            with self.subTest(data=data):
                reading = text.read_text(data)
                self.assertEqual(reading.text, expected)
                self.assertEqual(reading.facts, encoding.settle(data).facts)

    def test_assumed_encoding_counts_replacements_before_normalization(self) -> None:
        self.assertEqual(encoding.settle(b"fiction\x81\r\n").text, "fiction\ufffd\r\n")
        self.assertEqual(text.read_text(b"fiction\xff").facts,
                         textwire.EncodingFacts("windows-1252", True, 0))
        self.assertEqual(text.read_text(b"fiction\x81\r\n").facts,
                         textwire.EncodingFacts("windows-1252", True, 1))

    def test_reader_refuses_invalid_and_empty_text(self) -> None:
        for data, reason in REFUSED:
            with self.subTest(data=data), self.assertRaises(ReaderRefusal) as raised:
                text.read_text(data)
            self.assertEqual(raised.exception.reason, reason)
            self.assertEqual(str(raised.exception), reason)
            self.assertNotIn("fiction", repr(raised.exception))

    def test_path_reader_has_the_registry_shape_and_writes_only_on_success(self) -> None:
        reader: Reader = load_reader(READERS["text"])
        self.assertIs(reader, text.read_path)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input"
            output = Path(directory) / "output"
            for data, expected in READABLE:
                with self.subTest(data=data):
                    source.write_bytes(data)
                    reader(source, output, Limits())
                    reading = textwire.read_text(output.read_bytes())
                    self.assertEqual(reading.text, expected)
                    self.assertEqual(reading.facts, text.read_text(data).facts)
                    output.unlink()
            for data, reason in REFUSED:
                with self.subTest(data=data):
                    source.write_bytes(data)
                    with self.assertRaises(ReaderRefusal) as raised:
                        reader(source, output, Limits())
                    self.assertEqual(raised.exception.reason, reason)
                    self.assertFalse(output.exists())
