"""The claims disagreement definition and content-free record transport."""

import ast
import json
import re
import subprocess
import unittest
from dataclasses import asdict, replace
from datetime import date, timedelta, timezone
from hashlib import sha256
from math import sqrt
from pathlib import Path
from unittest.mock import patch

from test_evaluation_panel_record import RECORDED, RUN, SITTING_ID, STARTED, VERSION
from test_evaluation_record import PSQL, READER_PSQL, RENDERED, FakeHost, read_psql_set

from gideon.evaluation import panel_claims, panel_record, span_grounding
from gideon.evaluation.kept_answers import pin
from gideon.host.render.ci import CI_STACK
from gideon.host.report import Problem

PACKET = sha256(b"Fictitious claims packet for the moon court").hexdigest()
PRIVATE = "FICTITIOUS claim, passage, answer, and reason sentinel"
SLICE = "research-qa-synthesis"


def _sitting() -> panel_claims.Sitting:
    return panel_claims.Sitting(
        sitting=SITTING_ID, kind=panel_record.SITTING, sat_on=date(2026, 12, 9), packet_digest=PACKET,
        run_id=RUN, run_started_at=STARTED, product_version=VERSION, stack=CI_STACK, reader="CHU-attorney-1",
        support_prompt=span_grounding.PROMPT_ID, verdicts=(
            panel_claims.ClaimVerdict(1, "fictional-moon-case", 2, 4, panel_record.RANDOM,
                                      span_grounding.UNSUPPORTED, span_grounding.SUPPORTED),
            panel_claims.ClaimVerdict(2, "fictional moon's \\court", 1, 2, panel_record.FAILURE_ENRICHED,
                                      span_grounding.UNSUPPORTED, span_grounding.UNSUPPORTED),
        ), at=RECORDED,
    )


def _sitting_row(sitting: panel_claims.Sitting) -> dict[str, object]:
    assert sitting.at is not None
    return {
        **asdict(sitting), "at": sitting.at.isoformat(), "sat_on": sitting.sat_on.isoformat(),
        "run_started_at": sitting.run_started_at.astimezone(timezone(timedelta(hours=-6))).isoformat(),
    }


class Disagreement(unittest.TestCase):
    def test_each_pair_uses_reader_rows_and_judge_columns(self) -> None:
        self.assertEqual(panel_claims.VERDICT_ORDER, (span_grounding.SUPPORTED, span_grounding.UNSUPPORTED))
        base = _sitting().verdicts[0]
        z_squared = panel_record.WILSON_Z ** 2
        for reader, reader_word in enumerate(panel_claims.VERDICT_ORDER):
            for judge, judge_word in enumerate(panel_claims.VERDICT_ORDER):
                with self.subTest(reader=reader_word, judge=judge_word):
                    verdict = replace(base, reader_verdict=reader_word, judge_verdict=judge_word)
                    figures = panel_claims.part_figures((verdict,))
                    random = figures[panel_record.RANDOM]
                    disagrees = int(reader != judge)
                    self.assertEqual((random.items, random.disagreements, random.share), (1, disagrees, disagrees))
                    self.assertEqual(random.table, (
                        (int(reader == 0 and judge == 0), int(reader == 0 and judge == 1)),
                        (int(reader == 1 and judge == 0), int(reader == 1 and judge == 1)),
                    ))
                    assert random.interval is not None
                    low, high = random.interval
                    self.assertAlmostEqual(low, 1 / (1 + z_squared) if disagrees else 0)
                    self.assertAlmostEqual(high, 1 if disagrees else z_squared / (1 + z_squared))
                    enriched = figures[panel_record.FAILURE_ENRICHED]
                    self.assertEqual(enriched, panel_claims.PartFigures(0, 0, ((0, 0), (0, 0)), None))
                    self.assertIsNone(enriched.share)

    def test_only_the_random_share_has_a_wilson_interval(self) -> None:
        random, enriched = _sitting().verdicts
        agreement = replace(random, ordinal=3, reader_verdict=random.judge_verdict)
        enriched_disagreement = replace(enriched, ordinal=4, reader_verdict=span_grounding.SUPPORTED)
        figures = panel_claims.part_figures(iter((random, enriched, agreement, enriched_disagreement)))
        random_figures, enriched_figures = figures[panel_record.RANDOM], figures[panel_record.FAILURE_ENRICHED]
        self.assertEqual(random_figures.table, ((1, 0), (1, 0)))
        self.assertEqual((random_figures.items, random_figures.disagreements, random_figures.share), (2, 1, 0.5))
        assert random_figures.interval is not None
        margin = panel_record.WILSON_Z / (2 * sqrt(2 + panel_record.WILSON_Z ** 2))
        self.assertAlmostEqual(random_figures.interval[0], 0.5 - margin)
        self.assertAlmostEqual(random_figures.interval[1], 0.5 + margin)
        self.assertEqual(enriched_figures, panel_claims.PartFigures(2, 1, ((0, 1), (0, 1)), None))
        self.assertEqual(enriched_figures.share, 0.5)
        empty = panel_claims.part_figures((enriched,))[panel_record.RANDOM]
        self.assertEqual(empty, panel_claims.PartFigures(0, 0, ((0, 0), (0, 0)), None))
        self.assertIsNone(empty.share)


