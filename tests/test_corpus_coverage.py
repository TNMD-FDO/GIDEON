"""Legal's coverage sentence and its source in the generation record."""

import json
import shutil
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from derivedstores_fake import matters_generation
from test_corpus_record import FakeHost
from test_index_record import row_for

from gideon.host import courts, report
from gideon.host.corpus import coverage, lockfile
from gideon.host.index.generations import generation_name
from gideon.host.index.record import GenerationRow

FIXTURES = Path(__file__).parent / "fixtures/corpus-coverage"
RENDERED = "/rendered"


def coverage_fixtures() -> tuple[tuple[lockfile.Lockfile, ...], courts.CourtMap]:
    """Read the two fictitious cuts and their court map through the release loaders."""
    directory = lockfile.read_lockfile_directory(FIXTURES / "corpus/lockfiles")
    loaded = courts.load_court_map(FIXTURES / "courts.yaml")
    assert not directory.errors, lockfile.render_errors(directory.errors)
    assert loaded.court_map is not None, courts.render_errors(loaded.errors)
    return directory.lockfiles, loaded.court_map


def _with_courts(
    source: lockfile.Lockfile, court_ids: tuple[str, ...], *, snapshot_date: str | None = None,
) -> lockfile.Lockfile:
    pin = source.sources["caselaw"]
    changed = replace(pin, courts=court_ids, snapshot_date=snapshot_date or pin.snapshot_date)
    return replace(source, sources={**source.sources, "caselaw": changed})


class CoverageSentence(unittest.TestCase):
    def setUp(self) -> None:
        (self.small, self.large), self.court_map = coverage_fixtures()

    def test_both_fictitious_seed_sentences(self) -> None:
        for source, expected in (
            (self.small, "Covers: Supreme Court of the United States; Court of Appeals for the Sixth "
                         "Circuit. Case law as of October 21, 2026."),
            (self.large, "Covers: the Supreme Court, 13 federal courts of appeals, 3 federal district "
                         "courts, and 3 state courts. Case law as of April 21, 2027."),
        ):
            with self.subTest(label=source.label):
                self.assertEqual(coverage.build_coverage(source, self.court_map), expected)

    def test_grouping_covers_every_level_in_order(self) -> None:
        self.assertEqual(tuple(level for group in coverage._COURT_GROUPS for level in group), courts.LEVELS)

    def test_six_names_in_level_then_id_order_and_seven_counted(self) -> None:
        ids = self.court_map.ids_at_level
        ordered = (
            *ids("scotus"), *ids("circuit")[:2], *ids("district")[:1],
            *ids("state_supreme")[:1], *ids("state_appellate"),
        )
        self.assertEqual(len(ordered), 6)
        source = _with_courts(self.large, ordered[::-1])
        names = "; ".join(self.court_map.courts[identifier].name for identifier in ordered)
        self.assertEqual(coverage.build_coverage(source, self.court_map).split(". ")[0], f"Covers: {names}")

        source = _with_courts(self.large, (*ordered, *ids("other")[:1]))
        self.assertEqual(
            coverage.build_coverage(source, self.court_map).split(". ")[0],
            "Covers: the Supreme Court, 2 federal courts of appeals, 1 federal district court, "
            "2 state courts, and 1 other court",
        )

    def test_one_court_and_unpadded_snapshot_day(self) -> None:
        identifier, = self.court_map.ids_at_level("scotus")
        source = _with_courts(self.small, (identifier,), snapshot_date="2099-02-03")
        name = self.court_map.courts[identifier].name
        self.assertEqual(coverage.build_coverage(source, self.court_map), f"Covers: {name}. Case law as of February 3, 2099.")

    def test_count_phrase_joins_and_remaining_singulars_and_plurals(self) -> None:
        circuit = self.court_map.ids_at_level("circuit")
        district = self.court_map.ids_at_level("district")
        state = self.court_map.ids_at_level("state_appellate")
        other = self.court_map.ids_at_level("other")
        for ids, expected in (
            (circuit[:7], "7 federal courts of appeals"),
            ((*circuit[:5], *other), "5 federal courts of appeals and 2 other courts"),
            ((*circuit[:1], *district, *state, *other),
             "1 federal court of appeals, 3 federal district courts, 1 state court, and 2 other courts"),
        ):
            with self.subTest(ids=ids):
                text = coverage.build_coverage(_with_courts(self.large, ids), self.court_map)
                self.assertEqual(text.split(". ")[0], f"Covers: {expected}")

    def test_refuses_missing_inputs_and_unmapped_level(self) -> None:
        identifier = self.large.courts[0]
        entry = replace(self.court_map.courts[identifier], level="fictitious-level")
        unmapped = replace(self.court_map, courts={**self.court_map.courts, identifier: entry})
        for source, court_map, detail in (
            (replace(self.small, sources={}), self.court_map, "no caselaw pin"),
            (_with_courts(self.small, ()), self.court_map, "no courts"),
            (_with_courts(self.small, ("fictitious-court",)), self.court_map, "missing from the court map"),
            (self.large, unmapped, "unsupported level"),
        ):
            with self.subTest(detail=detail), self.assertRaisesRegex(ValueError, detail):
                coverage.build_coverage(source, court_map)


