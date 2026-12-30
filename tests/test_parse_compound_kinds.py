"""Root evidence and protection flags in invented compound files."""

import io
import struct
import unittest

from compound_files import (
    CompoundFile,
    Entry,
    deck,
    encrypted_package,
    record,
    word,
    workbook,
)

from gideon.parse import compound, compound_kinds

FILE_PASS = record(0x002F, bytes(6))
EOF = record(0x000A)


def identify(*children: Entry) -> str:
    return compound_kinds.kind_of(io.BytesIO(CompoundFile(list(children)).data))


class CompoundKinds(unittest.TestCase):
    def test_package_and_rights_management_precede_forms(self) -> None:
        drm = Entry("\x09DRMContent", b"")
        package, info = encrypted_package()
        spaces = Entry("\x06DataSpaces", [])
        self.assertEqual(identify(package, info, drm, workbook()), "ooxml-encrypted")
        self.assertEqual(identify(package, spaces, workbook()), "ooxml-encrypted")
        self.assertEqual(identify(drm, workbook()), "ole-encrypted")
        self.assertEqual(identify(package), "ole2")
        self.assertEqual(identify(info, spaces), "ole2")
        self.assertEqual(identify(package, Entry(spaces.name, b""), Entry(info.name, [])), "ole2")
        self.assertEqual(identify(Entry(package.name, []), info, Entry(drm.name, [])), "ole2")

    def test_globals_protection_at_each_record_position_in_both_versions(self) -> None:
        for version in (0x0500, 0x0600):
            with self.subTest(version=version):
                for before in (b"", record(0x0086), record(0x00E1, bytes(2))):
                    stream = workbook(before, FILE_PASS, EOF, version=version)
                    self.assertEqual(identify(stream), "ole-encrypted")
                self.assertEqual(identify(workbook(EOF, FILE_PASS, version=version)), "ole-sheet")
                self.assertEqual(identify(workbook(record(0x0086), version=version)), "ole-sheet")

    def test_mini_workbook_reaches_file_pass_beyond_regular_sector_count(self) -> None:
        padding = record(0x005C, bytes(3000))
        stream = workbook(record(0x00E1, bytes(2)), padding, FILE_PASS)
        file = CompoundFile([stream])
        regular_count = len(file.data) // file.sector_size - 1
        self.assertGreater(len(padding) // 64, regular_count)
        self.assertEqual(compound_kinds.kind_of(io.BytesIO(file.data)), "ole-encrypted")

    def test_workbook_wins_over_book_and_word_and_excludes_works(self) -> None:
        old = workbook(FILE_PASS, version=0x0500)
        newer = workbook(EOF)
        self.assertEqual(identify(old, newer, Entry("WordDocument", b"")), "ole-sheet")
        self.assertEqual(identify(old, Entry("Workbook", record(0x0010))), "ole2")
        self.assertEqual(identify(newer, Entry("WksSSWorkBook", b"")), "ole2")
        self.assertEqual(identify(old, Entry("WksSSWorkBook", b"")), "ole2")

    def test_word_identifiers_and_protection_bits(self) -> None:
        # exempt: MS-DOC FibBase flags at byte 10, bits 8, 11 and 15.
        encrypted = 0x0100
        write_reservation = 0x0800
        obfuscated = 0x8000
        for identifier in (0xA5EC, 0xA5DC):
            for flags, expected in (
                (0, "ole-word"),
                (write_reservation, "ole-word"),
                (encrypted, "ole-encrypted"),
                (encrypted | obfuscated, "ole-encrypted"),
            ):
                with self.subTest(identifier=identifier, flags=flags):
                    self.assertEqual(identify(word(identifier=identifier, flags=flags)), expected)

    def test_powerpoint_95_size_and_name_do_not_open_a_current_user_atom(self) -> None:
        name = b"Invented A\0"
        current = Entry("Current User", struct.pack("<I", len(name)) + name)
        self.assertEqual(identify(current, Entry("PowerPoint Document", b"")), "ole2")

    def test_publisher_needs_a_storage_and_visio_a_stream(self) -> None:
        self.assertEqual(identify(Entry("Quill", [])), "ole-publisher")
        self.assertEqual(identify(Entry("Quill", b"")), "ole2")
        self.assertEqual(identify(Entry("VisioDocument", b"")), "ole-visio")
        self.assertEqual(identify(Entry("VisioDocument", [])), "ole2")

    def test_project_needs_a_numbered_storage_and_component_stream(self) -> None:
        component = Entry("\x01CompObj", b"")
        for number in (1, 19, 112, 114):
            self.assertEqual(identify(component, Entry(f"   {number}", [])), "ole-project")
        self.assertEqual(identify(component, Entry("   19", b"")), "ole2")
        self.assertEqual(identify(component, Entry("  19", [])), "ole2")
        self.assertEqual(identify(component, Entry("   29", [])), "ole2")
        self.assertEqual(identify(Entry("   19", [])), "ole2")
        self.assertEqual(identify(Entry(component.name, []), Entry("   19", [])), "ole2")

    def test_first_matching_root_rule_wins(self) -> None:
        project = [Entry("\x01CompObj", b""), Entry("   114", [])]
        visio = [Entry("VisioDocument", b""), *project]
        publisher = [Entry("Quill", []), *visio]
        slides = [*deck(), *publisher]
        letter = [word(), *slides]
        self.assertEqual(identify(*visio), "ole-visio")
        self.assertEqual(identify(*publisher), "ole-publisher")
        self.assertEqual(identify(*slides), "ole-slides")
        self.assertEqual(identify(*letter), "ole-word")
        self.assertEqual(identify(workbook(version=0x0500), *letter), "ole-sheet")

    def test_only_root_streams_count(self) -> None:
        for stream in (workbook(), Entry("WordDocument", b""), *deck()):
            self.assertEqual(identify(Entry("Embedded", [stream])), "ole2")
            self.assertEqual(identify(Entry(stream.name, [])), "ole2")
        self.assertEqual(identify(Entry("Embedded", deck())), "ole2")

    def test_edit_length_alone_decides_with_either_token(self) -> None:
        for token in (0xE391C05F, 0xF3D1C4DF):
            self.assertEqual(identify(*deck(token=token, length=0x1C)), "ole-slides")
            self.assertEqual(identify(*deck(token=token, length=0x20)), "ole-encrypted")

    def test_unknown_openings_fall_through(self) -> None:
        for stream in (
            Entry("Workbook", record(0x00E1)),
            workbook(version=0x0400),
            workbook(substream=0x0010),
            Entry("WordDocument", bytes(12)),
        ):
            self.assertEqual(identify(stream), "ole2")
            self.assertEqual(identify(stream, *deck()), "ole-slides")
        self.assertEqual(identify(*deck(current_type=0)), "ole2")

    def test_broken_references_are_damage(self) -> None:
        current, document = deck()
        for children in (
            [Entry("WordDocument", bytes(11))],
            [Entry("Workbook", bytes(3))],
            [Entry("Workbook", record(0x0809, bytes(2)))],
            [workbook(bytes(3))],
            [workbook(struct.pack("<HH", 0x00E1, 15))],
            [Entry(current.name, bytes(7)), document],
            [Entry(current.name, current.contents[:16]), document],
            deck(offset=500),
            deck(edit_type=0),
            deck(length=0x1D),
            [current, Entry(document.name, document.contents[:-1])],
        ):
            with self.assertRaises(compound.CompoundError) as raised:
                identify(*children)
            self.assertFalse(raised.exception.args)
