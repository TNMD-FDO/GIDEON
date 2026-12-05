"""The panel definition and its content-free Postgres transport over a fake host."""

import hashlib
import json
import re
import subprocess
import unittest
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import patch

from test_evaluation_record import PSQL, READER_PSQL, RENDERED, FakeHost, read_psql_set

from gideon.evaluation import panel_record
from gideon.evaluation.kept_answers import KeptPin, pin
from gideon.host.report import Problem

RUN = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SITTING_ID = "aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff"
PACKET = hashlib.sha256(b"fictitious moon court packet").hexdigest()
STARTED = datetime(2026, 11, 25, 3, 0, tzinfo=UTC)
RECORDED = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
VERSION = "0.0.0-fictitious-moon"
PROMPT = "fictitious-moon@1"
PRIVATE = "FICTITIOUS judge reason about the moon court"


def _sitting_fixture() -> panel_record.Sitting:
    return panel_record.Sitting(
        sitting=SITTING_ID, kind=panel_record.SITTING, sat_on=date(2026, 12, 9), packet_digest=PACKET,
        run_id=RUN, run_started_at=STARTED, product_version=VERSION, stack="ci", reader="attorney-moon",
        judge_prompt=PROMPT, grades=(
            panel_record.PanelGrade(1, "moon-case", 2, panel_record.RANDOM, 1, 3),
            panel_record.PanelGrade(2, "moon's \\court", 1, panel_record.FAILURE_ENRICHED, 0, 1),
        ), at=RECORDED,
    )


def _sitting_row(sitting: panel_record.Sitting) -> dict[str, object]:
    assert sitting.at is not None
    return {
        **asdict(sitting), "at": sitting.at.isoformat(), "sat_on": sitting.sat_on.isoformat(),
        "run_started_at": sitting.run_started_at.isoformat(),
    }


def _run_row(kept_pin: KeptPin | None) -> dict[str, object]:
    return {
        "run_id": RUN, "slice": "research-qa-synthesis", "stack": "ci", "product_version": VERSION,
        "started_at": STARTED.astimezone(timezone(timedelta(hours=-6))).isoformat(),
        "kept_lines": None if kept_pin is None else kept_pin.lines,
        "kept_sha256": None if kept_pin is None else kept_pin.sha256,
        "gradings": [
            {"case_id": "moon-case", "repeat": 1, "prompt": PROMPT, "score": 0, "failed": False},
            {"case_id": "moon-case", "repeat": 2, "prompt": PROMPT, "score": None, "failed": True},
        ],
    }