def generation_row(source: lockfile.Lockfile, state: str = "live") -> GenerationRow:
    row = row_for()
    stamp = row.lexical_built_at
    return replace(
        row, gen_id=generation_name(row.collection, source.label, row.embedding_space),
        corpus_lockfile=source.label, lockfiles=(source.label,), pipeline=source.pipeline,
        state=state, dense_built_at=stamp, built_at=stamp,
        promoted_at=stamp if state in ("live", "retired") else None,
        retired_at=stamp if state == "retired" else None,
    )


def _host_with_rows(*rows: GenerationRow) -> FakeHost:
    return FakeHost(stdout="".join(f"{json.dumps(asdict(row))}\n" for row in rows))


class CoverageReader(unittest.TestCase):
    def setUp(self) -> None:
        (self.small, self.large), self.court_map = coverage_fixtures()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name) / "checkout"
        shutil.copytree(FIXTURES, self.checkout)

    def _replace_lockfile(self, source: lockfile.Lockfile) -> None:
        path = self.checkout / "corpus/lockfiles" / f"{source.label}.yaml"
        path.write_text(lockfile.render_lockfile(source), encoding="utf-8")

    def _expected(self, source: lockfile.Lockfile) -> coverage.CoverageOutcome:
        snapshot_date = source.sources["caselaw"].snapshot_date
        self.assertFalse(source.label.endswith(snapshot_date))
        return coverage.CoverageOutcome(
            source.line or lockfile.DEFAULT_LINE_WORD, coverage.build_coverage(source, self.court_map),
            source.label, len(source.courts), snapshot_date,
        )

    def test_newest_live_label_wins_regardless_of_append_order(self) -> None:
        for first, appended in ((self.small, self.large), (self.large, self.small)):
            with self.subTest(first=first.label):
                row = generation_row(first)
                host = _host_with_rows(replace(row, lockfiles=(*row.lockfiles, appended.label)))
                result = coverage.read_coverage(host, RENDERED, self.checkout, None, command_path="apply")
                self.assertEqual(result, self._expected(self.large))
                self.assertEqual(len(host.calls), 1)
                self.assertIn("FROM public.index_generations", host.calls[0][1] or "")

    def test_newer_label_on_a_built_or_retired_generation_is_ignored(self) -> None:
        for state in ("built", "retired"):
            with self.subTest(state=state):
                host = _host_with_rows(generation_row(self.small), generation_row(self.large, state))
                result = coverage.read_coverage(host, RENDERED, self.checkout, None, command_path="apply")
                self.assertEqual(result, self._expected(self.small))

    def test_live_matters_generation_does_not_compete_with_caselaw(self) -> None:
        row = generation_row(self.small)
        host = _host_with_rows(row, matters_generation(row.embedding_space, "live"))
        result = coverage.read_coverage(host, RENDERED, self.checkout, None, command_path="apply")
        self.assertEqual(result, self._expected(self.small))

    def test_two_live_caselaw_generations_refuse(self) -> None:
        host = _host_with_rows(generation_row(self.small), generation_row(self.large))
        self._assert_refusal(host, "collection caselaw has multiple live generations", "logs postgres")

    def test_off_line_and_uncommitted_rows_passed_over(self) -> None:
        off_line = replace(self.large, line="example-line")
        self._replace_lockfile(off_line)
        uncommitted = replace(self.large, label="corpus-2099-01-01")
        host = _host_with_rows(replace(
            generation_row(self.small), lockfiles=(self.small.label, off_line.label, uncommitted.label),
        ))
        for source in (self.small, off_line):
            with self.subTest(line=source.line):
                result = coverage.read_coverage(host, RENDERED, self.checkout, source.line, command_path="apply")
                self.assertEqual(result, self._expected(source))

    def test_no_source_keeps_only_the_line_name(self) -> None:
        for line, host in (
            (None, FakeHost()),
            (None, _host_with_rows(generation_row(self.small, "built"))),
            (None, _host_with_rows(generation_row(replace(self.small, label="corpus-2099-01-01")))),
            ("example-line", _host_with_rows(generation_row(self.small))),
        ):
            with self.subTest(line=line):
                result = coverage.read_coverage(host, RENDERED, self.checkout, line, command_path="apply")
                self.assertEqual(result, coverage.CoverageOutcome(line or lockfile.DEFAULT_LINE_WORD))

    def _assert_refusal(self, host: FakeHost, detail: str, fix: str) -> None:
        for command_path in ("apply", f"corpus install {self.small.label}"):
            for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
                with self.subTest(command=command_path, installed=installed), patch.object(report, "_installed_form", installed):
                    result = coverage.read_coverage(host, RENDERED, self.checkout, None, command_path=command_path)
                    assert isinstance(result, report.Problem), result
                    self.assertIn(detail, result.problem)
                    self.assertIn(fix, result.fix)
                    self.assertTrue(result.fix.endswith(f"{prefix} {command_path} again."), result.fix)

    def test_unreadable_record_refuses_even_when_stdout_has_rows(self) -> None:
        host = _host_with_rows(generation_row(self.small))
        host.code = 1
        self._assert_refusal(host, "generation record read failed (exit 1)", "logs postgres")

    def test_record_tool_that_cannot_run_refuses(self) -> None:
        self._assert_refusal(FakeHost(error=FileNotFoundError()), "could not run", "Restore Docker Compose and psql")

    def test_unloadable_lockfiles_refuse(self) -> None:
        sidecar = self.checkout / "corpus/lockfiles" / self.small.label / "caselaw.sha256"
        sidecar.unlink()
        self._assert_refusal(_host_with_rows(generation_row(self.small)), "file is missing", "Restore the lockfile and its companion files")

    def test_missing_lockfile_directory_refuses_rather_than_clearing_the_line(self) -> None:
        shutil.rmtree(self.checkout / "corpus/lockfiles")
        self._assert_refusal(_host_with_rows(generation_row(self.small)), "is missing", "Restore corpus/lockfiles/")

    def test_unloadable_court_map_refuses(self) -> None:
        (self.checkout / "courts.yaml").unlink()
        self._assert_refusal(_host_with_rows(generation_row(self.small)), "court map is missing", "Restore courts.yaml")

    def test_builder_failure_refuses(self) -> None:
        source = _with_courts(self.small, ("fictitious-court",))
        self._replace_lockfile(source)
        self._assert_refusal(_host_with_rows(generation_row(source)), "'fictitious-court' is missing", "Restore the lockfile and court map")
