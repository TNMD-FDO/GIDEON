"""A changing production over a fake pinned tree and a temporary object store."""

import errno
import hashlib
import os
import stat
import struct
import tempfile
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from forms_harness import command_form

from gideon.api import process
from gideon.host import cas, importwalk, report
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, RealHost, WalkDirectory, WalkEntry, WalkFile
from gideon.parse import limits

FOLDER = Path("/fictional/fixture-production")
MOUNT = 41


def item(
    name: bytes, inode: int, *, mode: int = stat.S_IFREG, size: int = 1, mount: int | None = MOUNT, device: int = 7,
) -> WalkEntry:
    info = os.stat_result((mode, inode, device, 1, 0, 0, size, 0, 0, 0), {"st_mtime_ns": 123456789})
    return WalkEntry(name, info, mount)


class FakeWalkHost(RealHost):
    """Only the store uses the local disk. Each open pins the then-current fake object."""

    def __init__(self) -> None:
        super().__init__()
        self.tree: dict[int, list[WalkEntry]] = {1: []}
        self.swaps: dict[int, WalkEntry] = {}
        self.contents: dict[int, tuple[bytes | OSError, ...]] = {}
        self.live: dict[int, int] = {}
        self.peak = 0
        self.next_descriptor = 0
        self.opened: list[int] = []
        self.listed: list[int] = []
        self.consumed: list[int] = []
        self.files_open = 0

    def lstat(self, path: PathLike) -> os.stat_result:
        return item(b"fixture", 1, mode=stat.S_IFDIR | 0o700).stat

    def access_acl(self, path: PathLike) -> bytes | None:
        return None

    def _pin(self, entry: WalkEntry) -> WalkDirectory:
        assert entry.mount_id is not None
        self.next_descriptor += 1
        self.live[self.next_descriptor] = entry.stat.st_ino
        self.peak = max(self.peak, len(self.live))
        self.opened.append(entry.stat.st_ino)
        return WalkDirectory(self.next_descriptor, entry.stat, entry.mount_id)

    def open_directory(self, path: PathLike) -> WalkDirectory:
        assert path == FOLDER
        return self._pin(item(b"root", 1, mode=stat.S_IFDIR))

    def _lookup(self, parent: WalkDirectory, name: bytes) -> WalkEntry:
        for entry in self.tree[self.live[parent.descriptor]]:
            if entry.name == name:
                entry = self.swaps.get(entry.stat.st_ino, entry)
                if stat.S_ISLNK(entry.stat.st_mode):
                    raise OSError(errno.ELOOP, "fixture link", name)
                return entry
        raise FileNotFoundError(name)

    def open_directory_at(self, parent: WalkDirectory, name: bytes) -> WalkDirectory:
        return self._pin(self._lookup(parent, name))

    def close_directory(self, directory: WalkDirectory) -> None:
        del self.live[directory.descriptor]

    def list_directory(
        self, directory: WalkDirectory, *, stopped: Callable[[], bool] | None = None,
    ) -> list[WalkEntry]:
        del stopped
        inode = self.live[directory.descriptor]
        self.listed.append(inode)
        if inode not in self.tree:
            raise PermissionError("fixture-private")
        return self.tree[inode].copy()

    @contextmanager
    def open_file_at(self, parent: WalkDirectory, name: bytes, piece_size: int) -> Iterator[WalkFile]:
        entry = self._lookup(parent, name)
        inode = entry.stat.st_ino
        self.opened.append(inode)
        assert entry.mount_id is not None
        assert piece_size == importwalk.READ_PIECE_BYTES

        def pieces() -> Iterator[bytes]:
            self.consumed.append(inode)
            for piece in self.contents[inode]:
                if isinstance(piece, OSError):
                    raise piece
                yield piece

        self.files_open += 1
        try:
            yield WalkFile(entry.stat, entry.mount_id, pieces())
        finally:
            self.files_open -= 1


