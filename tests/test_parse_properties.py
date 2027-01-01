"""Core properties parts and the PDF information keys read in the parse child."""

import io
import sys
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from gideon.parse import properties, propertywire
from gideon.parse.limits import Limits, ReaderRefusal

PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships/metadata"
DOCUMENT = "http://schemas.openxmlformats.org/officedocument/2006/relationships/metadata"
CREATOR = "<dc:creator> Aster &amp;   Quill </dc:creator>"
CREATED = "<t:created>2024-02-29T01:00:00+02:00</t:created>"
OTHER = """<t:modified>2025-06-07</t:modified><lastModifiedBy>Private Editor</lastModifiedBy>
           <lastModifiedBy><dc:creator>Nested Editor</dc:creator></lastModifiedBy>
           <creator>Wrong Namespace</creator><dc:created>2025-06-07</dc:created>"""


def package_bytes(body: str | None, *namespaces: str, declaration: str = "") -> bytes:
    payload = io.BytesIO()
    with ZipFile(payload, "w") as archive:
        links = "".join(
            f'<Relationship Id="r{i}" Type="{namespace}/core-properties" Target="custom/facts.xml"/>'
            for i, namespace in enumerate(namespaces)
        )
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/'
                         'package/2006/relationships">' + links + "</Relationships>")
        if body is not None:
            archive.writestr("custom/facts.xml", f"""{declaration}
                <coreProperties xmlns="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
                    xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:t="http://purl.org/dc/terms/">
                    {body}
                </coreProperties>""")
    return payload.getvalue()


class PackageProperties(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.source = root / "fictitious.docx"
        self.output = root / "wire"

    def read(self, data: bytes) -> propertywire.Properties:
        self.source.write_bytes(data)
        properties.read_package(self.source, self.output, Limits())
        wire = self.output.read_bytes()
        self.assertNotIn(b"Private Editor", wire)
        self.assertNotIn(b"2025-06-07", wire)
        return propertywire.read_wire(wire, propertywire.PACKAGE_KIND)

    def test_only_creation_and_creator_in_either_relationship_namespace(self) -> None:
        day = date(2024, 2, 29)
        instant = datetime(2024, 2, 28, 23, tzinfo=UTC)
        author = "Aster & Quill"
        for namespace in (PACKAGE, DOCUMENT):
            for fields, expected in (
                (CREATOR + CREATED, propertywire.Properties(day, instant, author)),
                (CREATOR, propertywire.Properties(None, None, author)),
                (CREATED, propertywire.Properties(day, instant, None)),
                ("", propertywire.Properties(None, None, None)),
                (CREATOR + "<t:created>2024</t:created>", propertywire.Properties(None, None, author)),
                (CREATED + "<dc:creator>  </dc:creator>", propertywire.Properties(day, instant, None)),
            ):
                with self.subTest(namespace=namespace, fields=fields):
                    self.assertEqual(self.read(package_bytes(OTHER + fields, namespace)), expected)

    def test_no_matching_relationship_skips_the_part(self) -> None:
        for namespaces in ((), ("urn:unrelated",)):
            self.assertEqual(self.read(package_bytes(CREATOR + CREATED, *namespaces)),
                             propertywire.Properties(None, None, None))

    def test_invalid_walk_is_a_content_free_reader_failure(self) -> None:
        for data in (package_bytes(CREATOR, PACKAGE, DOCUMENT), package_bytes(None, PACKAGE),
                     package_bytes(CREATOR * 2, PACKAGE), package_bytes(CREATED * 2, DOCUMENT),
                     package_bytes(CREATOR, PACKAGE, declaration="<!DOCTYPE coreProperties>")):
            with self.assertRaises(RuntimeError) as caught:
                self.read(data)
            self.assertEqual(caught.exception.args, ())
            self.assertIsNone(caught.exception.__context__)
            self.assertFalse(self.output.exists())

    def test_damaged_archive(self) -> None:
        with self.assertRaises(ReaderRefusal) as caught:
            self.read(b"broken fictitious archive")
        self.assertEqual(caught.exception.reason, "damaged")


class PdfiumError(RuntimeError):
    def __init__(self, code: int) -> None:
        super().__init__("private path")
        self.err_code = code


class PdfProperties(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.source = root / "invented.pdf"
        self.output = root / "wire"
        self.open = Mock()
        self.pdf = Mock(spec=["get_metadata_value", "close"])
        self.open.return_value = self.pdf
        self.raw = SimpleNamespace(FPDF_ERR_PASSWORD=41, FPDF_ERR_FORMAT=42)
        module = SimpleNamespace(PdfDocument=self.open, PdfiumError=PdfiumError, raw=self.raw)
        self.enterContext(patch.dict(sys.modules, {"pypdfium2": module, "pypdfium2.raw": self.raw}))

    def test_reads_only_two_keys_and_keeps_each_independently(self) -> None:
        stamp = "D:20240229010000Z"
        day = date(2024, 2, 29)
        instant = datetime(2024, 2, 29, 1, tzinfo=UTC)
        for created, author, expected in (
            (stamp, " Aster\nQuill ", propertywire.Properties(day, instant, "Aster Quill")),
            ("2024", "Aster", propertywire.Properties(None, None, "Aster")),
            (stamp, "\x00", propertywire.Properties(day, instant, None)),
            ("", "", propertywire.Properties(None, None, None)),
        ):
            with self.subTest(created=created, author=author):
                self.open.reset_mock()
                self.pdf.get_metadata_value.side_effect = {"CreationDate": created, "Author": author}.__getitem__
                properties.read_pdf(self.source, self.output, Limits())
                self.open.assert_called_once_with(self.source, password=None)
                self.assertEqual(self.pdf.method_calls, [
                    call.get_metadata_value("CreationDate"), call.get_metadata_value("Author"), call.close(),
                ])
                self.assertEqual(propertywire.read_wire(self.output.read_bytes(), propertywire.PDF_KIND), expected)

    def test_open_refusals(self) -> None:
        for code, reason in ((self.raw.FPDF_ERR_PASSWORD, "encrypted"), (self.raw.FPDF_ERR_FORMAT, "damaged")):
            self.open.side_effect = PdfiumError(code)
            with self.assertRaises(ReaderRefusal) as caught:
                properties.read_pdf(self.source, self.output, Limits())
            self.assertEqual(caught.exception.reason, reason)
            self.assertIsNone(caught.exception.__context__)
            self.assertFalse(self.output.exists())

    def test_failed_read_closes_document_and_hides_detail(self) -> None:
        self.pdf.get_metadata_value.side_effect = ValueError("Fictitious private author")
        with self.assertRaises(RuntimeError) as caught:
            properties.read_pdf(self.source, self.output, Limits())
        self.pdf.close.assert_called_once_with()
        self.assertEqual(caught.exception.args, ())
        self.assertIsNone(caught.exception.__context__)
        self.assertFalse(self.output.exists())
