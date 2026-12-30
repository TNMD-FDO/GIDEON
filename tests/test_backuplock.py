"""Contracts for the named host command locks."""

import json
import os
import stat
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from gideon.host import backuplock
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)


class LockFake:
    """The lock-only part of the injectable seam."""

    def __init__(self) -> None:
        self.locks: dict[str, str] = {}
        self.files: dict[str, str | OSError] = {}
        self.stats: dict[str, os.stat_result | OSError] = {}
        self.mkdir_calls: list[tuple[str, int, bool, bool]] = []
        self.take_calls: list[str] = []
        self.take_error: OSError | None = None

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key not in self.stats:
            raise FileNotFoundError(key)
        value = self.stats[key]
        if isinstance(value, OSError):
            raise value
        return value

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        value = self.files[key]
        if isinstance(value, OSError):
            raise value
        return value

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        self.mkdir_calls.append((os.fspath(path), mode, parents, exist_ok))

    def take_lock(self, path: PathLike, record: str) -> str | None:
        self.take_calls.append(os.fspath(path))
        if self.take_error is not None:
            raise self.take_error
        key = os.fspath(path)
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        self.locks.pop(os.fspath(path), None)


class RecordContracts(unittest.TestCase):
    def test_record_json_round_trip(self) -> None:
        value = backuplock.Record("backup run", 123, NOW)
        self.assertEqual(backuplock.parse(value.to_json()), value)
        self.assertEqual(len(value.to_json().splitlines()), 1)

    def test_parse_rejects_empty_non_json_and_wrong_shapes(self) -> None:
        cases = (
            "",
            "not json",
            json.dumps([]),
            json.dumps({"command": "backup run", "started": NOW.isoformat()}),
            json.dumps(
                {"command": "backup run", "pid": True, "started": NOW.isoformat()}
            ),
            json.dumps(
                {
                    "command": "backup run",
                    "pid": 123,
                    "started": NOW.replace(tzinfo=None).isoformat(),
                }
            ),
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(backuplock.parse(text))


class HoldingContracts(unittest.TestCase):
    """The backup lock's holder read leaves every lock untaken."""

    def setUp(self) -> None:
        self.io = LockFake()
        self.host = cast(Host, self.io)
        self.info = os.stat_result(
            (stat.S_IFREG | 0o600, 24680, os.makedev(0xAB, 0xCD), 1, 0, 0, 0, 0, 0, 0)
        )
        self.record = backuplock.Record("fixture restore", 12345, NOW)
        self.io.stats[backuplock.BACKUP_LOCK.path] = self.info
        self.io.files[backuplock.BACKUP_LOCK.path] = self.record.to_json()
        self.io.files[backuplock.LOCK_TABLE] = ""
        self.identity = (
            f"{os.major(self.info.st_dev):02x}:{os.minor(self.info.st_dev):02x}:"
            f"{self.info.st_ino}"
        )
        self.line = f"1: FLOCK ADVISORY WRITE {self.record.pid + 1} {self.identity} 0 EOF\n"

    def tearDown(self) -> None:
        self.assertEqual(self.io.take_calls, [])
        self.assertEqual(self.io.mkdir_calls, [])
        self.assertEqual(self.io.locks, {})

    def test_absent_file_is_free_without_reading_the_table(self) -> None:
        self.io.stats.clear()
        self.io.files.clear()
        self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(False, None))

    def test_no_matching_flock_is_free_without_reading_the_record(self) -> None:
        del self.io.files[backuplock.BACKUP_LOCK.path]
        identities = (
            f"{os.major(self.info.st_dev) + 1:x}:{os.minor(self.info.st_dev):x}:{self.info.st_ino}",
            f"{os.major(self.info.st_dev):x}:{os.minor(self.info.st_dev) + 1:x}:{self.info.st_ino}",
            f"{os.major(self.info.st_dev):x}:{os.minor(self.info.st_dev):x}:{self.info.st_ino + 1}",
        )
        for text in ("", "\n".join(self.line.replace(self.identity, key) for key in identities)):
            with self.subTest(text=text):
                self.io.files[backuplock.LOCK_TABLE] = text
                self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(False, None))

    def test_matching_flock_returns_the_record_without_pid_cross_check(self) -> None:
        self.io.files[backuplock.LOCK_TABLE] = self.line
        self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(True, self.record))

    def test_held_with_unreadable_record(self) -> None:
        self.io.files[backuplock.LOCK_TABLE] = self.line
        for text in ("", "not json", "{}"):
            with self.subTest(text=text):
                self.io.files[backuplock.BACKUP_LOCK.path] = text
                self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(True, None))

    def test_waiters_posix_and_malformed_lines_are_ignored(self) -> None:
        ignored = (
            self.line.replace("FLOCK", "-> FLOCK"),
            self.line.replace("FLOCK", "POSIX"),
            "malformed fixture line\n",
            self.line.replace(self.identity, "ab:cd"),
            self.line.replace(self.identity, "gg:cd:24680"),
            self.line.replace(self.identity, "ab:gg:24680"),
            self.line.replace(self.identity, "ab:cd:unreadable"),
            self.line.replace(self.identity, "-ab:cd:24680"),
            self.line.replace(self.identity, "ab:-cd:24680"),
            self.line.replace(self.identity, "ab:cd:-24680"),
            self.line.replace(" EOF", ""),
        )
        for text in ignored:
            with self.subTest(text=text):
                self.io.files[backuplock.LOCK_TABLE] = text
                self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(False, None))
        self.io.files[backuplock.LOCK_TABLE] = "".join(ignored) + self.line
        self.assertEqual(backuplock.held_by(self.host), backuplock.Holding(True, self.record))

    def test_stat_table_and_record_errors_propagate(self) -> None:
        error = PermissionError("fixture access failure")
        for source in ("stat", "table", "record"):
            with self.subTest(source=source):
                self.io.stats[backuplock.BACKUP_LOCK.path] = self.info
                self.io.files[backuplock.LOCK_TABLE] = self.line
                self.io.files[backuplock.BACKUP_LOCK.path] = self.record.to_json()
                if source == "stat":
                    self.io.stats[backuplock.BACKUP_LOCK.path] = error
                elif source == "table":
                    self.io.files[backuplock.LOCK_TABLE] = error
                else:
                    self.io.files[backuplock.BACKUP_LOCK.path] = error
                with self.assertRaises(PermissionError) as raised:
                    backuplock.held_by(self.host)
                self.assertIs(raised.exception, error)

    def test_requested_lock_supplies_the_file_identity_and_record(self) -> None:
        for lock, filename in (
            (backuplock.ENGINE_LOCK, "engine.lock"),
            (backuplock.RETENTION_LOCK, "retention.lock"),
            (backuplock.ANNOUNCEMENTS_SYNC_LOCK, "announcements-sync.lock"),
            (backuplock.UNAVAILABLE_LOCK, "unavailable.lock"),
            (backuplock.UNAVAILABLE_NESTED_LOCK, "unavailable-nested.lock"),
        ):
            with self.subTest(lock=lock):
                self.assertEqual(lock.path, f"{backuplock.LOCK_DIR}/{filename}")
                self.io.stats = {lock.path: self.info}
                self.io.files = {backuplock.LOCK_TABLE: self.line, lock.path: self.record.to_json()}
                self.assertEqual(backuplock.held_by(self.host, lock=lock), backuplock.Holding(True, self.record))