class ImportWall(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeWalkHost()
        self.name = "2099-08-14-09"
        self.folder = FOLDER / self.name

    def refusal(self, name: str) -> Problem:
        answer = importwalk.check_wall(self.host, FOLDER, name)
        assert isinstance(answer, Problem)
        for private in ("fixture", name, "fictional"):
            self.assertNotIn(private, repr(answer))
        self.assertTrue(answer.fix)
        return answer

    def test_bad_home_stops_before_the_folder_with_the_provision_fix_in_both_forms(self) -> None:
        directory = stat.S_IFDIR | 0o700
        for installed in (False, True):
            with command_form(installed):
                for bad in (
                    FileNotFoundError("fixture"), PermissionError("fixture"),
                    item(b"link", 1, mode=stat.S_IFLNK).stat, item(b"file", 1).stat,
                    os.stat_result((directory, 1, 1, 1, 123, 0, 0, 0, 0, 0)),
                    *(item(b"open", 1, mode=directory | bit).stat for bit in (0o40, 0o20, 0o10, 0o4, 0o2, 0o1)),
                ):
                    with (
                        self.subTest(home=bad, installed=installed),
                        patch.object(self.host, "lstat", side_effect=[bad]) as inspect,
                    ):
                        refusal = self.refusal(self.name)
                        self.assertIn(report.command("host provision --only disk-layout"), refusal.fix)
                        inspect.assert_called_once_with(FOLDER)

    def test_mode_only_acl_passes_but_even_a_masked_named_entry_refuses(self) -> None:
        # Linux access ACL: owner rwx, owning group and other denied.
        owner = struct.pack("<HHI", 1, 7, 0xFFFFFFFF)
        group = struct.pack("<HHI", 4, 0, 0xFFFFFFFF)
        other = struct.pack("<HHI", 32, 0, 0xFFFFFFFF)
        named = struct.pack("<HHI", 2, 7, 123)
        mask = struct.pack("<HHI", 16, 0, 0xFFFFFFFF)
        header = struct.pack("<I", 2)
        with patch.object(self.host, "access_acl", return_value=header + owner + group + other) as acl:
            self.assertEqual(importwalk.check_wall(self.host, FOLDER, self.name), self.folder)
            acl.assert_called_once_with(FOLDER)
        # Provision judges mode and owner alone, so an entry beyond the mode takes a fix of its own.
        for bad in (header + owner + named + group + mask + other, b"malformed"):
            with self.subTest(acl=bad), patch.object(self.host, "access_acl", side_effect=[bad]):
                self.assertIn("setfacl -b", self.refusal(self.name).fix)
        with patch.object(self.host, "access_acl", side_effect=[PermissionError("fixture")]):
            self.assertEqual(self.refusal(self.name).fix, cas.provision_fix())

    def test_access_acl_reads_the_attribute_without_following_a_link_and_fails_closed(self) -> None:
        host = RealHost()
        with patch.object(os, "getxattr", return_value=b"fixture-acl") as read:
            self.assertEqual(host.access_acl(FOLDER), b"fixture-acl")
            read.assert_called_once_with(FOLDER, "system.posix_acl_access", follow_symlinks=False)
        with patch.object(os, "getxattr", side_effect=OSError(errno.ENODATA, "fixture", FOLDER)):
            self.assertIsNone(host.access_acl(FOLDER))
        with (
            patch.object(os, "getxattr", side_effect=OSError(errno.EIO, "fixture", FOLDER)),
            self.assertRaises(OSError) as error,
        ):
            host.access_acl(FOLDER)
        self.assertNotIn("fixture", repr(error.exception))

    def test_invalid_names_never_reach_a_lookup(self) -> None:
        with patch.object(self.host, "lstat") as inspect:
            for name in ("../fixture", "2099-8-14-09", self.name + "\n", self.name + "/fixture"):
                self.assertIn("digits", self.refusal(name).fix)
            inspect.assert_not_called()

    def test_folder_must_be_present_and_a_real_directory_but_its_mode_and_owner_are_its_own(self) -> None:
        home = self.host.lstat(FOLDER)
        for bad in (
            FileNotFoundError("fixture"), PermissionError("fixture"),
            item(b"link", 2, mode=stat.S_IFLNK).stat, item(b"file", 2).stat,
        ):
            with self.subTest(folder=bad), patch.object(self.host, "lstat", side_effect=[home, bad]):
                self.refusal(self.name)
        mounted = os.stat_result((stat.S_IFDIR | 0o777, 2, 5, 1, 456, 123, 0, 0, 0, 0))
        with patch.object(self.host, "lstat", side_effect=[home, mounted]) as inspect:
            self.assertEqual(importwalk.check_wall(self.host, FOLDER, self.name), self.folder)
            self.assertEqual([call.args[0] for call in inspect.call_args_list], [FOLDER, self.folder])


class ProductionWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeWalkHost()
        self.store = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.assert_closed)

    def assert_closed(self) -> None:
        self.assertEqual(self.host.live, {})
        self.assertEqual(self.host.files_open, 0)

    def start(self) -> importwalk.Walk:
        result = self.enterContext(importwalk.walk(self.host, FOLDER, store_root=self.store))
        if isinstance(result, Problem):
            self.fail(result)
        return result

    def test_limits_and_name_grammar(self) -> None:
        self.assertEqual(importwalk.SIZE_LIMIT_BYTES, process.SIZE_LIMIT_BYTES)
        self.assertEqual(importwalk.SIZE_LIMIT_BYTES, limits.MEMBER_SIZE_BYTES)
        self.assertIsNotNone(importwalk.NAME_SHAPE.fullmatch("2099-03-07-01"))
        for name in ("2099-3-07-01", "2099-03-07-1", "2099-03-07-012", "2099-03-07-０１", "2099-03-07-01\n", "../fixture"):
            self.assertIsNone(importwalk.NAME_SHAPE.fullmatch(name))

    def test_byte_order_depth_first_and_key_from_the_original_relative_bytes(self) -> None:
        self.host.tree[1] = [item(b"fixture.", 3), item(b"fixture", 2, mode=stat.S_IFDIR), item(b"A", 4)]
        self.host.tree[2] = [item(b"\xff", 5), item(b"z", 6), item(b"\x80", 7)]
        self.host.contents[6] = (b"x",)
        walk = self.start()
        self.assertEqual(self.host.opened, [1, 2])
        self.assertEqual(self.host.consumed, [])
        expected = [b"A", b"fixture/z", b"fixture/\x80", b"fixture/\xff", b"fixture."]
        self.assertEqual([entry.relative for entry in walk.entries], expected)
        self.assertEqual([entry.path_key for entry in walk.entries], [hashlib.sha256(path).hexdigest() for path in expected])
        entry = walk.entries[1]
        self.assertEqual(entry.path, "fixture/z")
        self.assertEqual((entry.size, entry.mtime_ns, entry.device, entry.inode, entry.mount_id), (1, 123456789, 7, 6, MOUNT))
        result, = walk.read([entry])
        for value in (walk, walk.entries, result):
            self.assertNotIn("fixture", repr(value))

    def test_unsafe_bytes_are_escaped_individually_and_never_read(self) -> None:
        self.host.tree[1] = [item(b"fixture", 2, mode=stat.S_IFDIR)]
        self.host.tree[2] = [
            item(b"bad-\xff\xc3(", 3), item(b"controls-\t\r\n\x7f", 4),
            item("é\u0085\u2028\u2029".encode(), 5), item("safe-雪".encode(), 6),
        ]
        walk = self.start()
        self.assertEqual([(entry.path, entry.reason) for entry in walk.entries], [
            (r"fixture/bad-\xff\xc3(", "path"),
            (r"fixture/controls-\x09\x0d\x0a\x7f", "path"),
            ("fixture/safe-雪", None),
            (r"fixture/é\xc2\x85\xe2\x80\xa8\xe2\x80\xa9", "path"),
        ])
        self.assertEqual(walk.bytes_to_store, walk.entries[2].size)
        refused = [entry for entry in walk.entries if entry.reason]
        results = list(walk.read(refused))
        self.assertEqual(results, [importwalk.Result(entry, None, "path") for entry in refused])
        self.assertEqual(self.host.opened, [1, 2])
        self.assertEqual(self.host.consumed, [])
        self.assertNotIn("fixture", repr(results))

    def test_escape_and_length_collisions_keep_the_original_keys(self) -> None:
        prefix = "ñ" * importwalk.MAX_PATH_CHARS
        names = [b"fixture-\t", br"fixture-\x09", prefix.encode(), (prefix + "a").encode(), (prefix + "b").encode()]
        self.host.tree[1] = [item(name, inode) for inode, name in enumerate(names, 2)]
        walk = self.start()
        self.assertEqual([entry.path for entry in walk.entries], [r"fixture-\x09", r"fixture-\x09", prefix, prefix, prefix])
        self.assertEqual([entry.reason for entry in walk.entries], ["path", None, None, "path", "path"])
        self.assertEqual([entry.path_key for entry in walk.entries], [hashlib.sha256(raw).hexdigest() for raw in names])
        self.assertEqual(len({entry.path_key for entry in walk.entries}), len(names))
        self.assertEqual(walk.bytes_to_store, 2)
        self.assertNotIn("fixture", repr(walk.entries))

    def test_expansion_is_cut_to_the_bound_even_when_the_original_fits(self) -> None:
        bound = importwalk.MAX_PATH_CHARS
        raw = b"\t" + b"x" * (bound - 1)
        self.host.tree[1] = [item(raw, 2)]
        walk = self.start()
        entry, = walk.entries
        self.assertEqual(entry.path, (r"\x09" + "x" * bound)[:bound])
        self.assertEqual(entry.reason, "path")
        self.assertEqual(walk.bytes_to_store, 0)

    def test_classification_precedes_reads_and_sizes_only_the_regular_candidates(self) -> None:
        limit = importwalk.SIZE_LIMIT_BYTES
        self.host.tree[1] = [
            item(b"a", 2, mode=stat.S_IFLNK, mount=None),
            item(b"b", 3, mode=stat.S_IFIFO, size=0),
            item(b"c", 4, size=0),
            item(b"d", 5, size=limit + 1),
            item(b"e", 6, size=limit),
            item(b"f", 7, size=2),
            *(item(f"other-{n}".encode(), 10 + n, mount=MOUNT + 1, size=size) for n, size in enumerate((0, 1, limit + 1))),
        ]
        walk = self.start()
        self.assertEqual(
            [entry.reason for entry in walk.entries],
            ["link", "special", "empty", "too-large", None, None, "special", "special", "special"],
        )
        self.assertEqual(walk.bytes_to_store, limit + 2)
        skipped = [entry for entry in walk.entries if entry.reason]
        self.assertEqual(list(walk.read(skipped)), [importwalk.Result(entry, None, entry.reason) for entry in skipped])
        self.assertEqual(self.host.opened, [1])
        self.assertEqual(self.host.consumed, [])

    def test_nested_mount_unlistable_directory_and_directory_turned_link_each_give_one_row(self) -> None:
        self.host.tree[1] = [item(b"outer", 2, mode=stat.S_IFDIR)]
        self.host.tree[2] = [
            item(b"mount", 3, mode=stat.S_IFDIR, mount=MOUNT + 1),
            item(b"closed", 4, mode=stat.S_IFDIR),
            item(b"swap", 5, mode=stat.S_IFDIR),
        ]
        self.host.swaps[5] = item(b"swap", 6, mode=stat.S_IFLNK, mount=None)
        walk = self.start()
        self.assertEqual(
            [(entry.path, entry.reason) for entry in walk.entries],
            [("outer/closed", "unreadable"), ("outer/mount", "special"), ("outer/swap", "special")],
        )
        self.assertEqual(self.host.listed, [1, 2, 4])
        self.assertEqual(self.host.opened, [1, 2, 4])
        self.assertEqual(walk.bytes_to_store, 0)

    def test_a_mount_appearing_between_listing_and_directory_open_is_never_listed(self) -> None:
        directory = item(b"fixture-directory", 2, mode=stat.S_IFDIR)
        self.host.tree[1] = [directory]
        self.host.swaps[2] = replace(directory, mount_id=MOUNT + 1)
        walk = self.start()
        entry, = walk.entries
        self.assertEqual(entry.reason, "special")
        self.assertEqual(self.host.listed, [1])
        self.assertEqual(len(self.host.live), 1)

    def test_unlistable_root_refuses_without_repeating_its_name(self) -> None:
        self.host.tree.clear()
        with importwalk.walk(self.host, FOLDER, store_root=self.store) as refusal:
            assert isinstance(refusal, Problem)
            self.assertTrue(refusal.fix)
            self.assertNotIn("fixture", repr(refusal))

    def test_wide_tree_and_shared_parents_in_both_passes(self) -> None:
        for number in range(30):
            inode = 100 + number
            self.host.tree[1].append(item(str(number).encode(), inode, mode=stat.S_IFDIR))
            self.host.tree[inode] = [item(b"nested", inode + 100, mode=stat.S_IFDIR)]
            self.host.tree[inode + 100] = [item(b"b", 3), item(b"a", 4)]
        self.host.contents = {3: (b"B",), 4: (b"A",)}
        walk = self.start()
        self.assertEqual(len(self.host.live), 1)
        self.assertEqual(len(walk.entries), 60)
        for result, entry in zip(walk.read(walk.entries), walk.entries, strict=True):
            assert isinstance(result, importwalk.Result)
            self.assertEqual(result.entry, entry)
            self.assertIsNone(result.reason)
        self.assertEqual(self.host.peak, 3)
        for directory in self.host.tree.keys() - {1}:
            self.assertEqual(self.host.opened.count(directory), 2)

    def test_each_reopened_parent_must_match_and_a_changed_subtree_stays_unreadable(self) -> None:
        self.host.tree[1] = [item(b"outer", 2, mode=stat.S_IFDIR)]
        child = item(b"child", 3, mode=stat.S_IFDIR)
        self.host.tree[2] = [child]
        self.host.tree[3] = [item(b"a", 4), item(b"b", 5)]
        for changed in (replace(child, mount_id=MOUNT + 1), item(b"child", 6, mode=stat.S_IFDIR), item(b"child", 3, device=8, mode=stat.S_IFDIR)):
            with self.subTest(identity=changed), importwalk.walk(self.host, FOLDER, store_root=self.store) as walk:
                assert isinstance(walk, importwalk.Walk)
                self.host.tree[2] = [changed]
                first, second = walk.entries
                self.assertEqual(list(walk.read([first])), [importwalk.Result(first, None, "unreadable")])
                self.host.tree[2] = [child]
                self.assertEqual(list(walk.read([second])), [importwalk.Result(second, None, "unreadable")])
        self.assertEqual(self.host.consumed, [])

    def test_rejudge_the_open_file_before_any_piece(self) -> None:
        original = item(b"fixture", 2)
        self.host.tree[1] = [original]
        walk = self.start()
        entry, = walk.entries
        for replacement, reason in (
            (replace(original, mount_id=MOUNT + 1), "special"),
            (item(b"fixture", 3), "unreadable"),
            (item(b"fixture", 2, device=8), "unreadable"),
            (item(b"fixture", 2, mode=stat.S_IFIFO), "unreadable"),
            (item(b"fixture", 2, mode=stat.S_IFLNK), "unreadable"),
        ):
            self.host.tree[1] = [replacement]
            self.assertEqual(list(walk.read([entry])), [importwalk.Result(entry, None, reason)])
        self.host.tree[1] = []
        self.assertEqual(list(walk.read([entry])), [importwalk.Result(entry, None, "unreadable")])
        self.assertEqual(self.host.consumed, [])

    def test_a_short_long_or_failed_source_never_publishes_a_partial_object(self) -> None:
        self.host.tree[1] = [item(b"fixture", 2, size=3)]
        walk = self.start()
        entry, = walk.entries
        for pieces in ((b"a", b"b"), (b"abc", b"d"), (b"a", PermissionError("fixture"))):
            self.host.contents[2] = pieces
            result, = walk.read([entry])
            self.assertEqual(result, importwalk.Result(entry, None, "unreadable"))
            self.assertNotIn("fixture", repr(result))
        self.assertEqual(list((self.store / cas.STAGING_DIRECTORY).iterdir()), [])
        self.assertEqual(list(self.store.iterdir()), [self.store / cas.STAGING_DIRECTORY])

    def test_stream_returns_the_stores_document_hash_and_uses_the_named_root(self) -> None:
        data = b"fictional bytes"
        self.host.tree[1] = [item(b"fixture", 2, size=len(data))]
        self.host.contents[2] = (data[:4], data[4:])
        walk = self.start()
        entry, = walk.entries
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(list(walk.read(walk.entries)), [importwalk.Result(entry, digest, None)])
        self.assertEqual(cas.object_path(digest, self.store).read_bytes(), data)

    def test_store_refusal_keeps_its_fix_and_stops_the_walk(self) -> None:
        self.host.tree[1] = [item(b"fixture", 2), item(b"second", 3)]
        self.host.contents[2] = (b"x",)
        with (
            patch.object(self.host, "link_exclusive", side_effect=OSError(errno.ENOSPC, "fixture")),
            importwalk.walk(self.host, FOLDER, store_root=self.store) as walk,
        ):
            assert isinstance(walk, importwalk.Walk)
            result, = walk.read(walk.entries)
            assert isinstance(result, Problem)
            self.assertIn("ENOSPC", result.problem)
            self.assertTrue(result.fix)
            self.assertNotIn("fixture", repr(result))
        self.assertEqual(self.host.opened, [1, 2])
        self.assertEqual(self.host.consumed, [2])