class Disagreement(unittest.TestCase):
    def test_every_grade_pair_against_the_definition(self) -> None:
        disagreements = ((0, 0, 1, 1), (0, 0, 1, 1), (1, 1, 0, 0), (1, 1, 0, 0))
        differing = ((0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 0, 1), (1, 1, 1, 0))
        two_apart = ((0, 0, 1, 1), (0, 0, 0, 1), (1, 0, 0, 0), (1, 1, 0, 0))
        for reader in range(4):
            for judge in range(4):
                with self.subTest(reader=reader, judge=judge):
                    figures = panel_record.part_figures((
                        panel_record.PanelGrade(1, "moon-case", 1, panel_record.RANDOM, reader, judge),
                    ))
                    self.assertEqual(figures[panel_record.RANDOM], panel_record.PartFigures(
                        1, disagreements[reader][judge], differing[reader][judge], two_apart[reader][judge],
                    ))
                    self.assertEqual(figures[panel_record.RANDOM].share, disagreements[reader][judge])
                    self.assertEqual(figures[panel_record.FAILURE_ENRICHED], panel_record.PartFigures(0, 0, 0, 0))
                    self.assertIsNone(figures[panel_record.FAILURE_ENRICHED].share)

    def test_only_the_random_part_supplies_m18(self) -> None:
        grades = (
            panel_record.PanelGrade(1, "moon-case", 1, panel_record.RANDOM, 1, 2),
            panel_record.PanelGrade(2, "mars-case", 1, panel_record.RANDOM, 2, 3),
            panel_record.PanelGrade(3, "venus-case", 1, panel_record.FAILURE_ENRICHED, 0, 3),
        )
        figures = panel_record.part_figures(iter(grades))
        self.assertEqual(figures[panel_record.RANDOM], panel_record.PartFigures(2, 1, 2, 0))
        self.assertEqual(figures[panel_record.RANDOM].share, 0.5)
        self.assertEqual(figures[panel_record.FAILURE_ENRICHED], panel_record.PartFigures(1, 1, 1, 1))
        self.assertIsNone(panel_record.part_figures(grades[-1:])[panel_record.RANDOM].share)

    def test_wilson_score_bounds_for_six_disagreements_in_thirty_items(self) -> None:
        interval = panel_record.wilson_interval(6, 30)
        assert interval is not None
        low, high = interval
        # At p = 0.2 the adjusted center is about 0.23406 and the radius about 0.13901.
        self.assertAlmostEqual(low, 0.09505, places=5)
        self.assertAlmostEqual(high, 0.37306, places=5)

    def test_wilson_score_bounds_at_the_edges_and_without_trials(self) -> None:
        self.assertIsNone(panel_record.wilson_interval(0, 0))
        none = panel_record.wilson_interval(0, 4)
        all_four = panel_record.wilson_interval(4, 4)
        assert none is not None and all_four is not None
        self.assertEqual((none[0], all_four[1]), (0.0, 1.0))
        # With no successes the upper bound is z² / (4 + z²). The full count is its mirror.
        self.assertAlmostEqual(none[1], 0.48990, places=5)
        self.assertAlmostEqual(all_four[0], 0.51010, places=5)

    def test_quadratically_weighted_kappa_uses_both_marginals_and_orients_the_table(self) -> None:
        grades = (
            panel_record.PanelGrade(ordinal, f"moon-case-{ordinal}", 1, panel_record.RANDOM, reader, judge)
            for ordinal, (reader, judge) in enumerate(((0, 0), (0, 0), (1, 2), (3, 1)), 1)
        )
        kappa, table = panel_record.quadratic_weighted_kappa(grades)
        self.assertEqual(table, ((2, 0, 0, 0), (0, 0, 1, 0), (0, 0, 0, 0), (0, 1, 0, 0)))
        # Observed squared distances total 5. The marginal products give (10 + 3 + 23) / 4 = 9.
        assert kappa is not None
        self.assertAlmostEqual(kappa, 4 / 9)

    def test_kappa_bounds_and_undefined_cases(self) -> None:
        for pairs, expected in (
            (((0, 0), (3, 3)), 1.0), (((0, 3), (3, 0)), -1.0), (((2, 2), (2, 2)), None), ((), None),
        ):
            with self.subTest(pairs=pairs):
                grades = (
                    panel_record.PanelGrade(ordinal, f"moon-case-{ordinal}", 1, panel_record.RANDOM, reader, judge)
                    for ordinal, (reader, judge) in enumerate(pairs, 1)
                )
                kappa, table = panel_record.quadratic_weighted_kappa(grades)
                self.assertEqual(kappa, expected)
                self.assertEqual(sum(map(sum, table)), len(pairs))
                if not pairs:
                    self.assertEqual(table, ((0, 0, 0, 0),) * 4)

    def test_latest_recorded_sitting_stands_whole_for_its_release(self) -> None:
        original = _sitting_fixture()
        correction = replace(
            original, sitting="aaaaaaaa-bbbb-4ccc-8ddd-000000000001", at=RECORDED + timedelta(days=1),
            sat_on=original.sat_on - timedelta(days=1), grades=original.grades[:1], stack="production",
        )
        rehearsal = replace(original, kind=panel_record.REHEARSAL, at=RECORDED + timedelta(days=2))
        other = replace(original, product_version="0.0.0-fictitious-mars")
        sittings = (rehearsal, correction, original, other, replace(rehearsal, product_version="rehearsal-only"))
        self.assertEqual(panel_record.standing_sittings(sittings), {VERSION: (correction, 1), other.product_version: (other, 0)})
        tied = replace(correction, at=original.at)
        for ordered in ((original, tied), (tied, original)):
            self.assertEqual(panel_record.standing_sittings(ordered), {VERSION: (original, 1)})


