"""Hold the judge self-agreement definition, its decoding inputs, and the regrades read."""

import ast
import inspect
import json
import sys
import unittest
from collections.abc import Sequence
from dataclasses import FrozenInstanceError, dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

import test_evaluation_cross_judge as fixture
from test_evaluation_pairing import imports
from test_evaluation_record import READER_PSQL, RENDERED, FakeHost, read_psql_set

from gideon.evaluation import (
    cross_judge,
    kept_answers,
    record,
    sampling,
    self_agreement,
)
from gideon.host.report import Problem


@dataclass(frozen=True)
class RecordedRegrade:
    """A run and its result projections in the fake record."""

    run_id: str
    source_run: str
    decoding: str
    gradings: tuple[dict[str, object], ...]
    started_at: datetime = fixture.SOURCE_START
    partial: bool = False
    kind: str = self_agreement.KIND


def regrade_rows(source_run: str, runs: Sequence[RecordedRegrade]) -> str:
    """Serve the newest complete recorded regrades as JSON rows."""

    newest: dict[str, RecordedRegrade] = {}
    for run in sorted(runs, key=lambda run: (run.started_at, UUID(run.run_id)), reverse=True):
        if run.source_run == source_run and run.kind == self_agreement.KIND and not run.partial and run.decoding in self_agreement.DECODINGS:
            newest.setdefault(run.decoding, run)
    return "\n".join(json.dumps({"run_id": run.run_id, "decoding": run.decoding, "gradings": run.gradings}) for run in newest.values())


class CompareGrades(unittest.TestCase):
    def test_share_exact_agreement_failures_kappa_and_recorded_retries(self) -> None:
        pairs = (
            (0, 0), (1, 0), (2, 3), (3, 1),
            (None, 0), (None, 2), (1, None), (None, None), (None, None), (None, None),
        )

        reading = self_agreement.compare_grades(iter(pairs), retried=2)

        # Rows each have one score and column totals are (2, 1, 0, 1).
        # Squared gaps sum to 6 observed and (2*14 + 6 + 14)/4 = 12 expected.
        self.assertEqual(reading, self_agreement.Reading(
            paired=4, recorded_failed_only=2, regraded_failed_only=1, both_failed=3,
            same_side=3, exact=1, kappa=1 - 6 / 12, retried=2,
        ))
        self.assertEqual(reading.share, 3 / 4)
        self.assertEqual(self_agreement.lines(reading), (
            self_agreement.DEFINITION_ID,
            "paired 4",
            "grading failures (recorded only 2, regraded only 1, both 3)",
            "same side of M18's cut 75.0% (3/4)",
            "exact agreement 1",
            "quadratic-weighted κ 0.500",
            "recorded gradings retried 2",
        ))

    def test_empty_reading_has_no_share_or_kappa(self) -> None:
        reading = self_agreement.compare_grades((), retried=0)

        self.assertEqual(reading, self_agreement.Reading(
            paired=0, recorded_failed_only=0, regraded_failed_only=0, both_failed=0,
            same_side=0, exact=0, kappa=None, retried=0,
        ))
        self.assertIsNone(reading.share)
        lines = self_agreement.lines(reading)
        self.assertIn("same side of M18's cut not measurable (0/0)", lines)
        self.assertIn("quadratic-weighted κ not measurable", lines)

    def test_scores_in_one_cell_give_a_share_but_undefined_kappa(self) -> None:
        reading = self_agreement.compare_grades(((2, 2), (2, 2)), retried=0)

        self.assertEqual(reading.share, 1)
        self.assertEqual(reading.exact, 2)
        self.assertIsNone(reading.kappa)
        lines = self_agreement.lines(reading)
        self.assertIn("same side of M18's cut 100.0% (2/2)", lines)
        self.assertIn("quadratic-weighted κ not measurable", lines)

    def test_lines_and_repr_expose_only_figures(self) -> None:
        graded = fixture._answer(921, 1, 2)
        failed = fixture._answer(922, 1, None)
        pairs = tuple((cast(int | None, answer.judge.get("score")), 1) for answer in (graded, failed))

        reading = self_agreement.compare_grades(pairs, retried=0)
        rendered = "\n".join(self_agreement.lines(reading))
        for private in (
            graded.case_id, failed.case_id, graded.message_id, fixture.QUESTION, fixture.REFERENCE,
            fixture.ANSWER, fixture.CAPTION, fixture.PASSAGE, fixture.REASON, fixture.DETAIL,
        ):
            with self.subTest(private=private):
                self.assertNotIn(private, rendered)
                self.assertNotIn(private, repr(reading))


