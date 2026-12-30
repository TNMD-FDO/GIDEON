"""Compound directory and stream reads over invented files."""

import io
import struct
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from unittest.mock import patch

from compound_files import (
    END,
    FREE,
    CompoundFile,
    Entry,
    many_siblings,
    sibling_loop,
    word_file,
)

from gideon.parse import archive, compound, filetype
from gideon.parse.limits import Limits

PAYLOAD = b"Fictitious ledger line.\n" * 400


class CompoundFiles(unittest.TestCase):
    def test_root_children_and_regular_stream_in_each_version(self) -> None:
        class_id = b"Invented class!!"
        for version in (3, 4):
            with self.subTest(version=version):
                file = CompoundFile(
                    [
                        Entry("Cabinet", [Entry("Hidden", PAYLOAD)]),
                        Entry("Ledger", PAYLOAD),
                        Entry("Empty", b""),
                    ],
                    version=version,
                    class_id=class_id,
                )
                if version == 3:
                    struct.pack_into("<I", file.data, file.entry(2) + 124, 7)
                walked = compound.open(io.BytesIO(file.data))
                self.assertEqual(walked.class_id, class_id)
                self.assertEqual(set(walked.children), {"CABINET", "LEDGER", "EMPTY"})
                self.assertTrue(walked.children["CABINET"].storage)
                ledger = walked.children["LEDGER"]
                self.assertFalse(ledger.storage)
                self.assertEqual(ledger.name, "Ledger")
                self.assertEqual(ledger.size, len(PAYLOAD))
                offset = file.sector_size - 3
                self.assertEqual(walked.read(ledger, offset, 9), PAYLOAD[offset : offset + 9])
                self.assertEqual(walked.read(ledger, len(PAYLOAD), 0), b"")
                for start, length in ((-1, 1), (0, -1), (len(PAYLOAD), 1)):
                    with self.assertRaises(compound.CompoundError):
                        walked.read(ledger, start, length)

    def test_crossing_uses_the_fat_successor(self) -> None:
        file = CompoundFile([Entry("Ledger", PAYLOAD)])
        start = struct.unpack_from("<I", file.data, file.entry(1) + 116)[0]
        file.link(start, start + 2)
        file.link(start + 2, start + 1)
        file.link(start + 1, start + 3)
        walked = compound.open(io.BytesIO(file.data))
        size = file.sector_size
        expected = PAYLOAD[size - 2 : size] + PAYLOAD[2 * size : 2 * size + 3]
        self.assertEqual(walked.read(walked.children["LEDGER"], size - 2, 5), expected)

    def test_mini_read_crosses_sectors_and_regular_pages(self) -> None:
        for version in (3, 4):
            # Start one mini sector before both the mini FAT and root page boundaries.
            sector_size = CompoundFile([], version=version).sector_size
            full, tail = divmod(sector_size // 4 - 1, 63)
            entries = [Entry(f"Filler {i}", bytes(4032)) for i in range(full)]
            entries.extend([Entry("Tail", bytes(tail * 64)), Entry("Ledger", PAYLOAD[:4000])])
            file = CompoundFile(entries, version=version)
            walked = compound.open(io.BytesIO(file.data))
            ledger = walked.children["LEDGER"]
            self.assertTrue(walked.read(ledger, 61, 9) == PAYLOAD[61:70])

    def test_forward_reads_and_skips_follow_each_link_once(self) -> None:
        for length, unit in ((2048, 64), (8192, 512)):
            with self.subTest(length=length):
                file = CompoundFile([Entry("Ledger", PAYLOAD[:length])])
                walked = compound.open(io.BytesIO(file.data))
                walk = walked._mini_offsets if unit == 64 else walked._chain
                with patch.object(walked, walk.__name__, wraps=walk) as chain:
                    reader = walked.reader(walked.children["LEDGER"])
                    reader.skip(unit - 1)
                    self.assertTrue(reader.read(4) == PAYLOAD[unit - 1:unit + 3])
                    reader.skip(unit)
                    self.assertTrue(reader.read(5) == PAYLOAD[2 * unit + 3:2 * unit + 8])
                    reader.skip(reader.remaining)
                    self.assertEqual(reader.remaining, 0)
                    with self.assertRaises(compound.CompoundError):
                        reader.read(1)
                    self.assertEqual(chain.call_count, 1)

    def test_mini_cycle_and_sector_outside_root_capacity_are_damage(self) -> None:
        for successor in (0, 2):
            file = CompoundFile([Entry("Small", bytes(128))])
            page = struct.unpack_from("<I", file.data, 60)[0]
            struct.pack_into("<I", file.data, file.sector(page), successor)
            walked = compound.open(io.BytesIO(file.data))
            with self.assertRaises(compound.CompoundError):
                walked.read(walked.children["SMALL"], 64, 1)

    def assert_damaged(self, data: bytearray) -> None:
        with self.assertRaises(compound.CompoundError) as raised:
            compound.open(io.BytesIO(data))
        self.assertFalse(raised.exception.args)

    def test_directory_chain_cycle(self) -> None:
        file = CompoundFile([Entry(f"Item {i}", b"") for i in range(4)])
        file.link(1, 0)
        self.assert_damaged(file.data)

    def test_sibling_cycle_and_repeated_child(self) -> None:
        self.assert_damaged(sibling_loop().data)
        file = CompoundFile([Entry("First", b""), Entry("Second", b"")])
        # Both links point to the same second entry.
        struct.pack_into("<I", file.data, file.entry(1) + 68, 2)
        self.assert_damaged(file.data)

    def test_child_and_sibling_ids_past_the_directory(self) -> None:
        for index, offset in ((0, 76), (1, 68), (1, 72)):
            with self.subTest(index=index, offset=offset):
                file = CompoundFile([Entry("Item", b"")])
                past = file.sector_size // 128
                struct.pack_into("<I", file.data, file.entry(index) + offset, past)
                self.assert_damaged(file.data)

    def test_sector_past_the_last_byte(self) -> None:
        for offset in (48, 76):
            with self.subTest(offset=offset):
                file = CompoundFile([])
                past = len(file.data) // file.sector_size - 1
                struct.pack_into("<I", file.data, offset, past)
                self.assert_damaged(file.data)

    def test_short_chains_fail_only_when_the_missing_link_is_needed(self) -> None:
        for size, unit in ((128, 64), (4096, 512)):
            with self.subTest(size=size):
                file = CompoundFile([Entry("Item", PAYLOAD[:size])])
                if unit == 64:
                    page = struct.unpack_from("<I", file.data, 60)[0]
                    struct.pack_into("<I", file.data, file.sector(page), END)
                else:
                    start = struct.unpack_from("<I", file.data, file.entry(1) + 116)[0]
                    file.link(start, END)
                walked = compound.open(io.BytesIO(file.data))
                item = walked.children["ITEM"]
                self.assertTrue(walked.read(item, 0, unit) == PAYLOAD[:unit])
                with self.assertRaises(compound.CompoundError):
                    walked.read(item, unit, 1)

    def test_equal_names_after_uppercasing_are_ambiguous(self) -> None:
        file = CompoundFile([Entry("Résumé", b""), Entry("RÉSUMÉ", b"")])
        self.assert_damaged(file.data)

    def test_bad_root_type_and_impossible_name_lengths(self) -> None:
        file = CompoundFile([Entry("Item", b"")])
        file.data[file.entry(0) + 66] = 1
        self.assert_damaged(file.data)
        for length in (0, 2, 5, 66, 0xFFFE):
            with self.subTest(length=length):
                file = CompoundFile([Entry("Item", b"")])
                struct.pack_into("<H", file.data, file.entry(1) + 64, length)
                self.assert_damaged(file.data)

    def test_five_thousand_right_siblings_take_one_directory_pass(self) -> None:
        class Counted(io.BytesIO):
            fetched = 0

            def read(self, size: int | None = -1) -> bytes:
                data = super().read(size)
                self.fetched += len(data)
                return data

        file = many_siblings()
        source = Counted(file.data)
        walked = compound.open(source)
        self.assertEqual(len(walked.children), 5000)
        self.assertFalse(any(child.storage for child in walked.children.values()))
        # Each entry once, plus header and links. A walk from the head for
        # every directory page would repeatedly fetch earlier FAT entries.
        self.assertLessEqual(source.fetched, len(file.data))

    def test_fat_location_beyond_header_is_used(self) -> None:
        payload = bytes(8 * 1024 * 1024) + b"Invented ending"
        file = CompoundFile([Entry("Large", payload)])
        self.assertGreater(len(file.fat), 109)
        walked = compound.open(io.BytesIO(file.data))
        self.assertEqual(walked.read(walked.children["LARGE"], len(payload) - 6, 6), payload[-6:])

        page = file.sector(file.difat.start)
        self.assert_damaged(file.data[:page + 3])
        # The last declared DIFAT page may end with free, but not with a link back to itself.
        for link, damaged in ((FREE, False), (file.difat.start, True)):
            looped = file.data.copy()
            struct.pack_into("<I", looped, page + file.sector_size - 4, link)
            if damaged:
                self.assert_damaged(looped)
            else:
                compound.open(io.BytesIO(looped))
        # Make the first DIFAT page point to itself before the declared last page.
        struct.pack_into("<I", file.data, 72, 2)
        struct.pack_into("<I", file.data, page + file.sector_size - 4, file.difat.start)
        self.assert_damaged(file.data)

    def test_cut_inside_required_fat_link(self) -> None:
        file = CompoundFile([Entry(f"Item {i}", b"") for i in range(4)])
        # The directory occupies two sectors. Leave the second FAT word incomplete.
        self.assert_damaged(file.data[:file.sector(file.fat.start) + 7])

    def test_cut_inside_directory_entry(self) -> None:
        file = CompoundFile([Entry("Item", b"")])
        # Put the directory beyond the FAT so the cut leaves every earlier lookup intact.
        last = len(file.data) // file.sector_size - 1
        struct.pack_into("<I", file.data, 48, last)
        file.link(0, FREE)
        file.link(last, END)
        file.data.extend(file.data[file.entry(0):file.entry(2) - 1])
        self.assert_damaged(file.data)

    def test_cut_inside_mini_fat(self) -> None:
        file = CompoundFile([Entry("Item", PAYLOAD[:128])])
        page = struct.unpack_from("<I", file.data, 60)[0]
        last = len(file.data) // file.sector_size - 1
        struct.pack_into("<I", file.data, 60, last)
        file.link(page, FREE)
        file.link(last, END)
        start = file.sector(page)
        file.data.extend(file.data[start:start + 3])
        walked = compound.open(io.BytesIO(file.data))
        with self.assertRaises(compound.CompoundError):
            walked.read(walked.children["ITEM"], 64, 1)

    def test_cut_inside_mini_stream(self) -> None:
        file = CompoundFile([Entry("Item", PAYLOAD[:128])])
        start = struct.unpack_from("<I", file.data, file.entry(0) + 116)[0]
        walked = compound.open(io.BytesIO(file.data[:file.sector(start) + 65]))
        item = walked.children["ITEM"]
        self.assertTrue(walked.read(item, 63, 2) == PAYLOAD[63:65])
        with self.assertRaises(compound.CompoundError):
            walked.read(item, 65, 1)

    def test_short_final_sector_supplies_only_its_available_bytes(self) -> None:
        file = CompoundFile([Entry("Ledger", PAYLOAD)])
        end = file.data.index(PAYLOAD) + len(PAYLOAD)
        for missing in (0, 1):
            walked = compound.open(io.BytesIO(file.data[: end - missing]))
            ledger = walked.children["LEDGER"]
            offset = len(PAYLOAD) - 5
            self.assertEqual(walked.read(ledger, offset, 4), PAYLOAD[-5:-1])
            if missing:
                with self.assertRaises(compound.CompoundError):
                    walked.read(ledger, offset, 5)
            else:
                self.assertEqual(walked.read(ledger, offset, 5), PAYLOAD[-5:])

    def test_required_header_values(self) -> None:
        for version in (3, 4):
            file = CompoundFile([], version=version)
            for offset in (0, 26, 28, 30, 32, 56):
                with self.subTest(version=version, offset=offset):
                    damaged = file.data.copy()
                    damaged[offset] ^= 1
                    with self.assertRaises(compound.CompoundError) as caught:
                        compound.open(io.BytesIO(damaged))
                    self.assertEqual(caught.exception.args, ())

    def test_impossible_counts_refused_before_any_sector_read(self) -> None:
        class HeaderOnly(io.BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                if self.tell() != 0 or size != 512:
                    raise AssertionError
                return super().read(size)

        for offset in (44, 64, 72):
            with self.subTest(offset=offset):
                file = CompoundFile([])
                struct.pack_into("<I", file.data, offset, len(file.data) // file.sector_size)
                with self.assertRaises(compound.CompoundError):
                    compound.open(HeaderOnly(file.data))

    def test_signature_alone_and_file_shorter_than_three_sectors(self) -> None:
        file = CompoundFile([])
        for length in (8, 511, len(file.data) - 1):
            with self.subTest(length=length), self.assertRaises(compound.CompoundError):
                compound.open(io.BytesIO(file.data[:length]))

    def test_source_fault_escapes_typing_alone_and_aborts_a_zip(self) -> None:
        fault = OSError()
        walk = compound.open

        def failing_walk(source: BinaryIO) -> compound.Compound:
            # The signature already matched. Fail the file object's header read.
            with patch.object(source, "read", side_effect=fault):
                return walk(source)

        with TemporaryDirectory() as directory, patch.object(compound, "open", failing_walk):
            source = Path(directory) / "input"
            output = Path(directory) / "output"
            source.write_bytes(word_file())
            with self.assertRaises(OSError) as alone:
                filetype.format_of(source)
            self.assertIs(alone.exception, fault)

            with zipfile.ZipFile(source, "w") as bundle:
                bundle.writestr("first.txt", word_file())
                bundle.writestr("next.txt", b"Invented ending.")
            with self.assertRaises(OSError) as member:
                archive.read_path(source, output, Limits())
            self.assertIs(member.exception, fault)
