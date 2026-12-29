"""Shared package lookups and XML events over hand-written parts."""

import unittest
from io import BytesIO
from zipfile import ZipFile

from gideon.parse.package import ElementPath, Package, PackageError


class PackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.archive = ZipFile(BytesIO(), "w")
        self.addCleanup(self.archive.close)

    def test_override_precedes_default_and_names_fold_only_ascii(self) -> None:
        self.archive.writestr("[Content_Types].xml", """
            <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
              <Override PartName="/Story/Écho.xml" ContentType="application/example-main"/>
              <Default Extension="Xml" ContentType="application/example-other"/>
            </Types>""")
        package = Package(self.archive)
        self.assertEqual(package.content_type("story/ÉCHO.XML"), "application/example-main")
        self.assertEqual(package.content_type("story/écho.xml"), "application/example-other")
        self.assertIsNone(package.content_type("story.xml/extra"))

    def test_expanded_names_and_declarations_follow_element_order(self) -> None:
        self.archive.writestr("story.xml", """
            <body xmlns="urn:story" xmlns:m="urn:math">
              <t>body</t><m:t>math</m:t><t xmlns:m="urn:other" m:id="a"/>
            </body>""")
        events: list[object] = []

        def start(path: ElementPath, attrs: dict[str, str]) -> None:
            events.append((path, attrs))

        def characters(path: ElementPath, value: str) -> None:
            if value.strip():
                events.append((path, value))

        root = ("urn:story}body",)
        story = (*root, "urn:story}t")
        math = (*root, "urn:math}t")
        Package(self.archive).namespaced_xml(
            "story.xml", root[0], start=start, end=events.append, characters=characters,
            namespace=lambda prefix, uri: events.append((prefix, uri)),
        )
        self.assertEqual(events, [
            (None, "urn:story"), ("m", "urn:math"), (root, {}),
            (story, {}), (story, "body"), story,
            (math, {}), (math, "math"), math,
            ("m", "urn:other"), (story, {"urn:other}id": "a"}), story,
            root,
        ])

    def test_namespaced_read_checks_root_namespace_and_refuses_doctype(self) -> None:
        self.archive.writestr("other.xml", '<body xmlns="urn:other"/>')
        self.archive.writestr("doctype.xml", '<!DOCTYPE body><body xmlns="urn:story"/>')
        package = Package(self.archive)
        for part in ("other.xml", "doctype.xml"):
            with self.subTest(part=part), self.assertRaises(PackageError):
                package.namespaced_xml(part, "urn:story}body")

    def test_only_a_part_can_omit_its_relationships_by_request(self) -> None:
        package = Package(self.archive)
        with self.assertRaises(PackageError):
            package.relationships("story/body.xml")
        self.assertEqual(package.relationships("story/body.xml", optional=True), {})
        with self.assertRaises(PackageError):
            package.relationships("", optional=True)

    def test_optional_relationships_still_read_and_validate_present_members(self) -> None:
        self.archive.writestr("Story/_rels/body.xml.rels", """
            <Relationships><Relationship Id="one" Type="urn:test/note" Target="note.xml"/></Relationships>""")
        self.archive.writestr("story/_rels/bad.xml.rels", "<wrong/>")
        package = Package(self.archive)
        relationships = package.relationships("story/body.xml", optional=True)
        self.assertEqual(relationships["one"].target, "story/note.xml")
        with self.assertRaises(PackageError):
            package.relationships("story/bad.xml", optional=True)