class Reads(unittest.TestCase):
    def _statement(self, host: FakeHost, key: str) -> str:
        [(argv, sql)] = host.calls
        self.assertEqual(argv, READER_PSQL)
        self.assertNotIn(key, " ".join(argv))
        assert sql is not None
        binding, statement = sql.split("\n", 1)
        self.assertEqual(json.loads(read_psql_set(binding, "v_ids")), [key])
        self.assertNotIn(key, statement)
        self.assertNotRegex(statement, r"\breason\b|\bdetail\b|\bmetrics\b|\bSELECT\s+\*")
        return statement

    def test_gradings_returns_only_the_pin_and_grading_facts_from_the_run(self) -> None:
        kept_pin = pin(b'{"header":"fictitious"}\n{"case":"moon"}\n')
        for stored_pin in (kept_pin, None):
            with self.subTest(pinned=stored_pin is not None):
                host = FakeHost(stdout=json.dumps(_run_row(stored_pin)))
                result = panel_record.read_gradings(host, RENDERED, RUN.upper())
                self.assertEqual(result, panel_record.RunGradings(
                    "research-qa-synthesis", "ci", VERSION, STARTED, stored_pin,
                    (panel_record.RunGrading("moon-case", 1, PROMPT, 0),
                     panel_record.RunGrading("moon-case", 2, PROMPT, None)),
                ))
                statement = self._statement(host, RUN)
                self.assertIn("FROM public.eval_runs", statement)
                self.assertIn("result.run_id = run.run_id AND result.run_started_at = run.started_at", statement)
                self.assertIn("result.judge IS NOT NULL", statement)
                self.assertCountEqual(re.findall(r"result\.judge\s*(?:->>?|\?)\s*'([^']+)'", statement),
                                      ["prompt", "score", "failed"])
                self.assertEqual(statement.count("result.judge"), 4)
                self.assertNotRegex(statement, r"\bresult\.\*|\brow_to_json\(result\)")

        empty = FakeHost(stdout=json.dumps({**_run_row(None), "gradings": [], "slice": None}))
        self.assertEqual(panel_record.read_gradings(empty, RENDERED, RUN),
                         panel_record.RunGradings(None, "ci", VERSION, STARTED, None, ()))

    def test_sitting_reads_one_packet_and_preserves_each_ordinal(self) -> None:
        sitting = _sitting_fixture()
        host = FakeHost(stdout=json.dumps(_sitting_row(sitting)))
        self.assertEqual(panel_record.read_sitting(host, RENDERED, PACKET), sitting)
        statement = self._statement(host, PACKET)
        self.assertIn("FROM public.panel_grades", statement)
        self.assertIn("WHERE packet_digest IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))", statement)
        self.assertIn("ORDER BY ordinal", statement)

    def test_absence_and_invalid_keys_are_distinct(self) -> None:
        host = FakeHost()
        self.assertIsNone(panel_record.read_gradings(host, RENDERED, RUN))
        self.assertIsNone(panel_record.read_sitting(host, RENDERED, PACKET))
        self.assertEqual(len(host.calls), 2)
        for read in (panel_record.read_gradings, panel_record.read_sitting):
            problem = read(host, RENDERED, PRIVATE)
            self.assertIsInstance(problem, Problem)
            self.assertNotIn(PRIVATE, repr(problem))
        self.assertEqual(len(host.calls), 2)

    def test_rejects_invalid_rows_without_exposing_their_values(self) -> None:
        sitting = _sitting_row(_sitting_fixture())
        run = _run_row(None)
        for read, key, stdout in (
            (panel_record.read_gradings, RUN, json.dumps({**run, "kept_lines": 1})),
            (panel_record.read_gradings, RUN, json.dumps({**run, "gradings": [
                {"case_id": "moon-case", "repeat": 1, "prompt": PROMPT, "failed": False, "score": True},
            ]})),
            (panel_record.read_gradings, RUN, json.dumps({**run, "reason": PRIVATE})),
            (panel_record.read_sitting, PACKET, json.dumps({**sitting, "sat_on": PRIVATE})),
            (panel_record.read_sitting, PACKET, "\n".join(map(json.dumps, (sitting, sitting)))),
        ):
            with self.subTest(read=read.__name__):
                result = read(FakeHost(stdout=stdout), RENDERED, key)
                self.assertIsInstance(result, Problem)
                self.assertIn("row is invalid", repr(result))
                self.assertNotIn(PRIVATE, repr(result))

    def test_subprocess_failure_keeps_the_fix_and_discards_the_streams(self) -> None:
        for read, key in ((panel_record.read_gradings, RUN), (panel_record.read_sitting, PACKET)):
            with self.subTest(read=read.__name__):
                host = FakeHost(rc=5, stdout=PRIVATE)
                result = read(host, RENDERED, key)
                self.assertIsInstance(result, Problem)
                self.assertIn("exit 5", repr(result))
                self.assertNotIn(PRIVATE, repr(result))
                self.assertEqual(len(host.calls), 1)
                with patch.object(host, "run", side_effect=OSError(PRIVATE)) as run:
                    result = read(host, RENDERED, key)
                assert isinstance(result, Problem)
                self.assertIn("could not run", result.problem)
                self.assertIn("logs", result.fix)
                self.assertNotIn(PRIVATE, repr(result))
                run.assert_called_once()


