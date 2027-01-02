"""The kept home's checks and lifetime over session-owned temporary directories."""

from __future__ import annotations

import fcntl
import os
import shutil
import stat
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_evaluation_set import _case
from test_turns_door import FakeHost

from gideon.evaluation import evalset, kepthome
from gideon.host import backupset, report, siblingtree

RUN = "aaaaaaaa-0000-bbbb-1111-cccccccccccc"
DIGEST = "ab" * 32


class KeptHome(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = kepthome.Home(self.root / "state" / "kept", os.getuid(), os.getgid())
        self.checkout = self.root / "checkout"
        self.host = FakeHost()
        run = self.home.run(RUN)
        assert isinstance(run, kepthome.Run)
        self.run_paths = run
        grading = self.home.grading(DIGEST)
        assert isinstance(grading, kepthome.Grading)
        self.grading = grading

    def make_run(self) -> None:
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsNone(self.run_paths.create())

    def packet(self, digest: str) -> Path:
        directory = self.run_paths.packets / digest
        self.run_paths.packets.mkdir(mode=0o700, exist_ok=True)
        directory.mkdir(mode=0o700)
        (directory / kepthome.PAGE).write_text("fictitious page")
        (directory / kepthome.MANIFEST).write_text("{}")
        return directory

    def test_home_location_and_levels(self) -> None:
        self.assertEqual(kepthome.HOME.parent, siblingtree.STATE_HOME)
        self.assertEqual(kepthome.HOME.name, "kept")
        self.assertFalse(backupset.under_excluded_root(kepthome.HOME, Path.cwd()))
        self.make_run()
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsInstance(self.run_paths.create(), report.Problem)
        run = self.run_paths
        self.assertEqual(run.directory, self.home.path / RUN)
        self.assertEqual(run.answers, run.directory / "answers.jsonl")
        self.assertEqual(run.set_copy, run.directory / "set")
        self.assertEqual(run.packets, run.directory / "packets")
        self.assertEqual((kepthome.PAGE, kepthome.MANIFEST), ("packet.html", "manifest.json"))
        for path, mode in ((self.home.path.parent, 0o755), (self.home.path, 0o700), (run.directory, 0o700)):
            info = path.lstat()
            self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)), (os.getuid(), os.getgid(), mode))

    def test_exclusions_before_creation(self) -> None:
        self.assertIsInstance(self.home.prepare(self.host, self.root), report.Problem)
        self.host.files[str(self.root / ".git")] = "fictitious checkout marker"
        self.assertIsInstance(self.home.prepare(self.host, self.checkout), report.Problem)
        self.assertFalse(self.home.path.parent.exists())

    def test_names_are_whole_and_refusals_do_not_echo(self) -> None:
        for word, lookup, level in (
            (RUN, self.home.run, "run id"), (DIGEST, self.home.find_packet, "packet digest"),
            (DIGEST, self.home.grading, "grading"), ("core", self.home.grading, "grading"),
        ):
            for bad in (word.upper(), word[:-1], word + "\n", "../" + word, word + "/x", "z" + word[1:]):
                with self.subTest(bad=bad):
                    found = lookup(bad)
                    assert isinstance(found, report.Problem)
                    self.assertIn(level, found.problem)
                    self.assertNotIn(bad, repr(found))

    def test_grading_paths_and_modes(self) -> None:
        grading = self.grading
        self.assertIsNone(self.home.gradings())
        self.assertIsInstance(grading.create(), report.Problem)
        self.assertFalse(self.home.path.exists())
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsNone(grading.create())
        self.assertIsNone(grading.create())
        reserved = self.home.path / "gradings"
        core = self.home.grading("core")
        assert isinstance(core, kepthome.Grading)
        self.assertEqual(core.directory, reserved / "core")
        self.assertEqual(grading.directory, reserved / DIGEST)
        self.assertEqual(grading.holes, grading.directory / "holes.jsonl")
        self.assertEqual(grading.final, grading.directory / "final")
        for path in (reserved, grading.directory):
            info = path.lstat()
            self.assertEqual((info.st_uid, info.st_gid), (self.home.uid, self.home.gid))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        grading.holes.touch()
        grading.final.mkdir(mode=0o700)
        attempts = [grading.directory / f"attempt-{number}" for number in (2, 10)]
        for path in reversed(attempts):
            path.mkdir(mode=0o700)
        self.assertEqual(grading.attempts(), attempts)
        attempts[0].chmod(0o750)
        self.assertIsInstance(grading.attempts(), report.Problem)

    def test_grading_removal_never_follows_links(self) -> None:
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        grading = self.grading
        self.assertIsNone(grading.create())
        outside = self.root / "invented"
        outside.mkdir(mode=0o700)
        sentinel = outside / "private"
        sentinel.write_bytes(b"invented private data")
        grading.directory.rmdir()
        grading.directory.symlink_to(outside)
        self.assertIsInstance(grading.remove(), report.Problem)
        self.assertTrue(grading.directory.is_symlink())
        grading.directory.unlink()
        self.assertIsNone(grading.create())
        grading.final.mkdir(mode=0o700)
        (grading.final / "nested").symlink_to(outside)
        grading.holes.symlink_to(sentinel)
        with grading.lock() as lock:
            self.assertEqual(lock, kepthome.Lock.TAKEN)
            self.assertIsNone(grading.remove())
        self.assertFalse(grading.directory.exists())
        self.assertEqual(sentinel.read_bytes(), b"invented private data")

    def test_a_removal_another_sweep_finished_first_still_succeeds(self) -> None:
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsNone(self.grading.create())
        (self.grading.directory / "journal.jsonl").write_text("x")
        rmtree = shutil.rmtree

        def swept_first(path: Path, **kwargs: Any) -> None:
            rmtree(path)
            rmtree(path, **kwargs)

        with patch.object(shutil, "rmtree", side_effect=swept_first):
            self.assertIsNone(self.grading.remove())
        self.assertEqual(list((self.home.path / "gradings").iterdir()), [])
        self.assertIs(self.grading.finish_removal(), False)

    def test_grading_lock(self) -> None:
        grading = self.grading
        with grading.lock() as absent:
            self.assertEqual(absent, kepthome.Lock.GONE)
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsNone(grading.create())
        with grading.lock() as first:
            self.assertEqual(first, kepthome.Lock.TAKEN)
            with grading.lock() as second:
                self.assertEqual(second, kepthome.Lock.HELD)
        with grading.lock() as released:
            self.assertEqual(released, kepthome.Lock.TAKEN)

    def test_checks_at_every_level(self) -> None:
        self.make_run()
        run = self.run_paths
        packet = self.packet(DIGEST)
        self.assertIsNone(self.grading.create())
        version = run.set_copy / "eval-v99"
        run.set_copy.mkdir(mode=0o700)
        version.mkdir(mode=0o700)
        for path, level in (
            (self.home.path.parent, "state home"), (self.home.path, "kept home"),
            (self.grading.directory.parent, "gradings"), (self.grading.directory, "grading"),
            (run.directory, "run"), (run.set_copy, "set"), (version, "versioned set"),
            (run.packets, "packets"), (packet, "packet"),
        ):
            with self.subTest(level=level):
                check: Callable[[], object]
                if level in ("gradings", "grading"):
                    check = self.grading.create
                elif path in (version, run.set_copy):
                    check = run.set_root
                else:
                    check = run.packet_directories
                mode = stat.S_IMODE(path.lstat().st_mode)
                for flag in (0o040, 0o004, stat.S_ISGID):
                    path.chmod(mode ^ flag)
                    problem = check()
                    assert isinstance(problem, report.Problem)
                    self.assertIn(level, problem.fix)
                    path.chmod(mode)
                moved = path.with_name("moved")
                path.rename(moved)
                path.symlink_to(moved)
                self.assertIsInstance(check(), report.Problem)
                path.unlink()
                path.touch(mode=mode)
                self.assertIsInstance(check(), report.Problem)
                path.unlink()
                moved.rename(path)
                info = path.lstat()
                for index in (stat.ST_UID, stat.ST_GID):
                    values = list(info)
                    values[index] += 1
                    readings = {path: os.stat_result(values)}
                    with patch.object(Path, "lstat", autospec=True,
                                      side_effect=lambda p, table=readings: table.get(p, os.lstat(p))):
                        self.assertIsInstance(check(), report.Problem)

    def test_wrong_account_and_existing_home_are_refused(self) -> None:
        self.make_run()
        for uid, gid in ((os.getuid() + 1, os.getgid()), (os.getuid(), os.getgid() + 1)):
            self.assertIsInstance(kepthome.Home(self.home.path, uid, gid).check(), report.Problem)
        self.home.path.chmod(0o750)
        self.assertIsInstance(self.home.prepare(self.host, self.checkout), report.Problem)
        self.assertEqual(stat.S_IMODE(self.home.path.stat().st_mode), 0o750)

    def test_copy_loads_with_same_digest_and_private_modes(self) -> None:
        self.make_run()
        source = self.root / "eval-v777"
        (source / "build-gates").mkdir(parents=True)
        (source / "build-gates" / "cases.jsonl").write_text(_case("extraction-001") + "\n")
        (source / "extra").write_bytes(b"\x00invented")
        loaded = evalset.load_set(source).loaded
        assert loaded is not None
        self.assertEqual(self.run_paths.copy_set(source), loaded.digest)
        copy = self.run_paths.set_copy / source.name
        self.assertEqual(self.run_paths.set_root(), copy)
        for path in (self.run_paths.set_copy, copy, *copy.rglob("*")):
            info = path.lstat()
            self.assertEqual((info.st_uid, info.st_gid), (os.getuid(), os.getgid()))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700 if path.is_dir() else 0o600)
            if path.is_file():
                self.assertEqual(path.read_bytes(), (source / path.relative_to(copy)).read_bytes())

    def test_version_and_cardinality(self) -> None:
        self.make_run()
        run = self.run_paths
        self.assertIsInstance(run.copy_set(self.root / "eval-v9.bak"), report.Problem)
        self.assertFalse(run.set_copy.exists())
        run.set_copy.mkdir(mode=0o700)
        self.assertIsInstance(run.set_root(), report.Problem)
        bad = run.set_copy / "other"
        bad.mkdir(mode=0o700)
        self.assertIsInstance(run.set_root(), report.Problem)
        bad.rename(run.set_copy / "eval-v7")
        (run.set_copy / "eval-v8").mkdir(mode=0o700)
        self.assertIsInstance(run.set_root(), report.Problem)

    def test_links_and_special_files_counted_without_opening(self) -> None:
        self.make_run()
        source = self.root / "eval-v55"
        source.mkdir()
        (source / "secret").symlink_to(self.root)
        (source / "file").symlink_to(Path(__file__))
        os.mkfifo(source / "pipe")
        link = self.root / "eval-v2"
        link.symlink_to(source)
        self.assertIsInstance(self.run_paths.copy_set(link), report.Problem)
        problem = self.run_paths.copy_set(source)
        assert isinstance(problem, report.Problem)
        self.assertIn("3", problem.problem)
        self.assertNotIn("secret", repr(problem))
        self.assertEqual(list((self.run_paths.set_copy / source.name).iterdir()), [])

    def test_loader_findings_are_counted(self) -> None:
        self.make_run()
        source = self.root / "eval-v77"
        source.mkdir()
        (source / "build-gates").mkdir()
        (source / "build-gates" / "cases.jsonl").write_text("invented private question\n")
        count = len(evalset.load_set(source).findings)
        self.assertGreater(count, 0)
        problem = self.run_paths.copy_set(source)
        assert isinstance(problem, report.Problem)
        self.assertIn(str(count), problem.problem)
        self.assertNotIn("private", repr(problem))

    def test_lock_lifetime_and_missing_run(self) -> None:
        run = self.run_paths
        with run.lock() as absent:
            self.assertEqual(absent, kepthome.Lock.GONE)
        self.assertFalse(self.home.path.exists())
        self.make_run()
        with run.lock() as first:
            self.assertEqual(first, kepthome.Lock.TAKEN)
            with run.lock() as second:
                self.assertEqual(second, kepthome.Lock.HELD)
        with run.lock() as third:
            self.assertEqual(third, kepthome.Lock.TAKEN)
            run.directory.rmdir()
            with run.lock() as gone:
                self.assertEqual(gone, kepthome.Lock.GONE)

    def test_replacement_during_take_refuses(self) -> None:
        self.make_run()
        run = self.run_paths
        flock = fcntl.flock

        def replace(fd: int, flags: int) -> None:
            flock(fd, flags)
            run.directory.rmdir()
            run.directory.mkdir(mode=0o700)

        with patch.object(fcntl, "flock", replace), run.lock() as result:
            self.assertIsInstance(result, report.Problem)

    def test_packet_lookup_skips_only_gradings(self) -> None:
        self.make_run()
        self.assertIsNone(self.grading.create())
        packet = self.packet(DIGEST)
        self.assertEqual(self.home.find_packet(DIGEST), packet)
        (self.home.path / "gradings-extra").mkdir(mode=0o700)
        problem = self.home.find_packet("c" * 64)
        assert isinstance(problem, report.Problem)
        self.assertIn("run", problem.problem)

    def test_packet_lookup_across_runs(self) -> None:
        self.make_run()
        other = self.home.run(RUN.replace("a", "f"))
        assert isinstance(other, kepthome.Run)
        self.assertIsNone(other.create())
        self.assertIsInstance(self.home.find_packet(DIGEST), report.Problem)
        packet = self.packet(DIGEST)
        self.assertEqual(self.home.find_packet(DIGEST), packet)
        packet.chmod(0o701)
        self.assertIsInstance(self.home.find_packet(DIGEST), report.Problem)

    def test_sweep_text_first_then_only_recorded_manifests(self) -> None:
        self.make_run()
        run = self.run_paths
        run.set_copy.mkdir(mode=0o700)
        version = run.set_copy / "eval-v77"
        version.mkdir(mode=0o700)
        (version / "text").touch()
        first = self.packet(DIGEST)
        second = self.packet("c" * 64)
        # A failed page unlink must leave even a recorded manifest for a retry.
        page = second / kepthome.PAGE
        page.unlink()
        page.mkdir()
        self.assertIsInstance(run.sweep({DIGEST}), report.Problem)
        self.assertFalse(run.set_copy.exists())
        self.assertTrue((first / kepthome.MANIFEST).exists())
        page.rmdir()
        for packet in (first, second):
            (packet / kepthome.PAGE).touch()
        self.assertEqual(run.sweep({DIGEST}), kepthome.Sweep(0, 2, 1, 1))
        self.assertFalse(first.exists())
        self.assertEqual(list(second.iterdir()), [second / kepthome.MANIFEST])
        self.assertEqual(run.sweep({"c" * 64}), kepthome.Sweep(0, 0, 1, 0))
        self.assertFalse(run.directory.exists())

    def test_sweep_checks_version_before_removing_text(self) -> None:
        self.make_run()
        run = self.run_paths
        run.set_copy.mkdir(mode=0o700)
        version = run.set_copy / "eval-v99"
        version.mkdir(mode=0o750)
        version.chmod(0o750)
        page = self.packet(DIGEST) / kepthome.PAGE
        self.assertIsInstance(run.sweep({DIGEST}), report.Problem)
        self.assertTrue(version.is_dir())
        self.assertTrue(page.is_file())

    def test_interrupted_sweep_without_packets(self) -> None:
        self.make_run()
        run = self.run_paths
        run.set_copy.mkdir(mode=0o700)
        self.assertIsInstance(run.set_root(), report.Problem)
        self.assertEqual(run.sweep(set()), kepthome.Sweep(1, 0, 0, 0))
        self.assertFalse(run.directory.exists())
        self.assertEqual(run.sweep(set()), kepthome.Sweep(0, 0, 0, 0))

    def test_sweep_removes_an_interrupted_keep_and_build_and_counts_other_entries(self) -> None:
        self.make_run()
        run = self.run_paths
        (run.directory / f"{kepthome.STAGING}answers").write_text("fictitious kept answers")
        packet = self.packet(DIGEST)
        staging = run.packets / f"{kepthome.STAGING}build"
        staging.mkdir(mode=0o700)
        (staging / kepthome.PAGE).write_text("fictitious page")
        # A build in flight or killed is never a packet, so the lookup and the listing pass over it.
        self.assertEqual(run.packet_directories(), {DIGEST: packet})
        self.assertEqual(self.home.find_packet(DIGEST), packet)
        (run.directory / "unexpected").touch()
        self.assertEqual(run.sweep({DIGEST}), kepthome.Sweep(0, 1, 1, 0, 2, 1))
        self.assertEqual(sorted(entry.name for entry in run.directory.iterdir()), ["unexpected"])

