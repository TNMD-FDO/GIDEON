"""Archive name, age, and audit contracts over the host seam."""

import stat
import unittest
from pathlib import Path
from unittest.mock import patch

from forms_harness import command_form
from test_retention_sweep import DAY_SECONDS, RENDERED, FakeHost, audit_batches

from gideon.host import auditarchives, partitiondrops, report
from gideon.host.auditarchives import ArchivesResult
from gideon.host.render.owui import AUDIT_LOG_FILE

DIRECTORY = Path("/fictional/archive-directory")
RUN_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
START = 2_000_000_000
CUTOFF = START - partitiondrops.YEAR_DAYS * DAY_SECONDS
LIVE = Path(AUDIT_LOG_FILE).name
STEM = Path(LIVE).stem
EXTENSION = Path(LIVE).suffix
STAMP = "2030-01-01_00-00-00_123456"
SECOND_STAMP = "2030-01-02_01-02-03_654321"


def archive_name(suffix: str = "", *, compressed: bool = True, stamp: str = STAMP) -> str:
    return f"{STEM}.{stamp}{suffix}{EXTENSION}" + (".zip" if compressed else "")


class Archives(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost([], {})
        self.host.archives_dir = DIRECTORY

    def run_archives(self) -> ArchivesResult:
        names = tuple(self.host.archive_files)
        result = auditarchives.run(
            self.host, RENDERED, run_id=RUN_ID, start_second=START, archives_dir=DIRECTORY,
        )
        for name in names:
            for output in (repr(result), repr(result.problem), repr(result.audit_problem),
                           auditarchives.counts_text(result), "\n".join(self.host.audit_sql)):
                self.assertNotIn(name, output)
        return result

    def test_only_rotated_regular_archive_names_are_read_and_removed(self) -> None:
        valid = {
            archive_name(), archive_name(compressed=False), archive_name(".2"), archive_name(".10", compressed=False),
            archive_name(f".{SECOND_STAMP}"), archive_name(f".{SECOND_STAMP}.12", compressed=False),
        }
        ignored = {
            LIVE, LIVE + ".zip", f"{STEM}.2{EXTENSION}.zip", "unrelated.zip", archive_name(".1"),
            archive_name(".02"), archive_name(".2.3"), archive_name(f".{SECOND_STAMP}.1"),
            archive_name(stamp="2030-01-01_00-00-00_12345"), archive_name() + ".zip",
            f"{STEM}.{STAMP}.txt.zip", f"other.{STAMP}{EXTENSION}.zip",
        }
        for name in valid | ignored:
            self.host.add_archive(name, CUTOFF - 1)
        nonregular = {
            archive_name(".3"): stat.S_IFLNK, archive_name(".4"): stat.S_IFDIR,
            archive_name(".5"): stat.S_IFIFO,
        }
        for name, mode in nonregular.items():
            self.host.add_archive(name, CUTOFF - 1, mode=mode)

        result = self.run_archives()

        self.assertEqual(result, ArchivesResult(listed=len(valid), removed=len(valid), audit_written=2))
        self.assertEqual(set(self.host.archive_files), ignored | nonregular.keys())
        self.assertEqual({name for kind, name in self.host.events if kind == "archive-lstat"}, valid | nonregular.keys())
        self.assertEqual({name for kind, name in self.host.events if kind == "archive-unlink"}, valid)

    def test_mtime_is_strictly_before_the_cutoff_and_intent_and_outcome_surround_removal(self) -> None:
        older = archive_name(stamp=SECOND_STAMP)
        equal = archive_name()
        younger = archive_name(".2")
        for name, mtime in ((older, CUTOFF - 0.25), (equal, CUTOFF), (younger, CUTOFF + 0.25)):
            self.host.add_archive(name, mtime)

        result = self.run_archives()

        self.assertEqual(result, ArchivesResult(listed=3, removed=1, kept=2, audit_written=2))
        self.assertEqual(set(self.host.archive_files), {equal, younger})
        (intent,), (outcome,) = audit_batches(self.host)
        self.assertEqual((intent["kind"], outcome["kind"]), ("audit_archives_sweep", "audit_archives_swept"))
        self.assertEqual(intent["detail"], {"cutoff": CUTOFF, "count": 1})
        self.assertEqual(outcome["detail"], {"removed": 1, "failed": 0})
        for row in (intent, outcome):
            self.assertEqual(row["run_id"], RUN_ID)
            self.assertIsNone(row["actor_user_id"])
            self.assertIsNone(row["user_id"])
            self.assertIsNone(row["chat_id"])
        intent_event, outcome_event = (index for index, (kind, _) in enumerate(self.host.events) if kind == "SQL")
        removal = self.host.events.index(("archive-unlink", older))
        self.assertLess(intent_event, removal)
        self.assertLess(removal, outcome_event)
        self.assertEqual(auditarchives.counts_text(result), "listed=3, removed=1, kept=2, failed=0")

    def test_missing_directory_fails_and_removes_nothing(self) -> None:
        self.host.archive_list_error = FileNotFoundError("fictitious missing archive directory")
        result = self.run_archives()
        self.assertEqual((result.listed, result.removed, result.failed, result.audit_written), (0, 0, 0, 0))
        assert result.problem is not None
        self.assertEqual(result.problem.problem, "Retention archive directory is missing.")
        self.assertIn(str(DIRECTORY), result.problem.fix)
        self.assertNotIn("fictitious", result.problem.problem + result.problem.fix)
        self.assertEqual(self.host.audit_sql, [])

    def test_no_matching_archive_is_empty_and_young_only_writes_nothing(self) -> None:
        self.host.events.clear()
        self.host.add_archive(LIVE, CUTOFF - 1)
        self.assertEqual(self.run_archives(), ArchivesResult())
        self.assertEqual(self.host.events, [("archives", "list")])
        self.host.add_archive(archive_name(), CUTOFF)
        self.assertEqual(self.run_archives(), ArchivesResult(listed=1, kept=1))
        self.assertEqual(self.host.audit_sql, [])

    def test_unreadable_directory_fails_without_exposing_diagnostics(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.host.archive_list_error = PermissionError("fictitious private diagnostic")
                result = self.run_archives()
                self.assertEqual(result, ArchivesResult(problem=result.problem))
                assert result.problem is not None
                self.assertIn("directory is unreadable", result.problem.problem)
                self.assertNotIn("fictitious private diagnostic", repr(result.problem))
                self.assertEqual(result.problem.fix, (
                    f"Correct ownership and permissions for {DIRECTORY}, then re-run {report.command('retention sweep')}."
                ))
                self.assertEqual(self.host.audit_sql, [])

    def test_stat_and_unlink_errors_fail_the_row_but_independent_candidates_are_removed(self) -> None:
        unreadable, refused, removed = archive_name(), archive_name(".2"), archive_name(".3")
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.setUp()
                for name in (unreadable, refused, removed):
                    self.host.add_archive(name, CUTOFF - 1)
                self.host.archive_stat_errors.add(unreadable)
                self.host.archive_unlink_errors.add(refused)

                result = self.run_archives()

                self.assertEqual(result, ArchivesResult(listed=3, removed=1, failed=2, audit_written=2, problem=result.problem))
                assert result.problem is not None
                self.assertIn("failed for 2", result.problem.problem)
                self.assertEqual(result.problem.fix, (
                    f"Correct ownership and permissions for {DIRECTORY}, then re-run {report.command('retention sweep')}."
                ))
                self.assertEqual(set(self.host.archive_files), {unreadable, refused})
                (intent,), (outcome,) = audit_batches(self.host)
                self.assertEqual(intent["detail"], {"cutoff": CUTOFF, "count": 2})
                self.assertEqual(outcome["detail"], {"removed": 1, "failed": 2})

    def test_failed_intent_removes_nothing_and_failed_outcome_keeps_the_intent(self) -> None:
        name = archive_name()
        for failed_write in (0, 1):
            with self.subTest(failed_write=failed_write):
                self.setUp()
                self.host.add_archive(name, CUTOFF - 1)
                self.host.fail_writes.add(failed_write)

                result = self.run_archives()

                self.assertEqual(result, ArchivesResult(
                    listed=1, removed=failed_write, kept=1 - failed_write, audit_written=failed_write,
                    problem=result.problem, audit_problem=result.problem,
                ))
                self.assertIsNotNone(result.audit_problem)
                self.assertEqual(name in self.host.archive_files, failed_write == 0)
                self.assertEqual([kind for kind, _ in self.host.events if kind == "archive-unlink"], ["archive-unlink"] * failed_write)
                self.assertEqual([row["kind"] for batch in audit_batches(self.host) for row in batch],
                                 ["audit_archives_sweep"] * failed_write)
                assert result.problem is not None
                self.assertIn("logs postgres", result.problem.fix)

    def test_a_file_replaced_during_the_intent_write_is_rechecked_before_removal(self) -> None:
        name = archive_name()
        self.host.add_archive(name, CUTOFF - 1)
        original = self.host.lstat

        def replaced(path: Path) -> object:
            if self.host.audit_sql:
                self.host.add_archive(name, CUTOFF + 1)
            return original(path)

        with patch.object(self.host, "lstat", side_effect=replaced):
            result = self.run_archives()

        self.assertEqual(result, ArchivesResult(listed=1, kept=1, audit_written=2))
        self.assertIn(name, self.host.archive_files)
        self.assertFalse(any(kind == "archive-unlink" for kind, _ in self.host.events))
        (intent,), (outcome,) = audit_batches(self.host)
        self.assertEqual(intent["detail"], {"cutoff": CUTOFF, "count": 1})
        self.assertEqual(outcome["detail"], {"removed": 0, "failed": 0})