class LockContracts(unittest.TestCase):
    def test_take_has_held_nested_and_refused_outcomes(self) -> None:
        io = LockFake()
        host = cast(LockingHost, io)
        held = backuplock.take(host, command="backup run", now=NOW)
        self.assertEqual(held.state, backuplock.State.HELD)
        self.assertIsNone(held.problem)
        self.assertEqual(
            io.mkdir_calls,
            [(backuplock.LOCK_DIR, 0o700, True, True)],
        )
        stored = io.locks[backuplock.BACKUP_LOCK.path]
        stored_record = backuplock.parse(stored)
        self.assertIsNotNone(stored_record)
        assert stored_record is not None
        self.assertEqual(stored_record.command, "backup run")
        self.assertEqual(stored_record.started, NOW)

        nested = backuplock.take(host, command="backup push", now=NOW + timedelta(seconds=1))
        self.assertEqual(nested.state, backuplock.State.NESTED)
        self.assertIsNone(nested.problem)
        self.assertEqual(io.locks[backuplock.BACKUP_LOCK.path], stored)

        foreign = backuplock.Record("restore", os.getpid() + 1, NOW)
        io.locks[backuplock.BACKUP_LOCK.path] = foreign.to_json()
        refused = backuplock.take(host, command="backup run", now=NOW)
        self.assertEqual(refused.state, backuplock.State.REFUSED)
        self.assertEqual(
            refused.problem,
            Problem(
                f"the backup lock is held by restore since {NOW.isoformat()} "
                f"(pid {os.getpid() + 1}).",
                f"Wait for it to finish — ps -p {os.getpid() + 1} says whether it still runs "
                "— then retry.",
            ),
        )
        self.assertEqual(
            refused.holder,
            backuplock.Record("restore", os.getpid() + 1, NOW),
        )

    def test_take_refuses_empty_and_malformed_records(self) -> None:
        io = LockFake()
        host = cast(LockingHost, io)
        for text in ("", "not json"):
            with self.subTest(text=text):
                io.locks[backuplock.BACKUP_LOCK.path] = text
                refused = backuplock.take(host, command="restore", now=NOW)
                self.assertEqual(refused.state, backuplock.State.REFUSED)
                self.assertIsNone(refused.holder)
                self.assertEqual(
                    refused.problem,
                    Problem(
                        "the backup lock is held by another gideon command, its record unreadable.",
                        "Wait for the running backup or restore to finish, then retry.",
                    ),
                )

    def test_take_holder_is_none_for_held_and_nested_outcomes(self) -> None:
        host = cast(LockingHost, LockFake())
        held = backuplock.take(host, command="backup run", now=NOW)
        nested = backuplock.take(host, command="backup push", now=NOW)
        self.assertIsNone(held.holder)
        self.assertIsNone(nested.holder)

    def test_release_pops_the_lock_path(self) -> None:
        io = LockFake()
        io.locks[backuplock.BACKUP_LOCK.path] = "record"
        backuplock.release(cast(LockingHost, io))
        self.assertNotIn(backuplock.BACKUP_LOCK.path, io.locks)

    def test_claim_maps_lock_outcomes_and_release_claim_releases_only_taken(self) -> None:
        io = LockFake()
        host = cast(LockingHost, io)
        held = backuplock.claim(host, command="gideon engine verify", now=NOW)
        self.assertTrue(held.taken)
        self.assertEqual(held.detail, "engine lock taken")
        self.assertIsNone(held.holder)
        self.assertIsNone(held.refusal)
        backuplock.release_claim(host, held)
        self.assertNotIn(backuplock.ENGINE_LOCK.path, io.locks)

        io.locks[backuplock.ENGINE_LOCK.path] = backuplock.Record(
            "gideon engine verify", os.getpid(), NOW
        ).to_json()
        nested = backuplock.claim(host, command="nested", now=NOW)
        self.assertFalse(nested.taken)
        self.assertEqual(nested.detail, "engine lock held by this process")
        self.assertIsNone(nested.refusal)
        backuplock.release_claim(host, nested)
        self.assertIn(backuplock.ENGINE_LOCK.path, io.locks)

        foreign_record = backuplock.Record("eval run fixture", os.getpid() + 1, NOW)
        io.locks[backuplock.ENGINE_LOCK.path] = foreign_record.to_json()
        refused = backuplock.claim(host, command="gideon engine verify", now=NOW)
        self.assertFalse(refused.taken)
        self.assertEqual(refused.holder, foreign_record)
        self.assertEqual(
            refused.refusal,
            StageResult(
                "preconditions",
                False,
                f"the engine lock is held by {foreign_record.command} since "
                f"{NOW.isoformat()} (pid {foreign_record.pid}).",
                f"Wait for it to finish — ps -p {foreign_record.pid} says whether it still runs "
                "— then retry.",
            ),
        )
        backuplock.release_claim(host, refused)
        self.assertIn(backuplock.ENGINE_LOCK.path, io.locks)

    def test_claim_refuses_unreadable_record_and_oserror(self) -> None:
        io = LockFake()
        io.locks[backuplock.ENGINE_LOCK.path] = "unreadable fixture record"
        unreadable = backuplock.claim(
            cast(LockingHost, io), command="gideon engine verify", now=NOW
        )
        self.assertIsNone(unreadable.holder)
        self.assertEqual(
            unreadable.refusal,
            StageResult(
                "preconditions",
                False,
                "the engine lock is held by another gideon command, its record unreadable.",
                backuplock.ENGINE_LOCK.wait_fix,
            ),
        )

        io = LockFake()
        io.take_error = OSError("fixture lock access failure")
        unusable = backuplock.claim(
            cast(LockingHost, io), command="gideon engine verify", now=NOW
        )
        self.assertIsNone(unusable.holder)
        self.assertEqual(
            unusable.refusal,
            StageResult(
                "preconditions",
                False,
                "the engine lock could not be taken: fixture lock access failure",
                "Repair access to the engine lock, then retry.",
            ),
        )

    def test_lock_values_and_engine_refusal(self) -> None:
        self.assertEqual(backuplock.ANNOUNCEMENTS_SYNC_LOCK.noun, "announcements sync")
        self.assertEqual(
            backuplock.BACKUP_LOCK,
            backuplock.Lock(
                "/run/gideon/backup.lock",
                "backup",
                "Wait for the running backup or restore to finish, then retry.",
            ),
        )
        self.assertEqual(
            backuplock.ENGINE_LOCK,
            backuplock.Lock(
                "/run/gideon/engine.lock",
                "engine",
                "Wait for the running evaluation to finish, then retry.",
            ),
        )
        self.assertEqual(
            backuplock.CORPUS_LOCK,
            backuplock.Lock(
                "/run/gideon/corpus.lock",
                "corpus",
                "Wait for the running corpus cut or install to finish, then retry.",
            ),
        )
        self.assertEqual(
            backuplock.MATTERS_LOCK,
            backuplock.Lock(
                f"{backuplock.LOCK_DIR}/matters.lock",
                "matters",
                "Wait for the running matters check to finish, then retry.",
            ),
        )
        self.assertEqual(
            backuplock.RETENTION_LOCK,
            backuplock.Lock(
                "/run/gideon/retention.lock",
                "retention sweep",
                "Wait for the running retention sweep to finish, then retry.",
            ),
        )
        io = LockFake()
        io.locks[backuplock.ENGINE_LOCK.path] = backuplock.Record(
            "eval run smoke", os.getpid() + 1, NOW
        ).to_json()
        refused = backuplock.take(
            cast(LockingHost, io),
            command="eval run smoke",
            now=NOW,
            lock=backuplock.ENGINE_LOCK,
        )
        self.assertEqual(refused.state, backuplock.State.REFUSED)
        self.assertEqual(
            refused.problem,
            Problem(
                f"the engine lock is held by eval run smoke since {NOW.isoformat()} "
                f"(pid {os.getpid() + 1}).",
                f"Wait for it to finish — ps -p {os.getpid() + 1} says whether it still runs "
                "— then retry.",
            ),
        )

    def test_archive_lock_names_its_path_holder_and_wait(self) -> None:
        self.assertEqual(
            backuplock.ARCHIVE_LOCK,
            backuplock.Lock(
                "/run/gideon/archive.lock", "archive push",
                "Wait for the running archive push to finish, then retry.",
            ),
        )
        io = LockFake()
        host = cast(LockingHost, io)
        taken = backuplock.claim(
            host, command="gideon archive push", now=NOW, lock=backuplock.ARCHIVE_LOCK,
        )
        self.assertTrue(taken.taken)
        self.assertIn(backuplock.ARCHIVE_LOCK.path, io.locks)
        backuplock.release_claim(host, taken, lock=backuplock.ARCHIVE_LOCK)
        self.assertNotIn(backuplock.ARCHIVE_LOCK.path, io.locks)
        holder = backuplock.Record("gideon archive push", os.getpid() + 1, NOW)
        io.locks[backuplock.ARCHIVE_LOCK.path] = holder.to_json()
        refused = backuplock.claim(
            host, command="gideon archive push", now=NOW, lock=backuplock.ARCHIVE_LOCK,
        )
        self.assertEqual(refused.holder, holder)
        assert refused.refusal is not None
        self.assertIn("archive push lock", refused.refusal.detail)
        self.assertIn(holder.command, refused.refusal.detail)
        self.assertIn(f"ps -p {holder.pid}", refused.refusal.fix)
        backuplock.release_claim(host, refused, lock=backuplock.ARCHIVE_LOCK)
        self.assertIn(backuplock.ARCHIVE_LOCK.path, io.locks)

    def test_import_claim_has_its_own_path_and_reports_an_unreadable_holder_without_waiting(self) -> None:
        lock = backuplock.IMPORT_LOCK
        self.assertEqual(lock.path, f"{backuplock.LOCK_DIR}/matters-import.lock")
        self.assertEqual(lock.noun, "matters import")
        self.assertIn("an import is already walking", lock.wait_fix.lower())
        io = LockFake()
        io.locks[backuplock.RECONCILE_LOCK.path] = "unrelated"
        host = cast(LockingHost, io)
        taken = backuplock.claim(host, command="gideon matters import", now=NOW, lock=lock)
        self.assertTrue(taken.taken)
        self.assertEqual(backuplock.parse(io.locks[lock.path]), backuplock.Record("gideon matters import", os.getpid(), NOW))
        backuplock.release_claim(host, taken, lock=lock)
        self.assertEqual(io.locks, {backuplock.RECONCILE_LOCK.path: "unrelated"})

        io.locks[lock.path] = ""
        refused = backuplock.claim(host, command="gideon matters import", now=NOW, lock=lock)
        self.assertTrue(refused.held)
        assert refused.refusal is not None
        self.assertIn("matters import lock", refused.refusal.detail)
        self.assertEqual(refused.refusal.fix, lock.wait_fix)
        self.assertEqual(io.take_calls, [lock.path, lock.path])

    def test_corpus_claim_names_holder_and_releases(self) -> None:
        io = LockFake()
        host = cast(LockingHost, io)
        taken = backuplock.claim(
            host, command="gideon corpus cut", now=NOW, lock=backuplock.CORPUS_LOCK,
        )
        self.assertTrue(taken.taken)
        self.assertIn(backuplock.CORPUS_LOCK.path, io.locks)
        backuplock.release_claim(host, taken, lock=backuplock.CORPUS_LOCK)
        self.assertNotIn(backuplock.CORPUS_LOCK.path, io.locks)

        holder = backuplock.Record("gideon corpus cut", os.getpid() + 1, NOW)
        io.locks[backuplock.CORPUS_LOCK.path] = holder.to_json()
        refused = backuplock.claim(
            host, command="gideon corpus cut", now=NOW, lock=backuplock.CORPUS_LOCK,
        )
        self.assertFalse(refused.taken)
        self.assertEqual(refused.holder, holder)
        assert refused.refusal is not None
        self.assertIn("corpus lock", refused.refusal.detail)
        self.assertIn(holder.command, refused.refusal.detail)