class Reads(unittest.TestCase):
    def _statement(self, host: FakeHost, key: str) -> str:
        [(argv, sql)] = host.calls
        self.assertEqual(argv, READER_PSQL)
        self.assertNotIn(key, " ".join(argv))
        assert sql is not None
        binding, statement = sql.split("\n", 1)
        self.assertEqual(json.loads(read_psql_set(binding, "v_ids")), [key])
        self.assertNotIn(key, statement)
        self.assertNotRegex(statement, r"\b(?:judge|question|claim_text|answer|passage|reason|detail)\b|\bSELECT\s+\*|\bresult\.\*")
        return statement

    def test_run_read_projects_only_identity_pin_problem_flag_and_support(self) -> None:
        kept_pin = pin(b"Fictitious kept claims.\n")
        reading = span_grounding.Reading((
            span_grounding.ClaimOutcome(2, (1,), ("fictional-chunk",), span_grounding.SUPPORTED),
        ), unread=1, citation_only=0)
        rows = (
            span_grounding.Row("fictional-case", 1, False, reading),
            span_grounding.Row("fictional-case", 2, True, None),
            span_grounding.Row("fictional-case", 3, True, reading),
        )
        wire_rows = [
            {"case_id": row.case_id, "repeat": row.repeat, "problem": row.problem,
             "support": span_grounding.row_mapping(row.support) if row.support is not None else None}
            for row in rows
        ]
        run = {
            "run_id": RUN, "slice": SLICE, "stack": CI_STACK, "product_version": VERSION,
            "started_at": STARTED.astimezone(timezone(timedelta(hours=-6))).isoformat(),
            "kept_lines": kept_pin.lines, "kept_sha256": kept_pin.sha256,
            "rows": wire_rows,
        }
        host = FakeHost(stdout=json.dumps(run))
        self.assertEqual(panel_claims.read_run_support(host, RENDERED, RUN.upper()),
                         panel_claims.RunSupport(SLICE, CI_STACK, VERSION, STARTED, kept_pin, rows))
        statement = self._statement(host, RUN)
        self.assertIn("FROM public.eval_runs", statement)
        self.assertIn("run.run_id, run.slice, run.stack, run.product_version, run.started_at", statement)
        self.assertIn("run.kept_lines, run.kept_sha256", statement)
        self.assertIn("FROM public.eval_results AS result", statement)
        self.assertIn("result.run_id = run.run_id AND result.run_started_at = run.started_at", statement)
        self.assertEqual(re.findall(r"'([^']+)', result\.", statement), ["case_id", "repeat", "problem", "support"])
        self.assertEqual(re.findall(r"result\.metrics[^,\n]*", statement), ["result.metrics ? 'problem'"])
        self.assertEqual(len(re.findall(r"\bmetrics\b", statement)), 1)

        for row, detail in (
            (run | {"kept_sha256": None}, "row is invalid"),
            (run | {"rows": [
                wire_rows[0] | {"support": {"claim": PRIVATE}},
                wire_rows[1],
                wire_rows[2] | {"support": {"passage": PRIVATE}},
            ]}, "unreadable support documents (2)"),
        ):
            with self.subTest(detail=detail):
                failed = FakeHost(stdout=json.dumps(row))
                result = panel_claims.read_run_support(failed, RENDERED, RUN)
                assert isinstance(result, Problem)
                self.assertIn(detail, result.problem)
                self.assertTrue(result.fix)
                self.assertNotIn(PRIVATE, repr(result))
                self._statement(failed, RUN)

    def test_sitting_read_projects_ordered_verdicts_and_preserves_rehearsal_kind(self) -> None:
        for kind in (panel_record.SITTING, panel_record.REHEARSAL):
            with self.subTest(kind=kind):
                sitting = replace(_sitting(), kind=kind)
                host = FakeHost(stdout=json.dumps(_sitting_row(sitting)))
                result = panel_claims.read_sitting(host, RENDERED, PACKET)
                self.assertEqual(result, sitting)
                statement = self._statement(host, PACKET)
                self.assertIn("FROM public.panel_claims", statement)
                self.assertIn("WHERE packet_digest IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))", statement)
                self.assertIn("ORDER BY ordinal", statement)
                self.assertNotRegex(statement, r"\b(?:metrics|eval_results)\b")
                self.assertCountEqual(re.findall(r"'([a-z_]+)',\s+\w+", statement), asdict(sitting.verdicts[0]).keys())
                assert isinstance(result, panel_claims.Sitting)
                figures = panel_claims.part_figures(result.verdicts)
                self.assertEqual(figures[panel_record.RANDOM].share, 1)
                self.assertEqual(figures[panel_record.FAILURE_ENRICHED].share, 0)

    def test_read_refusals_do_not_expose_values_or_retry(self) -> None:
        absent = FakeHost()
        self.assertIsNone(panel_claims.read_run_support(absent, RENDERED, RUN))
        self.assertIsNone(panel_claims.read_sitting(absent, RENDERED, PACKET))
        for read, key in ((panel_claims.read_run_support, RUN), (panel_claims.read_sitting, PACKET)):
            with self.subTest(read=read.__name__):
                problem = read(absent, RENDERED, PRIVATE)
                self.assertIsInstance(problem, Problem)
                self.assertNotIn(PRIVATE, repr(problem))
                self.assertEqual(len(absent.calls), 2)
                failed = FakeHost(rc=5, stdout=PRIVATE)
                problem = read(failed, RENDERED, key)
                assert isinstance(problem, Problem)
                self.assertIn("exit 5", problem.problem)
                self.assertIn("logs", problem.fix)
                self.assertNotIn(PRIVATE, repr(problem))
                self._statement(failed, key)

    def test_sitting_read_refuses_an_invalid_row(self) -> None:
        sitting = _sitting()
        verdict, *remaining = sitting.verdicts
        for invalid in (
            replace(sitting, kind=panel_record.SECOND_READER),
            replace(sitting, verdicts=()),
            replace(sitting, verdicts=(replace(verdict, claim=0), *remaining)),
            replace(sitting, verdicts=(replace(verdict, reader_verdict=PRIVATE), *remaining)),
            replace(sitting, verdicts=(replace(verdict, judge_verdict=PRIVATE), *remaining)),
        ):
            host = FakeHost(stdout=json.dumps(_sitting_row(invalid)))
            result = panel_claims.read_sitting(host, RENDERED, PACKET)
            assert isinstance(result, Problem)
            self.assertIn("row is invalid", result.problem)
            self.assertNotIn(PRIVATE, repr(result))