class Decoding(unittest.TestCase):
    def test_both_decodings_exclude_zero_and_sampled_leaves_room_for_retry(self) -> None:
        for decoding, admits_bound in ((self_agreement.SHIPPED, True), (self_agreement.SAMPLED, False)):
            seeds = self_agreement.seed_range(decoding)
            for seed, expected in ((0, False), (1, True), (sampling.MAX_SEED - 1, True), (sampling.MAX_SEED, admits_bound)):
                with self.subTest(decoding=decoding, seed=seed):
                    self.assertEqual(seed in seeds, expected)

    def test_shipped_samples_only_the_retry_and_sampled_advances_the_seed(self) -> None:
        held = sampling.HeldSet(seed=23, values={"temperature": 0.625})

        first, retry = self_agreement.held_sets(self_agreement.SHIPPED, held)
        self.assertIsNone(first)
        self.assertEqual(retry.request_fields, held.request_fields)

        first, retry = self_agreement.held_sets(self_agreement.SAMPLED, held)
        assert first is not None
        self.assertEqual(first.request_fields, held.request_fields)
        self.assertEqual(retry.request_fields, {**held.request_fields, "seed": held.seed + 1})

    def test_overrides_carry_the_kept_pin_and_decoding_inputs(self) -> None:
        header = kept_answers.KeptHeader(
            kept_answers.FORMAT, fixture.RUN, cross_judge.SLICE, fixture.PROMPT,
            "0.0.0-fictional", "example/fictional-answering-generator", "a1" * 20,
        )
        pin = kept_answers.pin(b"fictitious kept answer file\n")
        judge_pin = (header.generator_repo, header.generator_revision)
        seed = 23

        overrides = self_agreement.build_overrides(
            header.run_id, header, pin, judge_pin, decoding=self_agreement.SAMPLED, seed=seed, retry_seed=seed + 1,
        )

        self.assertEqual(overrides, {self_agreement.OVERRIDE_KEY: {
            "definition": self_agreement.DEFINITION_ID,
            "source_run": header.run_id,
            "kept": {"lines": pin.lines, "sha256": pin.sha256},
            "judge_prompt": header.judge_prompt,
            "judge": {"repo": header.generator_repo, "revision": header.generator_revision},
            "decoding": self_agreement.SAMPLED,
            "seed": seed,
            "retry_seed": seed + 1,
        }})


