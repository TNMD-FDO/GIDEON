"""Protected-copy readings through the SSH seam and the target's shell."""

import ast
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from test_backup_push import NOW, PROTECTED_PATH, SITE_PATH, FakeHost, host

from gideon.host import backupset, protectedcopy, site, sshtarget

COPY = "fictitious copy ' #"
NEWEST = backupset.nightly_label(NOW - timedelta(hours=24))
OLDEST = backupset.nightly_label(NOW - timedelta(days=5))


def listing(copy: str = COPY, *, marker: bool = True, label: str = NEWEST) -> str:
    """One fictitious copy holding a complete nightly snapshot."""

    return f"copy\t{copy}\t{int(marker)}\nsnapshot\t{copy}\t{label}\t1\n"


def scripts(fake: FakeHost) -> list[str]:
    """Decode the remote shell words recorded by the fake SSH host."""

    return [shlex.split(argv[-1])[2] for argv, _, _ in fake.calls]


class RemoteScripts(unittest.TestCase):
    """The words sent over SSH are safe for arbitrary target path components."""

    def test_remote_words_quote_paths_and_name_only_probe_and_marker(self) -> None:
        fake = host(protected_path=PROTECTED_PATH)
        config = site.load_site(SITE_PATH, host=fake).config
        assert config is not None
        copy_path = f"{PROTECTED_PATH}/{COPY}"
        live = "/fictitious live ' #"
        marker = protectedcopy._marker_script(live)
        reading = protectedcopy._listing_script(PROTECTED_PATH)
        attempts = protectedcopy._attempts_script(copy_path, has_marker=True)
        for script in (marker, reading, attempts):
            with self.subTest(script=script.splitlines()[0]):
                argv = sshtarget.ssh_argv(config, sshtarget.remote_script(script))
                self.assertEqual(shlex.split(argv[-1]), ["sh", "-c", script])
        self.assertEqual(shlex.split(marker.splitlines()[0]), [
            f"marker={live}/{protectedcopy.MARKER_NAME}",
        ])
        self.assertEqual(shlex.split(reading.splitlines()[0])[:2], ["cd", PROTECTED_PATH])
        self.assertIn(backupset.PUSH_RECORD_NAME, reading)
        self.assertEqual(shlex.split(attempts.splitlines()[0]), [f"copy={copy_path}"])
        self.assertEqual(shlex.split(attempts.splitlines()[1]), [
            f"marker={copy_path}/{protectedcopy.MARKER_NAME}",
        ])
        probe, = shlex.split(attempts.splitlines()[2])
        self.assertEqual(Path(probe.removeprefix("probe=")).parent, Path(copy_path))
        self.assertIn("set -C", marker)
        self.assertIn("set -C", attempts)
        self.assertIn('rm "$probe"', attempts)
        self.assertIn('rm "$marker"', attempts)

    def _shell(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10)

    def test_marker_and_listing_over_quoted_directories_refuse_control_names(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fictitious ' target #"
            path.mkdir()
            copy = path / COPY
            copy.mkdir()
            for _ in range(2):
                result = self._shell(protectedcopy._marker_script(str(copy)))
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((copy / protectedcopy.MARKER_NAME).read_bytes(), b"")
            complete = copy / NEWEST
            complete.mkdir()
            (complete / backupset.PUSH_RECORD_NAME).write_text("fictitious")
            (copy / OLDEST).mkdir()
            for name in (f"{OLDEST}{backupset.PARTIAL_SUFFIX}", f"{OLDEST}{backupset.REMOVING_SUFFIX}", "#snapshot"):
                directory = copy / name
                directory.mkdir()
                (directory / backupset.PUSH_RECORD_NAME).write_text("fictitious")
            result = self._shell(protectedcopy._listing_script(str(path)))
            self.assertEqual(result.returncode, 0, result.stderr)
            parsed, = protectedcopy._parse_listing(result.stdout)
            self.assertEqual((parsed.name, parsed.has_marker, parsed.labels), (COPY, True, [NEWEST]))
            for name in ("copy\tbad", "copy\nbad"):
                with self.subTest(name=name):
                    invalid = path / name
                    invalid.mkdir()
                    try:
                        result = self._shell(protectedcopy._listing_script(str(path)))
                        self.assertNotEqual(result.returncode, 0)
                    finally:
                        invalid.rmdir()

    def test_writable_copy_loses_only_its_marker(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            copy = Path(root) / COPY
            copy.mkdir()
            (copy / protectedcopy.MARKER_NAME).touch()
            snapshot = copy / NEWEST
            snapshot.mkdir()
            record = snapshot / backupset.PUSH_RECORD_NAME
            record.write_text("fictitious backup record")
            before = record.stat()
            result = self._shell(protectedcopy._attempts_script(str(copy), has_marker=True))
            after = record.stat()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(protectedcopy._parse_attempts(result.stdout, True), ("succeeded", "succeeded"))
            self.assertEqual(list(copy.iterdir()), [snapshot])
            self.assertEqual(list(snapshot.iterdir()), [record])
            self.assertEqual(
                (after.st_ino, after.st_mode, after.st_mtime_ns),
                (before.st_ino, before.st_mode, before.st_mtime_ns),
            )
            self.assertEqual(record.read_text(), "fictitious backup record")

    @unittest.skipIf(os.geteuid() == 0, "root can write through chmod-only protection")
    def test_readonly_copy_refuses_both_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            copy = Path(root) / COPY
            copy.mkdir()
            marker = copy / protectedcopy.MARKER_NAME
            marker.touch()
            copy.chmod(0o500)
            try:
                result = self._shell(protectedcopy._attempts_script(str(copy), has_marker=True))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(protectedcopy._parse_attempts(result.stdout, True), ("refused", "refused"))
                self.assertEqual(list(copy.iterdir()), [marker])
            finally:
                copy.chmod(0o700)


    def _shell_with_rm(self, copy: Path, bin_dir: Path, message: str) -> subprocess.CompletedProcess[str]:
        """Run the attempts with an ``rm`` that fails with *message* on the marker."""

        fake_rm = bin_dir / "rm"
        fake_rm.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(message)} >&2\nexit 1\n")
        fake_rm.chmod(0o755)
        script = protectedcopy._attempts_script(str(copy), has_marker=True)
        return subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, timeout=10,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
        )

    @unittest.skipIf(os.geteuid() == 0, "root can write through chmod-only protection")
    def test_only_a_permission_or_read_only_error_is_a_refusal(self) -> None:
        for message, expected in (
            ("rm: cannot remove 'x': Read-only file system", "refused"),
            ("rm: cannot remove 'x': Input/output error", "unknown"),
            ("rm: cannot remove 'Permission denied': Input/output error", "unknown"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as root:
                copy = Path(root) / COPY
                copy.mkdir()
                bin_dir = Path(root) / "bin"
                bin_dir.mkdir()
                (copy / protectedcopy.MARKER_NAME).touch()
                copy.chmod(0o500)
                try:
                    result = self._shell_with_rm(copy, bin_dir, message)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        protectedcopy._parse_attempts(result.stdout, True), ("refused", expected),
                    )
                finally:
                    copy.chmod(0o700)


class Listing(unittest.TestCase):
    def test_order_flags_and_only_complete_nightly_labels(self) -> None:
        text = listing(marker=False) + "".join(
            f"snapshot\t{COPY}\t{name}\t{flag}\n"
            for name, flag in (
                (OLDEST, 0), (OLDEST + backupset.PARTIAL_SUFFIX, 1),
                (OLDEST + backupset.REMOVING_SUFFIX, 1), ("pre-fictitious", 1), ("#snapshot", 1),
            )
        ) + listing("second", label=OLDEST)
        first, second = protectedcopy._parse_listing(text)
        self.assertEqual((first.name, first.has_marker, first.labels), (COPY, False, [NEWEST]))
        self.assertEqual((second.name, second.has_marker, second.labels), ("second", True, [OLDEST]))
        self.assertEqual(protectedcopy._parse_listing(""), ())

    def test_malformed_rows_refuse_by_number_without_echoing_names(self) -> None:
        for bad in (
            "copy\tbad\tname\t1\n", "copy\tbad\nname\t1\n",
            "copy\tbad\t2\n", "copy\t\t1\n", "copy\t../other\t1\n",
            f"snapshot\tmissing\t{NEWEST}\t1\n",
            f"snapshot\t{COPY}\tbad\tname\t1\n",
            f"snapshot\t{COPY}\tbad\nname\t1\n",
            f"copy\t{COPY}\t0\n",
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, r"listing line 3 is malformed"):
                protectedcopy._parse_listing(listing() + bad)


class SnapshotReading(unittest.TestCase):
    def _read(
        self, text: str, *, code: int = 0, path: str | None = PROTECTED_PATH,
    ) -> tuple[protectedcopy.ProtectedSnapshot, site.SiteConfig]:
        fake = host(protected_path=path, protected_replies={"listing": (code, text)})
        config = site.load_site(SITE_PATH, host=fake).config
        assert config is not None
        snapshot = protectedcopy.read_protected_snapshot(fake, config, now=NOW)
        self.assertEqual(scripts(fake), [] if path is None else [protectedcopy._listing_script(path)])
        for value in (COPY, PROTECTED_PATH, config.backup.target.host):
            self.assertNotIn(value, repr(snapshot))
        return snapshot, config

    def test_unset_runs_nothing_and_shares_the_push_sentence(self) -> None:
        snapshot, _ = self._read("", path=None)
        self.assertEqual(snapshot, protectedcopy.ProtectedSnapshot("unset"))
        verdict = protectedcopy.ProtectedVerdict("unset", marker_written=True)
        self.assertEqual(protectedcopy.protected_unset_sentence(), verdict.describe())

    def test_failed_or_malformed_listing_is_unreadable(self) -> None:
        for text, code in ((listing(), 1), ("malformed listing\n", 0)):
            with self.subTest(code=code):
                snapshot, _ = self._read(text, code=code)
                self.assertEqual(snapshot, protectedcopy.ProtectedSnapshot("unreadable"))

    def test_no_complete_snapshot_keeps_the_copy_count(self) -> None:
        for text, count in (("", 0), (f"copy\t{COPY}\t1\nsnapshot\t{COPY}\t{NEWEST}\t0\n", 1)):
            with self.subTest(count=count):
                snapshot, _ = self._read(text)
                self.assertEqual(snapshot, protectedcopy.ProtectedSnapshot("no-copy", count))

    def test_first_holder_by_name_regardless_of_marker_or_listing_order(self) -> None:
        first = listing(marker=False)
        second = listing("second")
        for holders in (first + second, second + first):
            with self.subTest(holders=holders):
                snapshot, config = self._read(listing("earlier", label=OLDEST) + holders)
                self.assertEqual(snapshot, protectedcopy.ProtectedSnapshot("found", 3, NEWEST, 24, COPY))
                target = config.backup.target
                self.assertEqual(
                    protectedcopy.protected_fetch_source(config, snapshot),
                    f"{target.user}@{target.host}:{PROTECTED_PATH}/{COPY}/{NEWEST}/",
                )

    def test_stale_only_past_the_bound(self) -> None:
        bound = protectedcopy.PROTECTED_MAX_AGE_HOURS
        for age, state in ((bound, "found"), (bound + 1, "stale")):
            with self.subTest(age=age):
                label = backupset.nightly_label(NOW - timedelta(hours=age))
                snapshot, _ = self._read(listing(label=label))
                self.assertEqual(snapshot.state, state)
                self.assertEqual(snapshot.newest_label, label)
                self.assertEqual(snapshot.newest_age_hours, age)
                self.assertEqual(snapshot.copy_name, COPY)


class Reading(unittest.TestCase):
    def _read(
        self,
        *,
        text: str = listing(),
        attempts: tuple[int, str] = (0, "refused\trefused\n"),
        marker: int = 0,
        path: str | None = PROTECTED_PATH,
        listing_exit: int = 0,
    ) -> tuple[protectedcopy.ProtectedVerdict, FakeHost, site.SiteConfig]:
        fake = host(protected_path=path, protected_replies={
            "marker": (marker, ""), "listing": (listing_exit, text), "attempts": attempts,
        })
        config = site.load_site(SITE_PATH, host=fake).config
        assert config is not None
        verdict = protectedcopy.read_protected_copy(fake, config, now=NOW)
        return verdict, fake, config

    def test_ok_prefers_marker_holding_copy_and_records_both_ages(self) -> None:
        text = listing("without-marker", marker=False) + listing("older", label=OLDEST) + listing()
        verdict, fake, config = self._read(text=text)
        self.assertEqual(verdict.state, "ok")
        self.assertEqual(verdict.audit_detail(), {
            "state": "ok", "marker_written": True, "copies": 3,
            "newest_label": NEWEST, "newest_age_hours": 24.0,
            "oldest_label": OLDEST, "oldest_age_days": 5.0,
            "create": "refused", "remove": "refused",
        })
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(
            [timeout for _, _, timeout in fake.calls], [protectedcopy.REMOTE_TIMEOUT_SECONDS] * 3,
        )
        self.assertEqual(shlex.split(scripts(fake)[2].splitlines()[0]), [f"copy={PROTECTED_PATH}/{COPY}"])
        for rendered in (repr(verdict), verdict.describe(), repr(verdict.audit_detail())):
            for value in (COPY, PROTECTED_PATH, config.backup.target.path, config.backup.target.host):
                self.assertNotIn(value, rendered)
        self.assertNotIn(COPY, repr(protectedcopy._parse_listing(listing())))

    def test_stale_only_past_the_bound_and_preflight_description_ignores_age(self) -> None:
        bound = protectedcopy.PROTECTED_MAX_AGE_HOURS
        for age, expected in ((bound, "ok"), (bound + 1, "stale")):
            with self.subTest(age=age):
                label = backupset.nightly_label(NOW - timedelta(hours=age))
                verdict, _, _ = self._read(text=listing(label=label))
                self.assertEqual(verdict.state, expected)
                self.assertEqual(verdict.newest_age_hours, age)
                self.assertIn("refused both attempts", verdict.describe(judge_age=False))

    def test_no_marker_in_any_copy_holding_the_newest_label_is_unverified(self) -> None:
        verdict, fake, _ = self._read(
            text=listing("older", label=OLDEST) + listing(marker=False),
            attempts=(0, "refused\tnot-attempted\n"),
        )
        self.assertEqual(verdict.state, "unverified")
        self.assertIn("has_marker=0", scripts(fake)[2])
        self.assertEqual(shlex.split(scripts(fake)[2].splitlines()[0]), [f"copy={PROTECTED_PATH}/{COPY}"])
        unconfirmed, _, _ = self._read(text=listing(marker=False))
        self.assertEqual(unconfirmed.state, "unreadable")

    def test_disappeared_copy_or_unconfirmed_attempt_is_unreadable(self) -> None:
        for attempts in ((1, ""), (0, "refused\tunknown\n"), (0, "refused\tnonsense\n"),
                         (0, "unknown\trefused\n"), (0, "refused\tnot-attempted\n")):
            with self.subTest(attempts=attempts):
                verdict, fake, _ = self._read(attempts=attempts)
                self.assertEqual(verdict.state, "unreadable")
                self.assertEqual(len(fake.calls), 3)

    def test_successful_attempt_makes_copy_writable(self) -> None:
        for attempts in ("succeeded\tsucceeded\n", "succeeded\trefused\n",
                         "refused\tsucceeded\n", "succeeded\tnot-attempted\n"):
            with self.subTest(attempts=attempts):
                verdict, _, _ = self._read(attempts=(0, attempts))
                self.assertEqual(verdict.state, "writable")

    def test_unset_still_writes_marker_and_failed_marker_does_not_block_listing(self) -> None:
        for code in (0, 1):
            with self.subTest(code=code):
                verdict, fake, config = self._read(path=None, marker=code)
                self.assertEqual(verdict.state, "unset")
                self.assertEqual(verdict.marker_written, code == 0)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(scripts(fake), [protectedcopy._marker_script(config.backup.target.path)])
        verdict, fake, _ = self._read(marker=1)
        self.assertEqual(verdict.state, "ok")
        self.assertFalse(verdict.marker_written)
        self.assertEqual(len(fake.calls), 3)

    def test_empty_or_incomplete_copies_have_no_snapshot_to_probe(self) -> None:
        for text, count in (("", 0), (f"copy\t{COPY}\t1\nsnapshot\t{COPY}\t{NEWEST}\t0\n", 1)):
            with self.subTest(count=count):
                verdict, fake, _ = self._read(text=text)
                self.assertEqual((verdict.state, verdict.copies), ("no-copy", count))
                self.assertIsNone(verdict.newest_label)
                self.assertEqual(len(fake.calls), 2)

    def test_failed_or_malformed_listing_is_unreadable(self) -> None:
        for text, code in (("", 1), ("malformed listing\n", 0)):
            with self.subTest(code=code):
                verdict, fake, _ = self._read(text=text, listing_exit=code)
                self.assertEqual(verdict.state, "unreadable")
                self.assertEqual(len(fake.calls), 2)


class Imports(unittest.TestCase):
    def test_imports_are_stdlib_or_host_modules(self) -> None:
        assert protectedcopy.__file__ is not None
        tree = ast.parse(Path(protectedcopy.__file__).read_text())
        for node in ast.walk(tree):
            names = (
                [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            for name in names:
                self.assertTrue(
                    name.split(".")[0] in sys.stdlib_module_names
                    or name == "gideon.host" or name.startswith("gideon.host."), name,
                )