class Writes(unittest.TestCase):
    def test_binds_values_on_stdin_in_one_partitioned_transaction(self) -> None:
        sitting = replace(_sitting_fixture(), at=None)
        host = FakeHost(stdout=PRIVATE)
        self.assertIsNone(panel_record.write_sitting(host, RENDERED, replace(sitting, grades=sitting.grades[::-1])))
        [(argv, sql)] = host.calls
        self.assertEqual(argv, PSQL)
        self.assertNotIn(sitting.packet_digest, " ".join(argv))
        assert sql is not None
        self.assertEqual(re.findall(r"^SELECT .+;$", sql, re.M), [
            "SELECT public.panel_grades_ensure_partition(:'run_started_at'::timestamptz);",
        ])
        values: dict[str, str] = {}
        bound_rows: list[dict[str, str]] = []
        for line in sql.splitlines():
            if line.startswith("\\set "):
                name = line.split(" ", 2)[1]
                values[name] = read_psql_set(line, name)
            if line.startswith("INSERT INTO "):
                self.assertEqual(line, "INSERT INTO public.panel_grades (")
                bound_rows.append(values.copy())
        expected = _sitting_row(replace(sitting, at=RECORDED))
        del expected["at"], expected["grades"]
        self.assertEqual(bound_rows, [
            {key: str(value) for key, value in {**expected, **asdict(grade)}.items()} for grade in sitting.grades
        ])
        for insert in sql.split("INSERT INTO public.panel_grades (")[1:]:
            columns, _, placeholders = insert.partition(") VALUES (")
            self.assertEqual(re.findall(r":'([a-z_]+)'", placeholders.split(");", 1)[0]),
                             [column.strip() for column in columns.split(",")])
        self.assertNotRegex(sql, r"\b(?:BEGIN|COMMIT|ON CONFLICT|RETURNING|UPDATE|DELETE)\b")
        self.assertNotIn(PRIVATE, sql)

    def test_writer_refuses_line_controls_before_starting_psql(self) -> None:
        sitting = _sitting_fixture()
        host = FakeHost()
        for character in "\r\n\x00":
            for invalid in (
                replace(sitting, reader=PRIVATE + character),
                replace(sitting, grades=(sitting.grades[0], replace(sitting.grades[1], case_id=PRIVATE + character))),
            ):
                with self.subTest(character=character):
                    result = panel_record.write_sitting(host, RENDERED, invalid)
                    assert isinstance(result, Problem)
                    self.assertIn("CR, LF, or NUL", result.problem)
                    self.assertNotIn(PRIVATE, repr(result))
        self.assertEqual(host.calls, [])

    def test_writer_reports_status_and_a_fix_without_reading_back_or_retrying(self) -> None:
        host = FakeHost(rc=3, stdout=PRIVATE)
        sitting = _sitting_fixture()
        result = panel_record.write_sitting(host, RENDERED, sitting)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, "panel write failed (exit 3)")
        self.assertIn("logs", result.fix)
        self.assertNotIn(PRIVATE, repr(result))
        self.assertNotIn("diagnostic with row values", repr(result))
        self.assertEqual(len(host.calls), 1)
        with patch.object(host, "run", side_effect=subprocess.SubprocessError(PRIVATE)) as run:
            result = panel_record.write_sitting(host, RENDERED, sitting)
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, "panel write could not run")
        self.assertIn("logs", result.fix)
        self.assertNotIn(PRIVATE, repr(result))
        run.assert_called_once()