class ReadRegrades(unittest.TestCase):
    def test_part_share_counts_only_scored_agreements_and_all_regrade_failures(self) -> None:
        pairs = ((0, 1), (2, 3), (1, 2), (None, 3), (3, None), (None, None))

        self.assertEqual(self_agreement.part_share(pairs), (2, 3, 2))
        self.assertEqual(self_agreement.part_share(()), (0, 0, 0))

    def test_metrics_read_selects_the_newest_complete_run_per_decoding(self) -> None:
        shipped, sampled = self_agreement.DECODINGS
        answer = fixture._answer(921, 1, 2)
        scored = {"case_id": answer.case_id, "repeat": answer.repeat, "score": 3, "failed": False}
        failed = {**scored, "repeat": answer.repeat + 1, "score": None, "failed": True}
        tied_start = fixture.SOURCE_START - timedelta(seconds=30)
        runs = (
            RecordedRegrade(str(UUID(int=309)), fixture.RUN, shipped, (scored,), started_at=tied_start),
            RecordedRegrade(str(UUID(int=302)), fixture.RUN, sampled, (failed,), started_at=tied_start),
            RecordedRegrade(str(UUID(int=303)), fixture.RUN, sampled, (scored,), started_at=tied_start),
            RecordedRegrade(str(UUID(int=304)), fixture.RUN, sampled, (), partial=True),
            RecordedRegrade(str(UUID(int=305)), str(UUID(int=201)), shipped, (failed,)),
            RecordedRegrade(str(UUID(int=306)), fixture.RUN, shipped, (failed,), kind=cross_judge.KIND),
            RecordedRegrade(str(UUID(int=307)), fixture.RUN, shipped, (scored, failed), started_at=fixture.SOURCE_START),
            RecordedRegrade(str(UUID(int=308)), fixture.RUN, "fictitious-decoding", (failed,)),
        )
        host = FakeHost(stdout=regrade_rows(fixture.RUN, runs))

        regrades = self_agreement.read_regrades(host, RENDERED, fixture.RUN)

        assert isinstance(regrades, dict), regrades
        self.assertEqual(regrades, {
            shipped: self_agreement.Regrade(runs[6].run_id, shipped, {(answer.case_id, 1): 3, (answer.case_id, 2): None}),
            sampled: self_agreement.Regrade(runs[2].run_id, sampled, {(answer.case_id, 1): 3}),
        })
        self.assertNotIn(answer.case_id, repr(regrades))
        with self.assertRaises(FrozenInstanceError):
            regrades[shipped].decoding = sampled  # type: ignore[misc]
        [(argv, sql)] = host.calls
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        binding, statement = sql.split("\n", 1)
        self.assertEqual(read_psql_set(binding, "source_run"), fixture.RUN)
        for fragment in (
            "SELECT DISTINCT ON (decoding)",
            f"WHERE kind = '{self_agreement.KIND}' AND NOT partial",
            f"overrides -> '{self_agreement.OVERRIDE_KEY}' ->> 'source_run' = :'source_run'",
            f"overrides -> '{self_agreement.OVERRIDE_KEY}' ->> 'decoding' IN ('{shipped}', '{sampled}')",
            "ORDER BY decoding, started_at DESC, run_id DESC",
            "result.run_id = run.run_id AND result.run_started_at = run.started_at",
            "'case_id', result.case_id, 'repeat', result.repeat",
            "'score', result.judge -> 'score', 'failed', result.judge ? 'failed'",
        ):
            self.assertIn(fragment, statement)
        for forbidden in ("reason", "detail", "result.*", "'judge'"):
            self.assertNotIn(forbidden, statement)

    def test_malformed_rows_refuse_without_echoing_values(self) -> None:
        scoring = {"case_id": fixture.DETAIL, "repeat": 1, "score": 0, "failed": False}
        row = {"run_id": str(UUID(int=300)), "decoding": self_agreement.SHIPPED, "gradings": [scoring]}
        for bad in (
            {**row, "run_id": fixture.DETAIL}, {**row, "decoding": fixture.DETAIL},
            {**row, "gradings": [{**scoring, "failed": True}]},
            {**row, "gradings": [{**scoring, "score": True}]},
            {**row, "gradings": [{**scoring, "score": None}]},
            {**row, "gradings": [{**scoring, "reason": fixture.REASON}]},
            {**row, "gradings": [scoring, scoring]},
        ):
            with self.subTest(bad=bad):
                host = FakeHost(stdout=json.dumps(bad))
                self.assertEqual(self_agreement.read_regrades(host, RENDERED, fixture.RUN), Problem(
                    "self-agreement regrades row is invalid", record.reader_logs_fix(RENDERED),
                ))
        duplicate = FakeHost(stdout=f"{json.dumps(row)}\n{json.dumps(row)}\n")
        self.assertEqual(self_agreement.read_regrades(duplicate, RENDERED, fixture.RUN), Problem(
            "self-agreement regrades row is invalid", record.reader_logs_fix(RENDERED),
        ))


class Imports(unittest.TestCase):
    def test_reading_imports_only_its_grading_and_record_dependencies(self) -> None:
        names = imports(ast.parse(inspect.getsource(self_agreement)))
        nonstandard = {name for name in names if name.partition(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(nonstandard, {
            "gideon.evaluation.kept_answers",
            "gideon.evaluation.panel_record",
            "gideon.evaluation.record",
            "gideon.evaluation.sampling",
            "gideon.host.report.Problem",
            "gideon.host.sysio.Host",
            "gideon.host.sysio.PathLike",
            "gideon.host.worker.bind",
        })
