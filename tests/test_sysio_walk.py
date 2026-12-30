"""Descriptor-relative listings and reads over a temporary Linux tree."""

import os
import resource
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gideon.host import sysio
from gideon.host.sysio import RealHost, WalkDirectory, WalkEntry, WalkHost


class PinnedWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.host: WalkHost = RealHost()
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = home / "fictional-folder"
        self.folder.mkdir()
        self.root = self.host.open_directory(self.folder)
        self.addCleanup(self.host.close_directory, self.root)

    def read_tree(self, directory: WalkDirectory, entries: list[WalkEntry]) -> dict[bytes, bytes]:
        """A caller that lists and consumes only matching opens on the root mount."""

        files = {}
        for entry in entries:
            if entry.mount_id != self.root.mount_id:
                continue
            if stat.S_ISDIR(entry.stat.st_mode):
                child = self.host.open_directory_at(directory, entry.name)
                try:
                    if child.mount_id == self.root.mount_id and os.path.samestat(entry.stat, child.stat):
                        for name, data in self.read_tree(child, self.host.list_directory(child)).items():
                            files[entry.name + b"/" + name] = data
                finally:
                    self.host.close_directory(child)
            elif stat.S_ISREG(entry.stat.st_mode):
                with self.host.open_file_at(directory, entry.name, 3) as opened:
                    if opened.mount_id == self.root.mount_id and os.path.samestat(entry.stat, opened.stat):
                        files[entry.name] = b"".join(opened.pieces)
        return files

    def test_untouched_tree_reads_whole_including_names_outside_utf8(self) -> None:
        expected = {b"fixture": b"abcdefg", b"nested/\xff": b"second file", b"empty": b""}
        for name, data in expected.items():
            path = self.folder / os.fsdecode(name)
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        link = self.folder / "fixture-link"
        link.symlink_to(self.folder / "fixture")
        entries = self.host.list_directory(self.root)
        self.assertTrue(os.path.samestat(self.root.stat, self.folder.stat()))
        self.assertIn(f"mnt_id:\t{self.root.mount_id}", Path(f"/proc/self/fdinfo/{self.root.descriptor}").read_text().splitlines())
        for entry in entries:
            self.assertNotIn("fixture", repr(entry))
            self.assertTrue(os.path.samestat(entry.stat, (self.folder / os.fsdecode(entry.name)).lstat()))
            self.assertEqual(entry.mount_id, None if stat.S_ISLNK(entry.stat.st_mode) else self.root.mount_id)
        self.assertEqual(self.read_tree(self.root, entries), expected)

    def test_renaming_the_open_root_keeps_the_listing_and_reads_on_the_original_tree(self) -> None:
        child = self.folder / "fixture-child"
        child.mkdir()
        (child / "fixture-file").write_bytes(b"original")
        self.folder.rename(self.folder.parent / "moved")
        child.mkdir(parents=True)
        (child / "fixture-file").write_bytes(b"decoy")
        self.assertEqual(
            self.read_tree(self.root, self.host.list_directory(self.root)),
            {b"fixture-child/fixture-file": b"original"},
        )

    def test_swapped_links_are_refused_without_the_name_or_a_read(self) -> None:
        outside = self.folder.parent / "fixture-outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"outside")
        directory = self.folder / "fixture-child"
        directory.mkdir()
        file = self.folder / "fixture-file"
        file.touch()
        entries = self.host.list_directory(self.root)
        directory.rmdir()
        directory.symlink_to(outside)
        file.unlink()
        file.symlink_to(outside / "file")
        with patch.object(os, "read", wraps=os.read) as read:
            for entry in entries:
                with self.subTest(kind=entry.stat.st_mode), self.assertRaises(OSError) as caught:
                    self.read_tree(self.root, [entry])
                self.assertNotIn("fixture", str(caught.exception))
                self.assertNotIn("fixture", repr(caught.exception))
                self.assertIsNone(caught.exception.filename)
            read.assert_not_called()
        with self.assertRaises(OSError) as refused:
            self.host.open_directory(directory / "child")
        self.assertNotIn("fixture", repr(refused.exception))

    def test_replacement_inode_is_visible_before_the_first_piece(self) -> None:
        file = self.folder / "fixture-file"
        file.write_bytes(b"first")
        entries = self.host.list_directory(self.root)
        replacement = self.folder / "replacement"
        replacement.write_bytes(b"other")
        replacement.replace(file)
        with patch.object(os, "read", wraps=os.read) as read:
            self.assertEqual(self.read_tree(self.root, entries), {})
            read.assert_not_called()

    def test_a_file_turned_pipe_or_removed_since_the_listing_is_never_opened_for_reading(self) -> None:
        file = self.folder / "fixture-file"
        file.write_bytes(b"first")
        gone = self.folder / "fixture-gone"
        gone.write_bytes(b"second")
        names = os.listdir(self.folder)
        gone.unlink()
        with patch.object(os, "listdir", return_value=names):
            entries = self.host.list_directory(self.root)
        self.assertEqual([entry.name for entry in entries], [b"fixture-file"])
        file.unlink()
        os.mkfifo(file)
        with patch.object(os, "read", wraps=os.read) as read, self.host.open_file_at(self.root, b"fixture-file", 3) as opened:
            self.assertTrue(stat.S_ISFIFO(opened.stat.st_mode))
            self.assertEqual(b"".join(opened.pieces), b"")
            read.assert_not_called()

    def test_a_stop_ends_a_listing_before_its_next_entry(self) -> None:
        for index in range(5):
            (self.folder / f"fixture-{index}").write_bytes(b"x")
        answers = iter((False, False, True))
        entries = self.host.list_directory(self.root, stopped=lambda: next(answers))
        self.assertEqual(len(entries), 2)
        self.assertEqual(len(self.host.list_directory(self.root)), 5)

    def test_other_mount_on_the_same_device_at_listing_or_open(self) -> None:
        child = self.folder / "fixture-directory"
        child.mkdir()
        (child / "inside").write_bytes(b"inside")
        (self.folder / "fixture-file").write_bytes(b"outside")
        entries = self.host.list_directory(self.root)
        self.assertEqual(len(entries), 2)
        other_mount = self.root.mount_id + 1
        with (
            patch.object(sysio, "_mount_id", return_value=other_mount),
            patch.object(os, "read", wraps=os.read) as read,
            patch.object(os, "listdir", wraps=os.listdir) as listing,
        ):
            changed = self.host.list_directory(self.root)
            self.assertEqual([entry.mount_id for entry in changed], [other_mount, other_mount])
            for snapshot in (entries, changed):
                self.assertEqual(self.read_tree(self.root, snapshot), {})
            listing.assert_called_once_with(self.root.descriptor)
            read.assert_not_called()

    def test_wide_tree_under_a_lowered_descriptor_limit(self) -> None:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        limit = max(map(int, os.listdir("/proc/self/fd"))) + 12
        expected = {}
        for number in range(limit + 1):
            child = self.folder / str(number)
            child.mkdir()
            data = f"fixture {number}".encode()
            (child / "file").write_bytes(data)
            expected[os.fsencode(child.name) + b"/file"] = data
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
            self.assertEqual(self.read_tree(self.root, self.host.list_directory(self.root)), expected)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_mount_errors_and_early_exit_release_every_descriptor(self) -> None:
        (self.folder / "fixture").write_bytes(b"some contents")
        before = set(os.listdir("/proc/self/fd"))
        with patch.object(sysio, "_mount_id", side_effect=OSError):
            with self.assertRaises(OSError):
                self.host.open_directory(self.folder)
            with self.assertRaises(OSError):
                self.host.list_directory(self.root)
            with self.assertRaises(OSError), self.host.open_file_at(self.root, b"fixture", 2):
                self.fail("mount check failed")
        with self.assertRaises(InterruptedError), self.host.open_file_at(self.root, b"fixture", 2) as opened:
            self.assertEqual(next(opened.pieces), b"so")
            raise InterruptedError
        self.assertEqual(list(opened.pieces), [])
        self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_relative_opens_require_one_component(self) -> None:
        for name in (b"../fixture", b"/fixture", b"fixture/file", b"..", b".", b"fixture\0"):
            with self.assertRaises(ValueError) as caught:
                self.host.open_directory_at(self.root, name)
            self.assertNotIn("fixture", repr(caught.exception))
            with self.assertRaises(ValueError), self.host.open_file_at(self.root, name, 1):
                self.fail("invalid entry name")