class ModelRecordsWait(unittest.TestCase):
    def setUp(self) -> None:
        self.io = LockFake()
        self.host = cast(LockingHost, self.io)
        self.lock = backuplock.MODEL_RECORDS_LOCK
        self.holder = backuplock.Record("fictitious model write", os.getpid() + 1, NOW)
        self.sleeps: list[float] = []

    def test_free_lock_is_taken_immediately(self) -> None:
        result = backuplock.take_with_wait(self.host, command="apply", now=NOW, sleep=self.sleeps.append)
        self.assertEqual(result, backuplock.Outcome(backuplock.State.HELD))
        self.assertEqual(self.lock.path, f"{backuplock.LOCK_DIR}/model-records.lock")
        self.assertEqual(self.io.take_calls, [self.lock.path])
        self.assertEqual(self.sleeps, [])

    def test_wait_takes_the_lock_after_the_holder_releases(self) -> None:
        self.io.locks[self.lock.path] = self.holder.to_json()

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            if len(self.sleeps) == 2:
                self.io.release_lock(self.lock.path)

        result = backuplock.take_with_wait(self.host, command="apply", now=NOW, sleep=sleep)
        self.assertEqual(result, backuplock.Outcome(backuplock.State.HELD))
        self.assertEqual(self.sleeps, [backuplock.MODEL_RECORDS_POLL_SECONDS] * 2)
        self.assertEqual(self.io.take_calls, [self.lock.path] * 3)

    def test_expired_wait_returns_the_last_holder_without_another_sleep(self) -> None:
        self.io.locks[self.lock.path] = self.holder.to_json()
        last = backuplock.Record("fictitious next model write", os.getpid() + 2, NOW)
        spacing = backuplock.MODEL_RECORDS_POLL_SECONDS
        retries = backuplock.MODEL_RECORDS_WAIT_SECONDS // spacing

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            if len(self.sleeps) == retries:
                self.io.locks[self.lock.path] = last.to_json()

        result = backuplock.take_with_wait(self.host, command="apply", now=NOW, sleep=sleep)
        self.assertEqual(result.state, backuplock.State.REFUSED)
        self.assertEqual(result.holder, last)
        assert result.problem is not None
        self.assertIn(last.command, result.problem.problem)
        self.assertIn(f"pid {last.pid}", result.problem.problem)
        self.assertEqual(self.io.take_calls, [self.lock.path] * (retries + 1))
        self.assertEqual(self.sleeps, [spacing] * retries)

    def test_nested_lock_returns_immediately(self) -> None:
        stored = backuplock.Record(self.holder.command, os.getpid(), NOW).to_json()
        self.io.locks[self.lock.path] = stored
        result = backuplock.take_with_wait(self.host, command="apply", now=NOW, sleep=self.sleeps.append)
        self.assertEqual(result, backuplock.Outcome(backuplock.State.NESTED))
        self.assertEqual(self.io.locks[self.lock.path], stored)
        self.assertEqual(self.io.take_calls, [self.lock.path])
        self.assertEqual(self.sleeps, [])


