"""The zip reader's member wire and scratch bound."""

import stat
import struct
import unittest
import zipfile
import zlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unittest.mock import patch

from compound_files import CompoundFile, word_file

from gideon.parse import archive
from gideon.parse.limits import MEMBER_SIZE_BYTES, LimitExceeded, Limits, ReaderRefusal
from gideon.parse.members import MAX_PATH_CHARS, Closing, Member, MemberWriter, Splitter
from gideon.parse.readers import READERS, load_reader

# Invented paths and data for the archives and their members.
_NOTE = b"An invented message from the moon.\n"


def _zip(files: dict[str, bytes]) -> bytes:
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, body in files.items():
            bundle.writestr(name, body)
    return stream.getvalue()


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "input"
        self.output = Path(directory.name) / "output"

    def read(self, data: bytes, counts: Closing, limits: Limits | None = None) -> list[tuple[Member, bytes]]:
        self.source.write_bytes(data)
        reader = load_reader(READERS["zip"])
        self.assertIs(reader, archive.read_path)
        reader(self.source, self.output, limits or Limits())
        with self.output.open("rb") as wire:
            splitter = Splitter(wire, MEMBER_SIZE_BYTES)
            result = [(member, b"".join(blocks)) for member, blocks in splitter]
            self.assertEqual(splitter.closing, counts)
            return result

    def test_three_files_in_directory_order(self) -> None:
        files = {"z.txt": _NOTE * 4000, "café/": b"", "café/a.txt": b"Star", "b.txt": _NOTE}
        result = self.read(_zip(files), Closing(3, {}, 1))
        texts = [(path, data) for path, data in files.items() if not path.endswith("/")]
        self.assertEqual(result, [
            (Member(position, path, "text", len(data)), data)
            for position, (path, data) in enumerate(texts)
        ])

    def test_word_member_typed_from_its_directory_under_a_lying_name(self) -> None:
        data = _zip({"[Content_Types].xml": b"", "word/document.xml": _NOTE})
        self.assertEqual(self.read(_zip({"letter.txt": data}), Closing(1, {}, 0)), [
            (Member(0, "letter.txt", "word", len(data)), data),
        ])

    def test_compound_refusals_leave_the_next_member_readable(self) -> None:
        data = _zip({
            "cut.txt": bytes(CompoundFile([]).data[:8]),
            "protected.txt": word_file(encrypted=True),
            "next.txt": _NOTE,
        })
        cut, protected, following = self.read(data, Closing(1, {"damaged": 1, "encrypted": 1}, 0))
        self.assertEqual(cut[0], Member(0, "cut.txt", reason="damaged"))
        self.assertEqual(protected[0], Member(1, "protected.txt", reason="encrypted"))
        self.assertFalse(cut[1] or protected[1])
        self.assertEqual(following, (Member(2, "next.txt", "text", len(_NOTE)), _NOTE))

    def test_refused_member_and_path_keep_the_next_position(self) -> None:
        files = {"empty.txt": b"", "../outside.txt": _NOTE, "next.txt": _NOTE}
        self.assertEqual(self.read(_zip(files), Closing(1, {"empty": 1, "path": 1}, 0)), [
            (Member(0, "empty.txt", reason="empty"), b""),
            (Member(1, reason="path"), b""),
            (Member(2, "next.txt", "text", len(_NOTE)), _NOTE),
        ])
        self.assertNotIn(b"outside", self.output.read_bytes())

    def test_bad_paths_have_no_spelling_and_leave_the_next_path_intact(self) -> None:
        for path in ("../x", "a\\..\\x", "C:x", "\\\\share\\x", "x\ny", "x\x85y", "x" * (MAX_PATH_CHARS + 1)):
            with self.subTest(path=path[:10]):
                data = _zip({path: _NOTE, "next.txt": _NOTE})
                self.assertEqual(self.read(data, Closing(1, {"path": 1}, 0)), [
                    (Member(0, reason="path"), b""),
                    (Member(1, "next.txt", "text", len(_NOTE)), _NOTE),
                ])

    def test_header_refusals_precede_opening_and_keep_the_first_reason(self) -> None:
        for path, mode, method, flags, reason in (
            ("../x", stat.S_IFLNK, 99, 1, "path"),
            ("link", stat.S_IFLNK, zipfile.ZIP_STORED, 0, "unsupported"),
            ("pipe", stat.S_IFIFO, zipfile.ZIP_STORED, 1, "unsupported"),
            ("method", stat.S_IFREG, 99, 1, "unsupported"),
            ("locked", stat.S_IFREG, zipfile.ZIP_DEFLATED, 1, "encrypted"),
        ):
            with self.subTest(path=path):
                data = bytearray(_zip({path: _NOTE}))
                directory = data.index(b"PK\x01\x02")
                struct.pack_into("<HH", data, directory + 8, flags, method)
                struct.pack_into("<I", data, directory + 38, mode << 16)
                with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError):
                    result = self.read(bytes(data), Closing(0, {reason: 1}, 0))
                self.assertEqual(result, [(Member(0, None if reason == "path" else path, reason=reason), b"")])

    def test_unreadable_bzip_stream_is_member_damage(self) -> None:
        wire = BytesIO()
        with zipfile.ZipFile(wire, "w", compression=zipfile.ZIP_BZIP2) as bundle:
            bundle.writestr("broken", _NOTE)
        data = wire.getvalue().replace(b"BZh", b"XXX", 1)
        self.assertEqual(self.read(data, Closing(0, {"damaged": 1}, 0)), [
            (Member(0, "broken", reason="damaged"), b""),
        ])

    def test_stream_size_crc_and_overlap_damage_only_one_member(self) -> None:
        original = _zip({"bad": _NOTE, "next": _NOTE})
        directory = original.index(b"PK\x01\x02")
        for fault in ("size", "crc", "overlap", "deflate"):
            with self.subTest(fault=fault):
                data = bytearray(original)
                if fault == "size":
                    # The prefix alone has a matching CRC, so trusting its length would accept it.
                    struct.pack_into("<I", data, directory + 24, len(_NOTE) - 1)
                    struct.pack_into("<I", data, directory + 16, zlib.crc32(_NOTE[:-1]))
                elif fault == "crc":
                    data[directory + 16] ^= 1
                elif fault == "overlap":
                    size, = struct.unpack_from("<I", data, directory + 20)
                    struct.pack_into("<I", data, directory + 20, size + 1)
                else:
                    # A reserved deflate block type fails before the CRC check.
                    data[30 + len("bad")] = 7
                self.assertEqual(self.read(bytes(data), Closing(1, {"damaged": 1}, 0)), [
                    (Member(0, "bad", reason="damaged"), b""),
                    (Member(1, "next", "text", len(_NOTE)), _NOTE),
                ])

    def test_size_and_ratio_follow_inflated_blocks_and_clear_partial_data(self) -> None:
        body = _NOTE * 5000
        data = bytearray(_zip({"big": body, "next": _NOTE}))
        directory = data.index(b"PK\x01\x02")
        struct.pack_into("<I", data, directory + 24, 1)
        limits = Limits(member_ratio=1, member_ratio_floor_bytes=len(body) // 2)
        for ceiling, reason in ((len(body) // 2, "too-large"), (len(body), "ratio")):
            with self.subTest(reason=reason), patch.object(archive, "MEMBER_SIZE_BYTES", ceiling):
                result = self.read(bytes(data), Closing(1, {reason: 1}, 0), limits)
                self.assertEqual(result, [
                    (Member(0, "big", reason=reason), b""),
                    (Member(1, "next", "text", len(_NOTE)), _NOTE),
                ])

    def test_nested_zip_is_carried_whole(self) -> None:
        nested = _zip({"hidden.txt": _NOTE})
        outer = _zip({"bundle.txt": nested})
        with patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=zipfile.ZipFile.open) as opened:
            result = self.read(outer, Closing(1, {}, 0))
            opened.assert_called_once()
        self.assertEqual(result, [(Member(0, "bundle.txt", "zip", len(nested)), nested)])

    def assert_refused(self, data: bytes, reason: str) -> None:
        self.source.write_bytes(data)
        with self.assertRaises(ReaderRefusal) as caught:
            archive.read_path(self.source, self.output, Limits())
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(caught.exception.args, (reason,))
        self.assertFalse(self.output.exists())

    def test_spanning_markers_and_end_record_disks_precede_the_library(self) -> None:
        data = _zip({"invented.txt": _NOTE})
        end = data.rindex(b"PK\x05\x06")
        with patch.object(zipfile, "ZipFile", side_effect=AssertionError("opened a split zip")):
            for marker in (b"PK\x07\x08", b"PK00"):
                with self.subTest(marker=marker):
                    self.assert_refused(marker + data, "split")
            for offset in (4, 6):
                with self.subTest(offset=offset):
                    copy = bytearray(data)
                    struct.pack_into("<H", copy, end + offset, 1)
                    self.assert_refused(bytes(copy), "split")

    def test_zip64_locator_and_end_record(self) -> None:
        data = _zip({"note.txt": _NOTE})
        end = data.rindex(b"PK\x05\x06")
        size, offset = struct.unpack_from("<II", data, end + 12)
        record = struct.pack("<4sQ2H2I4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 1, 1, size, offset)
        locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, end, 1)
        body = data[:end] + record + locator + data[end:]
        self.assertEqual(self.read(body, Closing(1, {}, 0)), [(Member(0, "note.txt", "text", len(_NOTE)), _NOTE)])
        self.output.unlink()
        with patch.object(zipfile, "ZipFile", side_effect=AssertionError("opened a split zip")):
            for location, word in ((end + 16, 1), (end + 20, 1), (end + len(record) + 4, 1),
                                   (end + len(record) + 16, 2)):
                with self.subTest(location=location):
                    copy = bytearray(body)
                    struct.pack_into("<I", copy, location, word)
                    self.assert_refused(bytes(copy), "split")
        copy = bytearray(body)
        struct.pack_into("<QQ", copy, end + 24, 2, 2)
        self.assert_refused(bytes(copy), "damaged")

    def test_short_copy_bad_directory_and_joined_archives(self) -> None:
        data = _zip({"invented.txt": _NOTE})
        for body in (data[:-1], data.replace(b"PK\x01\x02", b"NOPE"), data + _zip({"next.txt": _NOTE})):
            with self.subTest(size=len(body)):
                self.assert_refused(body, "damaged")

    def test_end_counts_must_match_the_directory_including_directories(self) -> None:
        data = _zip({"folder/": b"", "folder/note.txt": _NOTE})
        end = data.rindex(b"PK\x05\x06")
        for here, total in ((1, 1), (1, 2), (2, 3), (3, 3)):
            with self.subTest(here=here, total=total):
                copy = bytearray(data)
                struct.pack_into("<HH", copy, end + 8, here, total)
                self.assert_refused(bytes(copy), "damaged")

    def test_trailing_zeros_leave_the_archive_readable(self) -> None:
        data = _zip({"letter.txt": _NOTE}) + bytes(4096)
        self.assertEqual(self.read(data, Closing(1, {}, 0)), [(Member(0, "letter.txt", "text", len(_NOTE)), _NOTE)])

    def test_directories_alone_are_empty(self) -> None:
        for body in (_zip({}), _zip({"a/": b"", "a/b/": b""})):
            with self.subTest(size=len(body)):
                self.assert_refused(body, "empty")

    def test_count_only_files_and_check_before_inflating_the_first(self) -> None:
        files = {"one.txt": _NOTE, "folder/": b"", "folder/two.txt": _NOTE}
        self.source.write_bytes(_zip(files))
        with (
            patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("member inflated")),
            self.assertRaises(LimitExceeded) as caught,
        ):
            archive.read_path(self.source, self.output, Limits(member_count=1))
        self.assertEqual(caught.exception.reason, "members")
        self.assertFalse(self.output.exists())
        archive.read_path(self.source, self.output, Limits(member_count=2))
        with self.output.open("rb") as wire:
            splitter = Splitter(wire, MEMBER_SIZE_BYTES)
            self.assertEqual([member.path for member, _ in splitter], ["one.txt", "folder/two.txt"])
            self.assertEqual(splitter.closing, Closing(2, {}, 1))

    def test_written_during_inflation(self) -> None:
        data = _NOTE * 5000
        size = self.source.write_bytes(_zip({"large.txt": data}))
        header = BytesIO()
        MemberWriter(header, len(data))
        limits = Limits(scratch_bytes=size + len(header.getvalue()) + len(data) - 1)
        with (
            patch.object(archive, "format_of") as identify,
            self.assertRaises(LimitExceeded) as caught,
        ):
            archive.read_path(self.source, self.output, limits)
        self.assertEqual(caught.exception.reason, "written")
        identify.assert_not_called()
        self.assertEqual(self.output.read_bytes(), header.getvalue())

    def test_written_while_copying_to_wire(self) -> None:
        size = self.source.write_bytes(_zip({"note": _NOTE}))
        wire = BytesIO()
        writer = MemberWriter(wire, MEMBER_SIZE_BYTES)
        writer.carry("note", "text", BytesIO(_NOTE))
        limits = Limits(scratch_bytes=size + len(wire.getvalue()) + len(_NOTE) - 1)
        with self.assertRaises(LimitExceeded) as caught:
            archive.read_path(self.source, self.output, limits)
        self.assertEqual(caught.exception.reason, "written")
        self.assertEqual(self.output.read_bytes(), wire.getvalue()[:-len(_NOTE)])

    def test_zstandard_member_is_read_where_the_runtime_decodes_it(self) -> None:
        method = getattr(zipfile, "ZIP_ZSTANDARD", None)
        if method is None or not archive._ZSTANDARD:
            self.skipTest("this interpreter has no Zstandard decoder")
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w", compression=method) as bundle:
            bundle.writestr("packed.txt", _NOTE)
        self.assertEqual(self.read(stream.getvalue(), Closing(1, {}, 0)),
                         [(Member(0, "packed.txt", "text", len(_NOTE)), _NOTE)])

    def test_a_unicode_path_field_names_the_member(self) -> None:
        stored, shown = "resume.txt", "résumé.txt"
        extra = struct.pack("<B I", 1, zlib.crc32(stored.encode("ascii"))) + shown.encode("utf-8")
        entry = zipfile.ZipInfo(stored)
        entry.extra = struct.pack("<HH", 0x7075, len(extra)) + extra
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w") as bundle:
            bundle.writestr(entry, _NOTE)
        self.assertEqual(self.read(stream.getvalue(), Closing(1, {}, 0)),
                         [(Member(0, shown, "text", len(_NOTE)), _NOTE)])

    def test_an_undecodable_local_name_is_one_damaged_member(self) -> None:
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w") as bundle:
            first = zipfile.ZipInfo("first.txt")
            first.flag_bits |= 0x800
            bundle.writestr(first, _NOTE)
            bundle.writestr("next.txt", _NOTE)
        data = bytearray(stream.getvalue())
        # The local header's name opens at byte 30 and is not covered by the member's check value.
        data[30] = 0xFF
        self.assertEqual(self.read(bytes(data), Closing(1, {"damaged": 1}, 0)), [
            (Member(0, "first.txt", reason="damaged"), b""),
            (Member(1, "next.txt", "text", len(_NOTE)), _NOTE),
        ])

    def _methods(self) -> list[int]:
        methods = [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA]
        zstandard = getattr(zipfile, "ZIP_ZSTANDARD", None)
        if zstandard is not None and zstandard in archive._METHODS:
            methods.append(zstandard)
        return methods

    def test_each_method_the_reader_decodes_itself_round_trips(self) -> None:
        for method in self._methods():
            with self.subTest(method=method):
                stream = BytesIO()
                with zipfile.ZipFile(stream, "w", compression=method) as bundle:
                    bundle.writestr("note.txt", _NOTE * 3000)
                self.assertEqual(self.read(stream.getvalue(), Closing(1, {}, 0)),
                                 [(Member(0, "note.txt", "text", len(_NOTE) * 3000), _NOTE * 3000)])

    def test_an_expanding_member_under_each_such_method_is_refused_alone(self) -> None:
        for method in self._methods():
            with self.subTest(method=method):
                stream = BytesIO()
                with zipfile.ZipFile(stream, "w", compression=method) as bundle:
                    bundle.writestr("expands.txt", b"a" * (8 * 1024**2))
                    bundle.writestr("next.txt", _NOTE)
                self.assertEqual(self.read(stream.getvalue(), Closing(1, {"ratio": 1}, 0)), [
                    (Member(0, "expands.txt", reason="ratio"), b""),
                    (Member(1, "next.txt", "text", len(_NOTE)), _NOTE),
                ])

    def test_a_local_method_unlike_the_directory_is_one_damaged_member_on_every_runtime(self) -> None:
        for method in [zipfile.ZIP_DEFLATED, *self._methods()]:
            with self.subTest(method=method):
                stream = BytesIO()
                with zipfile.ZipFile(stream, "w", compression=method) as bundle:
                    bundle.writestr("first.txt", _NOTE)
                    bundle.writestr("next.txt", _NOTE)
                data = bytearray(stream.getvalue())
                # The first local header's method field sits at byte 8; the directory keeps the real one.
                data[8:10] = struct.pack("<H", zipfile.ZIP_STORED)
                self.assertEqual(self.read(bytes(data), Closing(1, {"damaged": 1}, 0)), [
                    (Member(0, "first.txt", reason="damaged"), b""),
                    (Member(1, "next.txt", "text", len(_NOTE)), _NOTE),
                ])

    def test_the_reasons_hold_where_the_library_refuses_a_method_unlike_the_local_header(self) -> None:
        # CPython 3.14.11 (gh-161945) refuses to open a member under a method its local header
        # does not name; this stands in for that check on any runtime.
        opened = zipfile.ZipFile.open

        def strict(bundle: zipfile.ZipFile, name: str | zipfile.ZipInfo, mode: Literal["r", "w"] = "r",
                   pwd: bytes | None = None, *, force_zip64: bool = False) -> object:
            if mode == "r":
                info = name if isinstance(name, zipfile.ZipInfo) else bundle.getinfo(name)
                assert bundle.fp is not None
                bundle.fp.seek(info.header_offset)
                (local,) = struct.unpack_from("<H", bundle.fp.read(30), 8)
                if local != info.compress_type:
                    raise zipfile.BadZipFile("the local header names another method")
            return opened(bundle, name, mode, pwd, force_zip64=force_zip64)

        with patch.object(zipfile.ZipFile, "open", strict):
            self.test_an_expanding_member_under_each_such_method_is_refused_alone()
            self.test_each_method_the_reader_decodes_itself_round_trips()

    def test_a_unicode_path_field_cut_at_a_nul_names_no_path(self) -> None:
        stored = "cut.txt"
        extra = struct.pack("<B I", 1, zlib.crc32(stored.encode("ascii"))) + b"shown\x00.txt"
        entry = zipfile.ZipInfo(stored)
        entry.extra = struct.pack("<HH", 0x7075, len(extra)) + extra
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w") as bundle:
            bundle.writestr(entry, _NOTE)
            bundle.writestr("next.txt", _NOTE)
        self.assertEqual(self.read(stream.getvalue(), Closing(1, {"path": 1}, 0)), [
            (Member(0, reason="path"), b""),
            (Member(1, "next.txt", "text", len(_NOTE)), _NOTE),
        ])

    def test_only_a_marked_stream_must_reach_its_end_mark(self) -> None:
        class Unending:
            eof = False
            needs_input = True

            def decompress(self, data: bytes, max_length: int = -1) -> bytes:
                return data

        self.assertEqual(list(archive._stepped(iter([b"ab", b"c"]), Unending(), marked=False)), [b"ab", b"c"])
        with self.assertRaises(EOFError):
            list(archive._stepped(iter([b"ab"]), Unending()))
