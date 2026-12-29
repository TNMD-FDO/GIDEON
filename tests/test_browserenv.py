"""The browser environment over local wheels, a shell ZIP and temporary trees."""

import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from gideon.host import browserenv


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BrowserEnvTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.path = self.home / "private-lock.json"
        self.dest = self.home / "private-tree"
        self.wheel = self.home / "invented.whl"
        self.browser = self.home / "shell.zip"
        self.package = self.dest / "packages/sample.py"
        self.shell = self.dest / "browsers/fake-42/bin/shell"
        with zipfile.ZipFile(self.wheel, "w") as wheel:
            wheel.writestr("sample.py", b"package")
            wheel.writestr("unused.py", b"skipped")
        with zipfile.ZipFile(self.browser, "w", zipfile.ZIP_DEFLATED) as browser:
            browser.mkdir("bin/")
            browser.writestr("bin/shell", b"browser")
        self.archives = [
            {"kind": kind, "url": f"https://example.invalid/{source.name}",
             "size": source.stat().st_size, "sha256": digest(source.read_bytes())}
            for kind, source in (("wheel", self.wheel), ("browser", self.browser))
        ]
        self.files = [
            {"archive": self.wheel.name, "path": str(self.package.relative_to(self.dest)),
             "mode": 0o644, "sha256": digest(b"package")},
            {"archive": self.browser.name, "path": str(self.shell.relative_to(self.dest)),
             "mode": 0o755, "sha256": digest(b"browser")},
        ]
        self.data: dict[str, Any] = {
            "format": 1, "python": "cp399", "playwright": "99.8.7",
            "archives": self.archives, "files": self.files,
        }
        self.lock = self.read()

    def read(self) -> browserenv.Lock:
        self.path.write_text(json.dumps(self.data))
        return browserenv.read_lock(self.path)

    def test_digest_and_fresh_directory_for_repair(self) -> None:
        expected = digest(self.path.read_bytes())
        first = self.lock.directory_name()
        self.assertRegex(first, rf"^env-{expected}-[0-9a-f]+$")
        self.assertNotEqual(first, self.lock.directory_name())
        self.path.write_bytes(self.path.read_bytes() + b"\n")
        moved = browserenv.read_lock(self.path)
        self.assertNotEqual(moved.digest, expected)
        self.assertTrue(moved.directory_name().startswith(f"env-{moved.digest}-"))

    def test_invalid_json_encoding_duplicate_keys_and_missing_lock(self) -> None:
        for raw in (b"\xff", b"{", b"[]", b'{"format":1,' + self.path.read_bytes()[1:]):
            self.path.write_bytes(raw)
            with self.assertRaises(ValueError):
                browserenv.read_lock(self.path)
        self.path.unlink()
        with self.assertRaises(OSError):
            browserenv.read_lock(self.path)

    def test_shape_and_values(self) -> None:
        cases: list[tuple[dict[str, Any], dict[str, list[Any]]]] = [
            (self.data, {
                "format": [True, 1.0, 2], "python": ["", "3.99", None],
                "playwright": [99, "", "99.8.7\n"], "archives": [[], {}, [1]],
                "files": [[], None, ["bad"]],
            }),
            (self.archives[0], {
                "kind": ["tar", []], "size": [0, -1, True, 1.5],
                "sha256": [None, "a", "z" * 64],
                "url": [1, "http://example.invalid/x", "https:///x", "https://host/",
                        "https://host/..", "https://host:bad/x", "https://host/a\nb",
                        "https://user@host/x", "https://host/a#part", "https://host/a\\b"],
            }),
            (self.files[0], {
                "archive": ["absent", []], "mode": [True, -1, 0o4755, 0o666, 0o646, "755"],
                "sha256": [False, "b" * 63, "A" * 64],
                "path": [None, "", "/x", "packages/../x", "packages//x", "packages/.",
                         "packages/x/", "packages/a\\b", "packages/x\x00", "packages/\x7f",
                         "packages/\n", "other/x", "packages/\ud800"],
            }),
            (self.files[1], {"path": ["browsers/shell", "packages/a/b"]}),
        ]
        for row, fields in cases:
            for key, values in fields.items():
                original = row.pop(key)
                with self.subTest(missing=key), self.assertRaises(ValueError):
                    self.read()
                for value in values:
                    row[key] = value
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        self.read()
                row[key] = original
            row["unexpected"] = 1
            with self.assertRaises(ValueError):
                self.read()
            del row["unexpected"]

    def test_duplicate_sources_paths_members_and_file_parents(self) -> None:
        for rows, extra in (
            (self.archives, self.archives[0]),
            (self.files, self.files[0]),
            (self.files, dict(self.files[1], path="browsers/other/bin/shell")),
            (self.files, dict(self.files[0], path="packages/sample.py/child")),
        ):
            rows.append(extra)
            with self.assertRaises(ValueError):
                self.read()
            rows.pop()

    def test_unpack_and_verify(self) -> None:
        self.assertEqual(browserenv.unpack(self.lock, self.home, self.dest), 1)
        self.assertFalse((self.dest / "packages/unused.py").exists())
        for file in self.lock.files:
            path = self.dest / file.path
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), file.mode)
            self.assertEqual(digest(path.read_bytes()), file.sha256)
        self.assertEqual(self.command(0), "files=2 checked=2 skipped=0 ok\n")

    def test_unpack_command_and_bad_arguments(self) -> None:
        command = ["unpack", str(self.path), str(self.home), str(self.dest)]
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(browserenv.main(command), 0)
            self.assertEqual(browserenv.main(command), 1)
            self.assertEqual(browserenv.main(["verify", "private"]), 1)
        self.assertEqual(output.getvalue().splitlines(), [
            "files=2 checked=2 skipped=1 ok",
            "files=2 checked=0 index=0 refused",
            "files=0 checked=0 index=0 refused",
        ])

    def test_existing_destination_is_preserved(self) -> None:
        self.dest.mkdir()
        marker = self.dest / "keep"
        marker.touch()
        with self.assertRaises(FileExistsError):
            browserenv.unpack(self.lock, self.home, self.dest)
        self.assertTrue(marker.exists())
        link = self.home / "alias"
        link.symlink_to(self.dest)
        with self.assertRaises(FileExistsError):
            browserenv.unpack(self.lock, self.home, link)
        self.assertTrue(marker.exists())

    def refused_build(self) -> None:
        with self.assertRaises((ValueError, OSError, zipfile.BadZipFile)):
            browserenv.unpack(self.read(), self.home, self.dest)
        self.assertFalse(self.dest.exists())

    def test_bad_size_hash_missing_archive_link_and_broken_zip(self) -> None:
        row = self.archives[1]
        row["size"] = self.browser.stat().st_size + 1
        self.refused_build()
        row["size"] = self.browser.stat().st_size
        row["sha256"] = digest(b"different")
        self.refused_build()
        row["sha256"] = digest(self.browser.read_bytes())
        saved = self.browser.rename(self.home / "saved")
        self.refused_build()
        self.browser.symlink_to(saved)
        self.refused_build()
        self.browser.unlink()
        self.browser.write_bytes(b"broken")
        self.refresh_browser()
        self.refused_build()

    def refresh_browser(self) -> None:
        self.archives[1].update(size=self.browser.stat().st_size,
                                sha256=digest(self.browser.read_bytes()))

    def test_wrong_file_bytes_and_missing_named_member_remove_partial_build(self) -> None:
        self.files[1]["sha256"] = digest(b"different")
        self.refused_build()
        self.files[1]["sha256"] = digest(b"browser")
        self.files[1]["path"] = "browsers/fake-42/bin/missing"
        self.refused_build()

    def test_unsafe_members_even_if_unlisted(self) -> None:
        for name in ("../escape", "/absolute", "bin/../../escape", "bin\\file", "bin/\n",
                     "bin//file", "bin/./file", "bin/shell/", "link", "link/", "fifo"):
            with self.subTest(name=name):
                with zipfile.ZipFile(self.browser, "w") as archive:
                    archive.writestr("bin/shell", b"browser")
                    info = zipfile.ZipInfo(name)
                    if name.startswith("link"):
                        info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    if name == "fifo":
                        info.external_attr = stat.S_IFIFO << 16
                    archive.writestr(info, b"target")
                self.refresh_browser()
                self.refused_build()
                self.assertFalse((self.home / "escape").exists())

    def test_named_link_and_nul_truncated_member(self) -> None:
        for name in ("bin/shell", "bin/shellX"):
            with zipfile.ZipFile(self.browser, "w") as archive:
                info = zipfile.ZipInfo(name)
                if name == "bin/shell":
                    info.external_attr = stat.S_IFLNK << 16
                archive.writestr(info, b"browser")
            if name.endswith("X"):
                raw = self.browser.read_bytes()
                self.browser.write_bytes(raw.replace(name.encode(), b"bin/shell\x00"))
            self.refresh_browser()
            self.refused_build()

    def command(self, status: int, *, root: int = os.getuid()) -> str:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = browserenv.main(["verify", str(self.path), str(self.dest)], root=root)
        self.assertEqual(result, status)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return output.getvalue()

    def refusal(self, index: int) -> None:
        self.assertRegex(self.command(1), rf"^files=2 checked=\d+ index={index} refused\n$")

    def test_missing_root_extra_entries_and_bad_lock(self) -> None:
        self.refusal(0)
        browserenv.unpack(self.lock, self.home, self.dest)
        extra = self.shell.parent / "private-extra"
        extra.touch()
        self.refusal(0)
        extra.unlink()
        extra.mkdir()
        self.refusal(0)
        extra.rmdir()
        extra.symlink_to("missing")
        self.refusal(0)
        self.path.write_text("private-malformed")
        self.assertEqual(self.command(1), "files=0 checked=0 index=0 refused\n")

    def test_first_failure_in_lock_order(self) -> None:
        browserenv.unpack(self.lock, self.home, self.dest)
        self.shell.write_bytes(b"changed")
        self.assertEqual(self.command(1), "files=2 checked=1 index=2 refused\n")
        self.package.unlink()
        self.refusal(1)

    def test_foreign_owner_in_tree_and_read_errors(self) -> None:
        browserenv.unpack(self.lock, self.home, self.dest)
        lstat = Path.lstat
        def metadata(path: Path) -> os.stat_result:
            info = lstat(path)
            if path == foreign:
                return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
            return info

        for foreign in (self.shell.parent, self.shell):
            with self.subTest(foreign=foreign), patch.object(Path, "lstat", metadata):
                self.refusal(2)
        with patch.object(Path, "open", side_effect=PermissionError("private")):
            with self.assertRaises(browserenv.Refusal) as failure:
                browserenv.verify(self.lock, self.dest, root=os.getuid())
            self.assertEqual(failure.exception.index, 1)
        with patch.object(Path, "iterdir", side_effect=PermissionError("private")):
            self.refusal(0)

    def test_permissions_and_ownership(self) -> None:
        browserenv.unpack(self.lock, self.home, self.dest)
        for path, index in ((self.dest, 0), (self.shell.parent, 2), (self.package, 1)):
            original = stat.S_IMODE(path.stat().st_mode)
            for bit in (0o020, 0o002):
                path.chmod(original | bit)
                self.refusal(index)
            path.chmod(original)
        self.shell.chmod(0o644)
        self.refusal(2)
        self.assertIn("index=0 refused", self.command(1, root=os.getuid() + 1))
        self.shell.chmod(0o755)
        for path, index in ((self.dest, 0), (self.shell.parent, 2)):
            path.chmod(0o700)
            self.refusal(index)
            path.chmod(0o755)

    def test_directories_are_reachable_under_a_private_umask(self) -> None:
        previous = os.umask(0o077)
        try:
            browserenv.unpack(self.lock, self.home, self.dest)
        finally:
            os.umask(previous)
        for directory in (self.dest, self.dest / "packages", self.dest / "browsers",
                          self.shell.parent.parent, self.shell.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755, directory)
        self.assertEqual(self.command(0), "files=2 checked=2 skipped=0 ok\n")

    def test_links_at_each_depth_and_special_files(self) -> None:
        browserenv.unpack(self.lock, self.home, self.dest)
        alias = self.home / "hardlink"
        alias.hardlink_to(self.shell)
        self.refusal(2)
        alias.unlink()
        for path, index in ((self.dest, 0), (self.package.parent, 1), (self.shell, 2)):
            saved = path.rename(self.home / "saved")
            path.symlink_to(saved)
            self.refusal(index)
            path.unlink()
            saved.rename(path)
        self.shell.unlink()
        os.mkfifo(self.shell)
        self.refusal(2)
        self.shell.unlink()
        self.shell.mkdir()
        self.refusal(2)
        self.package.parent.rename(self.home / "other")
        self.package.parent.touch()
        self.refusal(1)