class WaitingClaim(unittest.TestCase):
    def setUp(self) -> None:
        self.io = LockFake()
        self.host = cast(LockingHost, self.io)
        self.lock = backuplock.ENGINE_LOCK
        self.holder = backuplock.Record("fictitious first evaluation", os.getpid() + 1, NOW)
        self.io.locks[self.lock.path] = self.holder.to_json()
        self.sleeps: list[float] = []

    def test_takes_the_engine_lock_after_polling(self) -> None:
        poll = 3

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            if len(self.sleeps) == 2:
                self.io.release_lock(self.lock.path)

        claim = backuplock.claim(
            self.host, command="backup drill", now=NOW,
            wait_seconds=3 * poll, poll_seconds=poll, sleep=sleep,
        )

        self.assertEqual(claim, backuplock.Claim(True, "engine lock taken", None, None))
        self.assertEqual(self.sleeps, [poll, poll])
        self.assertEqual(self.io.take_calls, [self.lock.path] * 3)
        self.assertEqual(
            backuplock.parse(self.io.locks[self.lock.path]),
            backuplock.Record("backup drill", os.getpid(), NOW),
        )

    def test_spends_the_wait_and_refuses_with_the_last_holder(self) -> None:
        poll, remainder = 3, 2
        last = backuplock.Record("fictitious next evaluation", self.holder.pid + 1, NOW)

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            if seconds == remainder:
                self.io.locks[self.lock.path] = last.to_json()

        claim = backuplock.claim(
            self.host, command="backup drill", now=NOW,
            wait_seconds=2 * poll + remainder, poll_seconds=poll, sleep=sleep,
        )

        self.assertFalse(claim.taken)
        self.assertEqual(claim.holder, last)
        assert claim.refusal is not None
        self.assertIn(last.command, claim.refusal.detail)
        self.assertIn(f"ps -p {last.pid}", claim.refusal.fix)
        self.assertEqual(self.sleeps, [poll, poll, remainder])
        self.assertEqual(self.io.take_calls, [self.lock.path] * 4)