class Writes(unittest.TestCase):
    def test_both_kinds_bind_every_verdict_in_one_partitioned_transaction(self) -> None:
        for kind in (panel_record.SITTING, panel_record.REHEARSAL):
            with self.subTest(kind=kind):
                sitting = replace(_sitting(), kind=kind)
                host = FakeHost(stdout=PRIVATE)
                self.assertIsNone(panel_claims.write_sitting(host, RENDERED, replace(sitting, verdicts=sitting.verdicts[::-1])))
                [(argv, sql)] = host.calls
                self.assertEqual(argv, PSQL)
                self.assertNotIn(sitting.packet_digest, " ".join(argv))
                assert sql is not None
                ensure = "SELECT public.panel_claims_ensure_partition(:'run_started_at'::timestamptz);"
                insert = "INSERT INTO public.panel_claims ("
                self.assertEqual(re.findall(r"^SELECT .+;$", sql, re.M), [ensure])
                self.assertLess(sql.index(ensure), sql.index(insert))

                values: dict[str, str] = {}
                bound_rows: list[dict[str, str]] = []
                for line in sql.splitlines():
                    if line.startswith("\\set "):
                        name = line.split(" ", 2)[1]
                        values[name] = read_psql_set(line, name)
                    if line == insert:
                        bound_rows.append(values.copy())
                expected = _sitting_row(sitting)
                expected["run_started_at"] = sitting.run_started_at.isoformat()
                del expected["at"], expected["verdicts"]
                self.assertEqual(bound_rows, [
                    {key: str(value) for key, value in {**expected, **asdict(verdict)}.items()}
                    for verdict in sitting.verdicts
                ])
                for statement in sql.split(insert)[1:]:
                    columns, _, placeholders = statement.partition(") VALUES (")
                    names = [column.strip() for column in columns.split(",")]
                    self.assertCountEqual(names, bound_rows[0].keys())
                    self.assertEqual(re.findall(r":'([a-z_]+)'", placeholders.split(");", 1)[0]), names)
                    self.assertNotIn("at", names)
                self.assertNotRegex(sql, r"\b(?:BEGIN|COMMIT|ON CONFLICT|RETURNING|UPDATE|DELETE)\b")
                self.assertNotIn(PRIVATE, sql)

    def test_writer_refuses_empty_naive_unknown_kind_and_invalid_verdicts(self) -> None:
        sitting = _sitting()
        verdict, *remaining = sitting.verdicts
        for invalid, problem, fix in (
            (replace(sitting, verdicts=()), "requires verdicts and a run start with a time zone", "completed verdicts file"),
            (replace(sitting, run_started_at=STARTED.replace(tzinfo=None)), "requires verdicts and a run start with a time zone",
             "recorded run start"),
            (replace(sitting, kind=panel_record.SECOND_READER), "kind is invalid", "original manifest"),
            (replace(sitting, kind=PRIVATE), "kind is invalid", "original manifest"),
            (replace(sitting, verdicts=(replace(verdict, reader_verdict=PRIVATE), *remaining)), "requires valid reader and judge verdicts",
             "matching packet manifest"),
            (replace(sitting, verdicts=(replace(verdict, judge_verdict=PRIVATE), *remaining)), "requires valid reader and judge verdicts",
             "matching packet manifest"),
        ):
            with self.subTest(problem=problem):
                self._assert_refused(invalid, problem, fix)

    def test_writer_refuses_line_controls_in_metadata_and_item_values(self) -> None:
        sitting = _sitting()
        verdict, *remaining = sitting.verdicts
        for control in "\r\n\x00":
            value = PRIVATE + control
            for name, invalid_sitting in (
                ("sitting", replace(sitting, sitting=value)),
                ("packet_digest", replace(sitting, packet_digest=value)),
                ("run_id", replace(sitting, run_id=value)),
                ("product_version", replace(sitting, product_version=value)),
                ("stack", replace(sitting, stack=value)),
                ("reader", replace(sitting, reader=value)),
                ("support_prompt", replace(sitting, support_prompt=value)),
            ):
                with self.subTest(metadata=name, control=control):
                    self._assert_refused(invalid_sitting, "CR, LF, or NUL", "Correct the packet identifiers")
            for name, invalid in (("case_id", replace(verdict, case_id=value)), ("part", replace(verdict, part=value))):
                with self.subTest(item=name, control=control):
                    self._assert_refused(replace(sitting, verdicts=(invalid, *remaining)),
                                         "CR, LF, or NUL", "Correct the packet identifiers")

    def _assert_refused(self, sitting: panel_claims.Sitting, problem: str, fix: str) -> None:
        host = FakeHost()
        result = panel_claims.write_sitting(host, RENDERED, sitting)
        assert isinstance(result, Problem)
        self.assertIn(problem, result.problem)
        self.assertIn(fix, result.fix)
        self.assertNotIn(PRIVATE, repr(result))
        self.assertEqual(host.calls, [])

    def test_writer_refuses_failed_or_unavailable_psql_without_a_retry(self) -> None:
        host = FakeHost(rc=3, stdout=PRIVATE)
        result = panel_claims.write_sitting(host, RENDERED, _sitting())
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, "claims write failed (exit 3)")
        self.assertIn("logs", result.fix)
        self.assertNotIn(PRIVATE, repr(result))
        self.assertNotIn("diagnostic with row values", repr(result))
        self.assertEqual(len(host.calls), 1)
        with patch.object(host, "run", side_effect=subprocess.SubprocessError(PRIVATE)) as run:
            result = panel_claims.write_sitting(host, RENDERED, _sitting())
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, "claims write could not run")
        self.assertIn("logs", result.fix)
        self.assertNotIn(PRIVATE, repr(result))
        run.assert_called_once()


class Imports(unittest.TestCase):
    def test_claims_record_has_no_kit_imports(self) -> None:
        assert panel_claims.__file__ is not None
        tree = ast.parse(Path(panel_claims.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                self.assertNotEqual(module.partition(".")[0], "tools")
