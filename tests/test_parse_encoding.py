"""Encoding precedence and the bounded HTML declaration scan."""

import codecs
import unittest

from gideon.parse import encoding
from gideon.parse.limits import ReaderRefusal
from gideon.parse.textwire import EncodingFacts


class ParseEncoding(unittest.TestCase):
    def test_note_with_and_without_marks(self) -> None:
        note = "Fictional café — €"
        for mark, codec, word, assumed in (
            (b"", "utf-8", "utf-8", False),
            (codecs.BOM_UTF8, "utf-8", "utf-8", False),
            (codecs.BOM_UTF16_LE, "utf-16-le", "utf-16", False),
            (codecs.BOM_UTF16_BE, "utf-16-be", "utf-16", False),
            (b"", "windows-1252", "windows-1252", True),
        ):
            with self.subTest(codec=codec, mark=mark):
                reading = encoding.settle(mark + note.encode(codec), "latin1" if mark else None)
                self.assertEqual(reading.text, note)
                self.assertEqual(reading.facts, EncodingFacts(word, assumed, 0))

    def test_bad_marks_and_nuls_refuse_without_content(self) -> None:
        for data in (
            codecs.BOM_UTF8 + b"fiction\xff",
            codecs.BOM_UTF16_LE + b"fiction",
            codecs.BOM_UTF16_BE + b"\xd8\x00",
            "fiction\0".encode("utf-16"),
            b"fiction\0",
            b"fiction\xff\0",
        ):
            with self.subTest(data=data), self.assertRaises(ReaderRefusal) as raised:
                encoding.settle(data, "latin1")
            self.assertEqual(str(raised.exception), "undecodable")

    def test_only_undefined_bytes_are_counted(self) -> None:
        reading = encoding.settle(b"F\x81\x8d\x8f\x90\x9d\x81\x80")
        self.assertEqual(reading.text, "F" + "\ufffd" * 6 + "€")
        self.assertEqual(reading.facts, EncodingFacts("windows-1252", True, 6))
        self.assertEqual(encoding.settle("F\ufffd".encode()).facts.replaced, 0)

    def test_declaration_before_utf8_and_both_fallbacks(self) -> None:
        data = "é".encode()
        reading = encoding.settle(data, " LaTiN1\t")
        self.assertEqual(reading.text, "Ã©")
        self.assertEqual(reading.facts, EncodingFacts("windows-1252", False, 0))
        for label in ("fiction", "replacement", "x-user-defined", "utf-7", "utf-16le"):
            with self.subTest(label=label):
                self.assertEqual(encoding.settle(data, label), encoding.settle(data))
        # The second UTF-8 byte of ō is undefined in Windows-1252.
        data = "ō".encode()
        self.assertEqual(encoding.settle(data, "windows-1252"), encoding.settle(data))
        self.assertEqual(encoding.settle(b"\xe9", "utf-8"), encoding.settle(b"\xe9"))
        self.assertTrue(encoding.settle(b"\x81", "latin1").facts.assumed)

    def test_all_labels_reach_text_codecs_and_checked_words(self) -> None:
        seen: set[str] = set()
        for word, labels in encoding._LABELS.items():
            expected = "utf-8" if word.startswith("utf-16") else word
            for label in labels.split():
                with self.subTest(label=label):
                    self.assertNotIn(label, seen)
                    seen.add(label)
                    reading = encoding.settle(b"fiction", label)
                    self.assertEqual(reading.text, "fiction")
                    self.assertEqual(reading.facts, EncodingFacts(expected, False, 0))

    def test_facts_accept_only_the_rule_words(self) -> None:
        candidates = set(encoding._LABEL_WORD) | set(encoding._LABELS) | {"utf-7", "windows-1259"}
        for word in candidates - encoding.WORDS:
            with self.subTest(word=word), self.assertRaises(ValueError):
                EncodingFacts(word, False, 0)

    def test_wider_decoders_keep_the_standard_word(self) -> None:
        for label, text, codec, word in (
            ("windows-31j", "\u2460 invented", "cp932", "shift_jis"),
            ("shift_jis", "\u2460 invented", "cp932", "shift_jis"),
            ("big5-hkscs", "\u4e2d\u3435 invented", "big5hkscs", "big5"),
        ):
            with self.subTest(label=label):
                reading = encoding.settle(text.encode(codec), label)
                self.assertEqual(reading.text, text)
                self.assertEqual(reading.facts, EncodingFacts(word, False, 0))

    def test_a_declaration_quoted_in_raw_text_declares_nothing(self) -> None:
        quoted = b"<meta charset=windows-1252>"
        for element in (b"script", b"style", b"title", b"noscript", b"textarea"):
            with self.subTest(element=element):
                opening = b"<" + element + b">var x = '" + quoted + b"';</" + element + b">"
                self.assertEqual(encoding.declared_label(opening + b"<meta charset=utf-8>"), "utf-8")
                self.assertIsNone(encoding.declared_label(opening))
                self.assertIsNone(encoding.declared_label(b"<" + element + b">" + quoted))
        self.assertEqual(encoding.declared_label(
            b'<script src="https://site.invalid/a.js"/><meta charset=windows-1251>'), "windows-1251")
        # A template's content is markup, so its declaration is the page's first, as a browser scans it.
        self.assertEqual(encoding.declared_label(
            b"<template><!-- each <template> -->" + quoted + b"</template><meta charset=utf-8>"), "windows-1252")
        self.assertEqual(encoding.declared_label(
            b"<template><!-- each <template> --></template><meta charset=windows-1251>"), "windows-1251")
        self.assertEqual(encoding.declared_label(
            b"<script>'</scripts>" + quoted + b"'</script><meta charset=utf-8>"), "utf-8")

    def test_meta_forms(self) -> None:
        for tag in (
            b"<META Charset=UTF-8>",
            b"<meta id='>' charset = 'utf-8' />",
            b'<meta charset="UTF-8">',
            b"""<meta content='text/html; charset="utf-8"' http-equiv=Content-Type>""",
            b'<meta http-equiv="CONTENT-TYPE" content="text/html; CHARSET = utf-8; other=x">',
        ):
            with self.subTest(tag=tag):
                self.assertEqual(encoding.declared_label(b"\xff" + tag), "utf-8")

    def test_only_real_declarations_inside_the_window(self) -> None:
        tag = b"<meta charset=latin1>"
        for prefix in (
            b"<!--" + tag + b"-->",
            b"<div title='" + tag + b"'>",
            b"<metadata charset=latin1>",
            b"<meta content='text/html; charset=latin1'>",
            b"<meta http-equiv=refresh content='charset=latin1'>",
        ):
            with self.subTest(prefix=prefix):
                self.assertIsNone(encoding.declared_label(prefix))
        inside = tag.rjust(encoding._DECLARATION_BYTES)
        self.assertEqual(encoding.declared_label(inside), "latin1")
        self.assertIsNone(encoding.declared_label(b" " + inside))
        self.assertIsNone(encoding.declared_label(b" " * len(inside) + tag))