class ConditionalClaim(unittest.TestCase):
    def setUp(self) -> None:
        self.io = LockFake()
        self.host = cast(LockingHost, self.io)
        self.lock = backuplock.DRILL_LOCK
        self.problem = Problem("fictitious holder is busy", "Wait for the fictitious holder, then retry.")

    def test_condition_is_read_before_each_attempt_and_held_skips_the_take(self) -> None:
        holder = backuplock.Record("fictitious competing drill", os.getpid() + 1, NOW)
        self.io.locks[self.lock.path] = holder.to_json()
        reads: list[int] = []
        states = iter((backuplock.Condition(), backuplock.Condition(self.problem, held=True), backuplock.Condition()))
        sleeps: list[float] = []

        def condition() -> backuplock.Condition:
            reads.append(len(self.io.take_calls))
            return next(states)

        def sleep(seconds: float) -> None:
            if not sleeps:
                self.io.release_lock(self.lock.path)
            sleeps.append(seconds)

        claim = backuplock.claim(
            self.host, command="backup drill", now=NOW, lock=self.lock,
            wait_seconds=5, poll_seconds=2, sleep=sleep, condition=condition,
        )
        self.assertEqual(self.lock.path, f"{backuplock.LOCK_DIR}/drill.lock")
        self.assertEqual(claim, backuplock.Claim(True, "drill lock taken", None, None))
        self.assertEqual(reads, [0, 1, 1])
        self.assertEqual(sleeps, [2, 2])
        self.assertEqual(self.io.take_calls, [self.lock.path] * 2)

    def test_held_condition_spends_the_bound_and_refuses_with_the_last_problem(self) -> None:
        sleeps: list[float] = []
        last = Problem("fictitious next holder is busy", "Wait for the next holder, then retry.")
        problems = iter([self.problem] * 3 + [last])
        claim = backuplock.claim(
            self.host, command="backup drill", now=NOW, lock=self.lock,
            wait_seconds=5, poll_seconds=2, sleep=sleeps.append,
            condition=lambda: backuplock.Condition(next(problems), held=True),
        )
        self.assertEqual(claim, backuplock.Claim(
            False, "", None, StageResult("preconditions", False, last.problem, last.fix), held=True,
        ))
        self.assertEqual(sleeps, [2, 2, 1])
        self.assertEqual(self.io.take_calls, [])

    def test_unreadable_condition_stops_immediately(self) -> None:
        unreadable = Problem("fictitious condition is unreadable", "Repair the fictitious reader, then retry.")
        for polls in (0, 1):
            with self.subTest(polls=polls):
                sleeps: list[float] = []
                states = iter([backuplock.Condition(self.problem, held=True)] * polls + [backuplock.Condition(unreadable)])
                claim = backuplock.claim(
                    self.host, command="backup drill", now=NOW, lock=self.lock,
                    wait_seconds=5, poll_seconds=2, sleep=sleeps.append, condition=states.__next__,
                )
                self.assertEqual(claim, backuplock.Claim(
                    False, "", None, StageResult("preconditions", False, unreadable.problem, unreadable.fix),
                ))
                self.assertEqual(sleeps, [2] * polls)
                self.assertEqual(self.io.take_calls, [])

    def test_claim_without_wait_checks_its_condition(self) -> None:
        claim = backuplock.claim(
            self.host, command="backup drill", now=NOW, lock=self.lock,
            condition=lambda: backuplock.Condition(self.problem, held=True),
        )
        self.assertTrue(claim.held)
        self.assertEqual(claim.refusal, StageResult("preconditions", False, self.problem.problem, self.problem.fix))
        self.assertEqual(self.io.take_calls, [])

    def test_only_another_holder_sets_held_on_a_flock_claim(self) -> None:
        for pid, held in ((os.getpid(), False), (os.getpid() + 1, True)):
            with self.subTest(held=held):
                self.io.locks[self.lock.path] = backuplock.Record("fictitious drill", pid, NOW).to_json()
                claim = backuplock.claim(self.host, command="backup drill", now=NOW, lock=self.lock)
                self.assertFalse(claim.taken)
                self.assertEqual(claim.held, held)
                self.assertEqual(claim.refusal is not None, held)
        self.io.take_error = PermissionError("fictitious lock access failure")
        claim = backuplock.claim(self.host, command="backup drill", now=NOW, lock=self.lock)
        self.assertFalse(claim.held)
        assert claim.refusal is not None
        self.assertIn("fictitious lock access failure", claim.refusal.detail)


class RealLockContracts(unittest.TestCase):
    def test_real_lock_refuses_then_reopens_after_release(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backup.lock"
            first = backuplock.Record("backup run", 101, NOW).to_json()
            second = backuplock.Record("restore", 202, NOW + timedelta(seconds=1)).to_json()
            first_host = RealHost()
            second_host = RealHost()
            self.assertIsNone(first_host.take_lock(path, first))
            self.assertEqual(second_host.take_lock(path, second), first)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            first_host.release_lock(path)
            self.assertIsNone(second_host.take_lock(path, second))
            self.assertEqual(path.read_text(encoding="utf-8"), second)
            second_host.release_lock(path)
            self.assertTrue(path.exists())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
