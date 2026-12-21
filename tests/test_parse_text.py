"""Canonical text reading over invented bytes and the parse callable shape."""

import codecs
import tempfile
import unittest
from pathlib import Path

from gideon.parse import text
from gideon.parse.limits import Limits, ReaderRefusal
from gideon.parse.readers import READERS, Reader, load_reader

READABLE = (
    (b"An invented note.", "An invented note."),
    (codecs.BOM_UTF8 + b"An invented note.", "An invented note."),
    (b"  A\r\nB\rC\fD\n  ", "  A\nB\nC\nD\n  "),
    ("Cafe\u0301".encode(), "Caf\u00e9"),
)
REFUSED = (
    (b"fiction\xff", "undecodable"),
    (b"fiction\x00", "undecodable"),
    (b"", "empty"),
    (codecs.BOM_UTF8, "empty"),
    (" \r\n\f\t\u2003".encode(), "empty"),
)


class ParseText(unittest.TestCase):
    def test_reader_normalizes_and_preserves_text(self) -> None:
        for data, expected in READABLE:
            with self.subTest(data=data):
                self.assertEqual(text.read_text(data), expected)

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
                    self.assertEqual(output.read_bytes(), expected.encode("utf-8"))
                    output.unlink()
            for data, reason in REFUSED:
                with self.subTest(data=data):
                    source.write_bytes(data)
                    with self.assertRaises(ReaderRefusal) as raised:
                        reader(source, output, Limits())
                    self.assertEqual(raised.exception.reason, reason)
                    self.assertFalse(output.exists())
