"""Passage facts and refusals through the metrics-role record reader.

Among the cases: a blank recorded caption read as absent; the upload builders'
``heading``, ``body``, ``table``, and ``caption`` admitted by the turn-row and
displayed-chunk reads, the admitted words held equal to the turn log's; the
displayed-chunk read's opinion facts and case membership; the listed-cluster and
cluster-state reads; the first-text read's batches and refusals.
"""

import json
import subprocess
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from unittest.mock import patch

from test_evaluation_record import read_psql_set
from test_turns_door import FakeHost

from gideon.evaluation import (
    answer_gates,
    answer_record,
    pool_coordinates,
    record,
    report_readings,
)
from gideon.evaluation.results import RunContext
from gideon.host import stack
from gideon.host.report import Problem
from gideon.turn import citation

PRODUCTION = Path("/fictitious/production-rendered")
SIBLING = Path("/fictitious/sibling-rendered")
SENTINEL = "Fictitious confidential record diagnostic"


def completed(*rows: object, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(("fixture",), returncode, "\n".join(map(json.dumps, rows)), SENTINEL)


def turn_row_payload(row: answer_record.TurnRow) -> dict[str, object]:
    counts = asdict(row.report or answer_gates.ReportCounts(0, 0, 0, 0, 0))
    present = row.report is not None
    return {
        "outcome": row.outcome, "report_is_null": not present,
        **(counts if present else dict.fromkeys(counts)),
        "sections": dict(row.sections or {}) if present else None,
        "displayed_hits": [asdict(hit) for hit in row.displayed_hits] if present else None,
    }


class PollClock:
    """Advance a monotonic clock only when the reader waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class PassageRead(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.context = RunContext(
            self.host, SIBLING, PRODUCTION, served_model_name=None,
            judge_prompt_id=None, repeats=1, progress=lambda _: None,
        )
        self.chunk_id = "a" * 64
        self.second_id = "b" * 64
        self.caption = "Fictitious reserved opinion caption"
        opinion = answer_gates.OpinionFacts(("812 Fict. 51", "59 Example 711"), "No. Fiction-31", self.caption)
        first_page = answer_gates.PageRow("51", 0, 80, "fictitious")
        next_page = answer_gates.PageRow("52", 80, 140, "fictitious")
        self.facts = answer_gates.ChunkFacts("c" * 64, "1000.0.7", 25, 90, "d" * 64, opinion, (first_page, next_page))
        self.opinion = {
            "reporter_cites": list(opinion.reporter_cites), "docket": opinion.docket, "caption": opinion.caption,
            "cluster_id": 91, "siblings": [],
        }
        self.chunk = {"chunk_id": self.chunk_id, **asdict(self.facts), "opinion": self.opinion}
        self.sibling_facts = answer_gates.CaseSibling(92, ("812 Fict. 51",), "Fictitious reported caption", "published", 1000)
        self.sibling = asdict(self.sibling_facts)
        self.page = asdict(first_page)
        self.next_page = asdict(next_page)

    def test_both_reads_compare_docket_digits_with_the_migration_expression(self) -> None:
        migration = Path(__file__).resolve().parents[1] / "migrations/0103_opinions_case_digits_index.sql"
        expression = migration.read_text(encoding="utf-8").split("(court, decided_date, ")[1].removesuffix(");\n")
        comparison = expression.replace("docket", "s.docket") + " = " + expression.replace("docket", "o.docket")
        for statement in (answer_record._PASSAGES_SQL, answer_record._DISPLAYED_CHUNKS_SQL):
            self.assertIn(comparison, " ".join(statement.split()))

    def test_one_production_read_binds_distinct_chunk_ids_and_projects_only_citation_facts(self) -> None:
        second = replace(self.facts, char_start=90, char_end=110, pages=self.facts.pages[1:])
        ids = (self.second_id, self.chunk_id, self.second_id)
        output = completed(self.chunk, {"chunk_id": self.second_id, **asdict(second), "opinion": self.opinion})
        with patch.object(self.host, "run", return_value=output) as run:
            result = answer_record.read_passages(ids, self.context)

        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv, record.reader_argv(PRODUCTION))
        self.assertEqual(argv[argv.index("-U") + 1], record.METRICS_ROLE)
        binding, sql = run.call_args.kwargs["input"].split("\n", 1)
        self.assertEqual(json.loads(read_psql_set(binding, "v_ids")), sorted(set(ids)))
        for chunk_id in ids:
            self.assertNotIn(chunk_id, repr(argv))
            self.assertNotIn(chunk_id, sql)
        self.assertEqual(sql.count("SELECT row_to_json("), 1)
        self.assertIn(answer_record._SIBLINGS_SQL, sql)
        query = " ".join(sql.split())
        for fragment in (
            "SELECT c.chunk_id, c.doc_id, c.pipeline, c.char_start, c.char_end, c.content_hash,",
            "json_build_object( 'reporter_cites', o.reporter_cites, 'docket', o.docket, 'caption', o.case_name, "
            "'cluster_id', o.cluster_id, 'siblings', COALESCE(",
            "json_build_object( 'cluster_id', s.cluster_id, 'reporter_cites', s.reporter_cites, "
            "'caption', s.case_name, 'precedential', s.precedential, 'family_names', s.caption_family_names, "
            "'length', (SELECT max(sc.char_end) FROM public.chunks AS sc "
            "WHERE sc.doc_id = s.doc_id AND sc.pipeline = c.pipeline)))",
            "FROM public.documents AS d JOIN public.opinions AS s "
            "ON s.court = o.court AND s.decided_date = o.decided_date",
            "JOIN public.documents AS sd ON sd.doc_id = s.doc_id AND sd.source = d.source "
            "AND sd.source_snapshot = d.source_snapshot AND sd.status = 'ready'",
            "WHERE d.doc_id = o.doc_id AND o.docket ~ '[0-9]' "
            "AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE",
            "AND NOT s.decided_date_is_approximate AND s.decided_date_contradicted IS NOT TRUE), '[]'::json)",
            "FROM public.opinions AS o WHERE o.doc_id = c.doc_id",
            "json_build_object('label', a.label, 'char_start', a.char_start, "
            "'char_end', a.char_end, 'scheme', a.attrs ->> 'scheme')",
            "FROM public.anchors AS a WHERE a.doc_id = c.doc_id AND a.pipeline = c.pipeline",
            "a.kind = 'reporter_page' AND a.char_start < c.char_end AND c.char_start < a.char_end",
            "FROM public.chunks AS c WHERE c.chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))",
        ):
            self.assertIn(fragment, query)
        for field in ("*", "canonical_text", "turn_log"):
            self.assertNotIn(field, sql)

        self.assertEqual(result, {self.chunk_id: self.facts, self.second_id: second})
        self.assertNotIn(self.caption, repr(result))

    def test_missing_opinion_remains_distinct_from_an_opinion_without_references(self) -> None:
        missing = {**self.chunk, "opinion": None, "pages": []}
        present = {
            **missing, "chunk_id": self.second_id,
            "opinion": {**self.opinion, "reporter_cites": [], "docket": None, "caption": None},
        }
        absent_id = "e" * 64
        with patch.object(self.host, "run", return_value=completed(missing, present)):
            result = answer_record.read_passages((self.chunk_id, self.second_id, absent_id), self.context)
        assert isinstance(result, dict)
        self.assertIsNone(result[self.chunk_id].opinion)
        self.assertEqual(result[self.chunk_id].pages, ())
        self.assertEqual(result[self.second_id].opinion, answer_gates.OpinionFacts((), None))
        self.assertNotIn(absent_id, result)

    def test_a_valid_sibling_adds_case_facts_without_replacing_the_opinions_facts(self) -> None:
        cites = ["2099 WL 37"]
        own = {
            "cluster_id": self.opinion["cluster_id"], "reporter_cites": cites, "caption": self.caption,
            "precedential": "unpublished", "length": 800, "family_names": None,
        }
        row = {**self.chunk, "opinion": {**self.opinion, "reporter_cites": cites, "siblings": [own, self.sibling]}}
        with patch.object(self.host, "run", return_value=completed(row)):
            result = answer_record.read_passages((self.chunk_id,), self.context)

        assert isinstance(result, dict)
        opinion = result[self.chunk_id].opinion
        original = self.facts.opinion
        assert original is not None and self.sibling_facts.caption is not None
        self.assertEqual(opinion, replace(
            original, reporter_cites=tuple(cites), case_cites=self.sibling_facts.reporter_cites,
            case_caption=self.sibling_facts.caption, rendered_elsewhere=True,
        ))
        for text in (self.caption, self.sibling_facts.caption, *cites, *self.sibling_facts.reporter_cites):
            self.assertNotIn(text, repr(result))

    def test_rendered_facts_follow_a_cited_or_uncited_document_in_another_cluster(self) -> None:
        original = self.facts.opinion
        assert original is not None
        for own_cites, rendered_cites in (
            (original.reporter_cites, ("999 U.S. 901", original.reporter_cites[0])),
            ((), ()),
        ):
            with self.subTest(own_cites=own_cites):
                own = answer_gates.CaseSibling(91, own_cites, original.caption, "published", 800)
                lower = replace(self.sibling_facts, cluster_id=90, reporter_cites=rendered_cites)
                rows = [{**asdict(row), "reporter_cites": list(row.reporter_cites)} for row in (own, lower)]
                actual = answer_record._opinion_row({**self.opinion, "reporter_cites": list(own_cites), "siblings": rows})
                self.assertEqual(actual, replace(
                    original, reporter_cites=own_cites, rendered_elsewhere=True,
                    case_cites=rendered_cites, case_caption=lower.caption,
                ))
                self.assertEqual(answer_record._opinion_row({
                    **self.opinion, "cluster_id": lower.cluster_id, "caption": lower.caption,
                    "reporter_cites": list(rendered_cites), "siblings": rows,
                }), answer_gates.OpinionFacts(rendered_cites, original.docket, lower.caption))

    def test_empty_and_blank_captions_are_read_as_absent(self) -> None:
        opinion = self.facts.opinion
        assert opinion is not None
        expected = replace(self.facts, opinion=replace(opinion, caption=None))
        for caption in ("", " \t\n"):
            row = {**self.chunk, "opinion": {**self.opinion, "caption": caption}}
            with self.subTest(caption=caption), patch.object(self.host, "run", return_value=completed(row)):
                self.assertEqual(answer_record.read_passages((self.chunk_id,), self.context), {self.chunk_id: expected})

    def test_empty_passages_skip_the_record(self) -> None:
        with patch.object(self.host, "run") as run:
            self.assertEqual(answer_record.read_passages((), self.context), {})
        run.assert_not_called()

    def assert_problem(self, result: object, detail: str) -> None:
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, detail)
        self.assertIn(stack.logs_fix(PRODUCTION, record.POSTGRES_SERVICE), result.fix)
        self.assertNotIn(SENTINEL, repr(result))

    def test_malformed_unrequested_and_duplicate_rows_are_refused(self) -> None:
        row = self.chunk
        cases = {
            "invalid json": subprocess.CompletedProcess(("fixture",), 0, SENTINEL, ""),
            "array row": completed([row]),
            "missing field": completed({key: value for key, value in row.items() if key != "opinion"}),
            "extra field": completed({**row, "extra": SENTINEL}),
            "unrequested": completed({**row, "chunk_id": self.second_id}),
            "duplicate": completed(row, row),
            "chunk id": completed({**row, "chunk_id": True}),
            "document id": completed({**row, "doc_id": SENTINEL}),
            "pipeline": completed({**row, "pipeline": SENTINEL}),
            "hash": completed({**row, "content_hash": SENTINEL}),
            "boolean offset": completed({**row, "char_start": True}),
            "negative offset": completed({**row, "char_start": -1}),
            "chunk span": completed({**row, "char_end": row["char_start"]}),
            "opinion shape": completed({**row, "opinion": []}),
            **{
                f"missing opinion {field}": completed({
                    **row, "opinion": {key: value for key, value in self.opinion.items() if key != field},
                })
                for field in self.opinion
            },
            "extra opinion field": completed({**row, "opinion": {**self.opinion, "extra": SENTINEL}}),
            "caption type": completed({**row, "opinion": {**self.opinion, "caption": [SENTINEL]}}),
            "cluster id type": completed({**row, "opinion": {**self.opinion, "cluster_id": True}}),
            "docket type": completed({**row, "opinion": {**self.opinion, "docket": True}}),
            "cites type": completed({**row, "opinion": {**self.opinion, "reporter_cites": SENTINEL}}),
            "cite type": completed({**row, "opinion": {**self.opinion, "reporter_cites": [None]}}),
            "empty cite": completed({**row, "opinion": {**self.opinion, "reporter_cites": [""]}}),
            "pages type": completed({**row, "pages": None}),
            "missing scheme": completed({**row, "pages": [{key: value for key, value in self.page.items() if key != "scheme"}]}),
            "scheme type": completed({**row, "pages": [{**self.page, "scheme": True}]}),
            "label type": completed({**row, "pages": [{**self.page, "label": 51}]}),
            "page span": completed({**row, "pages": [{**self.page, "char_end": self.page["char_start"]}]}),
            "touching left": completed({**row, "pages": [{**self.page, "char_end": row["char_start"]}]}),
            "touching right": completed({**row, "pages": [{**self.next_page, "char_start": row["char_end"]}]}),
            "repeat page": completed({**row, "pages": [self.page, self.page]}),
        }
        for label, output in cases.items():
            with self.subTest(label=label), patch.object(self.host, "run", return_value=output) as run:
                self.assert_problem(answer_record.read_passages((self.chunk_id,), self.context), "answer passage row is invalid")
                run.assert_called_once()

    def test_invalid_siblings_refuse_even_alongside_a_valid_candidate(self) -> None:
        sibling = self.sibling
        fields = {
            "cluster_id": (None, True, 0, 2**63),
            "reporter_cites": (None, [None], [" \t"], SENTINEL),
            "caption": (False, [SENTINEL]),
            "precedential": (None, " ", SENTINEL),
            "length": (0, -1, True, "1000", 1.0),
            "family_names": ([], [None, None], [" ", None], ["Beacon"], SENTINEL),
        }
        cases: tuple[object, ...] = (
            None, {}, [sibling, None], [sibling, {**sibling, "extra": SENTINEL}],
            *([sibling, {key: value for key, value in sibling.items() if key != field}] for field in fields),
            *([sibling, {**sibling, field: value}] for field, invalid in fields.items() for value in invalid),
        )
        for siblings in cases:
            with self.subTest(siblings=siblings):
                opinion = {**self.opinion, "reporter_cites": [], "siblings": siblings}
                output = completed({**self.chunk, "opinion": opinion})
                with patch.object(self.host, "run", return_value=output):
                    self.assert_problem(answer_record.read_passages((self.chunk_id,), self.context), "answer passage row is invalid")

    def test_failed_or_unavailable_command_returns_one_content_free_problem(self) -> None:
        exit_code = 23
        with patch.object(self.host, "run", return_value=completed(self.chunk, returncode=exit_code)) as run:
            result = answer_record.read_passages((self.chunk_id,), self.context)
        run.assert_called_once()
        self.assert_problem(result, f"answer passage read failed (exit {exit_code})")

        with patch.object(self.host, "run", side_effect=FileNotFoundError(SENTINEL)) as run:
            result = answer_record.read_passages((self.chunk_id,), self.context)
        run.assert_called_once()
        self.assert_problem(result, "answer passage read could not run")

class TurnRead(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.clock = PollClock()
        self.started = datetime(2097, 4, 3, 2, 1, tzinfo=UTC)
        self.context = RunContext(
            self.host, SIBLING, PRODUCTION, served_model_name=None,
            judge_prompt_id=None, repeats=1, progress=lambda _: None, started=self.started,
        )
        self.message_id = "fictitious-turn-id"
        self.counts = answer_gates.ReportCounts(3, 1, 2, 0, 1)
        self.hit = report_readings.DisplayedHit(2, "fictitious-chunk")
        self.expected = answer_record.TurnRow("complete", self.counts, {"dissent": 1, "majority": 3}, (self.hit,))
        self.row = turn_row_payload(self.expected)

    def read(self) -> answer_record.TurnRow | Problem | None:
        return answer_record.read_turn(self.message_id, self.context, wait=self.clock.wait, monotonic=self.clock.monotonic)

    def test_turn_read_uses_sibling_role_bound_id_and_start_and_projects_counts(self) -> None:
        with patch.object(self.host, "run", return_value=completed(self.row)) as run:
            self.assertEqual(self.read(), self.expected)
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv, record.reader_argv(SIBLING))
        self.assertEqual(argv[argv.index("-U") + 1], record.METRICS_ROLE)
        message, started, sql = run.call_args.kwargs["input"].split("\n", 2)
        self.assertEqual(read_psql_set(message, "v_message_id"), self.message_id)
        self.assertEqual(read_psql_set(started, "v_started"), self.started.isoformat())
        self.assertNotIn(self.message_id, repr(argv))
        self.assertNotIn(self.message_id, sql)
        self.assertNotIn(self.started.isoformat(), sql)
        query = " ".join(sql.split())
        self.assertIn("FROM public.turn_log WHERE message_id = :'v_message_id' AND source = 'eval'", query)
        self.assertIn("AND at >= :'v_started'::timestamptz", query)
        self.assertIn("gate_report IS NULL AS report_is_null", query)
        self.assertIn(
            """CASE WHEN gate_report IS NOT NULL THEN COALESCE(gate_report #> '{hold,paraphrase_pincite}', '"off"'::jsonb) END AS arm""",
            query,
        )
        self.assertIn("""CASE WHEN arm IN ('"off"'::jsonb, '"on"'::jsonb) THEN arm END AS paraphrase_pincite""", query)
        self.assertIn("jsonb_typeof(gate_report -> 'citations') = 'object'", query)
        self.assertIn("citations -> 'full' AS full_count", query)
        self.assertIn("citations -> 'short' AS short_count", query)
        self.assertIn("citations -> 'unpinciteable_lines' AS unpinciteable_count", query)
        self.assertIn("citations -> 'sections' AS sections", query)
        self.assertIn("citations -> 'pincite_hits' AS pincite_hits", query)
        self.assertIn("jsonb_typeof(sections) = 'object'", query)
        self.assertIn("jsonb_typeof(pincite_hits) = 'array'", query)
        self.assertIn("jsonb_build_object('number', hit -> 'number', 'chunk_id', hit -> 'chunk_id')", query)
        self.assertIn("jsonb_array_elements(pincite_hits)", query)
        for state in ("pinned", "ranged"):
            self.assertIn(
                "CASE WHEN jsonb_typeof(citations -> 'pincites') = 'object' "
                f"THEN COALESCE(citations #> '{{pincites,{state}}}', '0'::jsonb) END AS {state}_count", query,
            )
        for basis in ("span", "passage"):
            self.assertIn(
                "CASE WHEN jsonb_typeof(citations -> 'pincite_basis') = 'object' "
                f"THEN COALESCE(citations #> '{{pincite_basis,{basis}}}', '0'::jsonb) END AS {basis}_count", query,
            )
            self.assertIn(f"CASE WHEN jsonb_typeof({basis}_count) = 'number' THEN {basis}_count END AS {basis}", query)
        self.assertEqual(query.count("SELECT row_to_json("), 1)
        for field in ("*", "chat_id", "provenance", "timings_ms", "AS gate_report", "entries", "hit -> 'pincites'"):
            self.assertNotIn(field, sql)

    def test_turn_read_keeps_the_projected_arm_and_basis_counts(self) -> None:
        for arm in ("off", "on"):
            row = {**self.row, "paraphrase_pincite": arm, "span": 1, "passage": 3}
            with self.subTest(arm=arm), patch.object(self.host, "run", return_value=completed(row)):
                report = replace(self.counts, paraphrase_pincite=arm, span=1, passage=3)
                self.assertEqual(self.read(), replace(self.expected, report=report))

    def test_later_row_is_read_with_each_read_keeping_the_whole_bound(self) -> None:
        with patch.object(self.host, "run", side_effect=[completed(), completed(self.row)]) as run:
            self.assertEqual(self.read(), self.expected)
        self.assertEqual(self.clock.waits, [answer_record.POLL_SECONDS])
        first, second = run.call_args_list
        self.assertEqual(first.kwargs["input"], second.kwargs["input"])
        self.assertAlmostEqual(first.kwargs["timeout"], answer_record.WAIT_SECONDS)
        self.assertAlmostEqual(second.kwargs["timeout"], answer_record.WAIT_SECONDS)

    def test_missing_row_stops_at_the_wait_bound(self) -> None:
        with patch.object(self.host, "run", return_value=completed()) as run:
            self.assertIsNone(self.read())
        self.assertAlmostEqual(sum(self.clock.waits), answer_record.WAIT_SECONDS)
        self.assertEqual(run.call_count, ceil(answer_record.WAIT_SECONDS / answer_record.POLL_SECONDS))

    def test_null_report_and_empty_pincites_are_distinct(self) -> None:
        absent = answer_record.TurnRow("tripped", None)
        no_report = turn_row_payload(absent)
        no_pincites = {**self.row, "pinned": 0, "ranged": 0}
        for row, expected in (
            (no_report, absent),
            (no_pincites, replace(self.expected, report=replace(self.counts, pinned=0))),
        ):
            with self.subTest(row=row), patch.object(self.host, "run", return_value=completed(row)) as run:
                self.assertEqual(self.read(), expected)
                run.assert_called_once()
        self.assertEqual(self.clock.waits, [])

    def test_turn_rows_refuse_malformed_sections_and_displayed_hits(self) -> None:
        hit = asdict(self.hit)
        bad_sections: tuple[object, ...] = (
            None, [], SENTINEL, {"dissent": -1}, {"dissent": True}, {"dissent": 1.5},
            {"dissent": "1"}, {"dissent": None}, {SENTINEL: 1},
        )
        bad_hits: tuple[object, ...] = (
            None, {}, SENTINEL, [None], [{}], [{**hit, "pincites": {}}], [hit, {**hit, "chunk_id": "other-hit"}],
            *([{**hit, "number": number}] for number in (0, -1, True, 1.5, "2", None)),
            *([{**hit, "chunk_id": chunk_id}] for chunk_id in ("", SENTINEL, "a" * 129, 3, None)),
        )
        bad_fields = [
            *({"sections": value} for value in bad_sections),
            *({"displayed_hits": value} for value in bad_hits),
        ]
        for fields in bad_fields:
            with self.subTest(fields=fields), patch.object(self.host, "run", return_value=completed({**self.row, **fields})) as run:
                self.assert_problem(self.read(), "answer turn row is invalid")
                run.assert_called_once()
        for field, value in (("sections", {}), ("displayed_hits", [])):
            row = {**turn_row_payload(answer_record.TurnRow("tripped", None)), field: value}
            with self.subTest(field=field), patch.object(self.host, "run", return_value=completed(row)) as run:
                self.assert_problem(self.read(), "answer turn row is invalid")
                run.assert_called_once()
        self.assertEqual(self.clock.waits, [])

    def test_turn_rows_keep_the_upload_builders_section_counts(self) -> None:
        sections = {"heading": 1, "body": 2, "table": 3, "caption": 4, "dissent": 1}
        expected = replace(self.expected, sections=sections)
        with patch.object(self.host, "run", return_value=completed(turn_row_payload(expected))) as run:
            self.assertEqual(self.read(), expected)
        run.assert_called_once()

    def test_the_admitted_section_words_are_the_turn_logs(self) -> None:
        self.assertEqual(answer_record._SECTION_WORDS, citation.SECTION_LABELS.keys() | citation.UPLOAD_SECTION_TYPES)

    def assert_problem(self, result: object, detail: str) -> None:
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, detail)
        self.assertIn(stack.logs_fix(SIBLING, record.POSTGRES_SERVICE), result.fix)
        self.assertNotIn(SENTINEL, repr(result))

    def test_turn_rows_refuse_malformed_counts_and_multiple_matches_without_waiting(self) -> None:
        row = self.row
        cases = (
            completed({**row, "full": None}),
            completed({**row, "pinned": None, "ranged": None}),
            completed({**row, "ranged": True}),
            completed({**row, "pinned": 1.0}),
            completed({**row, "short": -1}),
            completed({**row, "paraphrase_pincite": SENTINEL}),
            completed({**row, "paraphrase_pincite": None}),
            completed({**row, "paraphrase_pincite": False}),
            completed({**row, "span": -1}),
            completed({**row, "span": True}),
            completed({**row, "passage": None}),
            completed({**row, "passage": 1.0}),
            completed({**row, "unpinciteable_lines": SENTINEL}),
            completed({**row, "outcome": SENTINEL}),
            completed({**row, "report_is_null": True}),
            completed({**row, "report_is_null": "false"}),
            completed({**row, "extra": SENTINEL}),
            completed(row, row),
        )
        for index, output in enumerate(cases):
            with self.subTest(index=index), patch.object(self.host, "run", return_value=output) as run:
                self.assert_problem(self.read(), "answer turn row is invalid")
                run.assert_called_once()
        self.assertEqual(self.clock.waits, [])

    def test_turn_read_needs_a_timestamped_start(self) -> None:
        with patch.object(self.host, "run") as run:
            result = answer_record.read_turn(self.message_id, replace(self.context, started=None))
        run.assert_not_called()
        self.assert_problem(result, "answer turn read requires a run start with a time zone")

    def test_failed_or_unavailable_turn_reads_are_content_free_refusals(self) -> None:
        exit_code = 23
        with patch.object(self.host, "run", return_value=completed(self.row, returncode=exit_code)) as run:
            self.assert_problem(self.read(), f"answer turn read failed (exit {exit_code})")
        run.assert_called_once()
        with patch.object(self.host, "run", side_effect=FileNotFoundError(SENTINEL)) as run:
            self.assert_problem(self.read(), "answer turn read could not run")
        run.assert_called_once()
        self.assertEqual(self.clock.waits, [])


class BatchedReportReads(unittest.TestCase):
    """Displayed chunks and treatment facts cross the metrics reader seam in batches."""

    def setUp(self) -> None:
        self.host = FakeHost()
        self.context = RunContext(
            self.host, SIBLING, PRODUCTION, served_model_name=None,
            judge_prompt_id=None, repeats=1, progress=lambda _: None,
        )
        self.name = "caselaw__corpus-2097-04-03__fictitious-space__sample"
        self.opinion = pool_coordinates.DecisionFacts(
            91, "fictitious1", "Fictitious docket 97-114", ("812 Fict. 51",),
        )
        self.opinion_row = asdict(self.opinion)
        self.chunk_id = "a" * 64
        self.chunk = {"chunk_id": self.chunk_id, "section_type": "dissent", "opinion": self.opinion_row, "siblings": []}
        self.sibling = answer_gates.CaseSibling(92, ("813 Fict. 73",), "Fictitious sibling caption", "published", 1000)
        self.cluster = {"cluster_id": 91}
        self.cluster_state = {"cluster_id": 91, "state": "negative"}

    def assert_batches(self, sql: str, ids: list[str]) -> None:
        size = pool_coordinates.BATCH_SIZE
        batches = [
            json.loads(read_psql_set(line, "v_ids"))
            for line in sql.splitlines() if line.startswith("\\set v_ids ")
        ]
        self.assertEqual(batches, [ids[offset:offset + size] for offset in range(0, len(ids), size)])
        self.assertEqual(sql.count("SELECT row_to_json("), len(batches))

    def test_displayed_chunks_bind_distinct_ids_and_keep_null_dockets_and_missing_opinions(self) -> None:
        size = pool_coordinates.BATCH_SIZE
        ids = [f"{value:064x}" for value in range(size + 2)]
        null_docket = replace(self.opinion, docket=None)
        no_opinion: dict[str, object] = {
            "chunk_id": ids[-1], "section_type": "majority", "opinion": None, "siblings": [],
        }
        with patch.object(self.host, "run", return_value=completed(
            {**self.chunk, "chunk_id": ids[0]},
            {**self.chunk, "chunk_id": ids[-2], "opinion": asdict(null_docket)},
            no_opinion,
        )) as run:
            result = answer_record.read_displayed_chunks((*reversed(ids), ids[0]), self.context)
        own_id = self.opinion.cluster_id
        self.assertEqual(result, {
            ids[0]: answer_record.DisplayedChunkRow("dissent", self.opinion, own_id, (own_id,)),
            ids[-2]: answer_record.DisplayedChunkRow("dissent", null_docket, own_id, (own_id,)),
            ids[-1]: answer_record.DisplayedChunkRow("majority", None, None, ()),
        })
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], record.reader_argv(PRODUCTION))
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("-U") + 1], record.METRICS_ROLE)
        sql = run.call_args.kwargs["input"]
        statement = f"""SELECT row_to_json(chunk) FROM (
    SELECT c.chunk_id, c.section_type,
        CASE WHEN o.doc_id IS NULL THEN NULL ELSE json_build_object(
            'cluster_id', o.cluster_id, 'court', o.court,
            'docket', o.docket, 'reporter_cites', o.reporter_cites
        ) END AS opinion,
        COALESCE({answer_record._SIBLINGS_SQL}, '[]'::json) AS siblings
    FROM public.chunks AS c
    LEFT JOIN public.opinions AS o ON o.doc_id = c.doc_id
    WHERE c.chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY c.chunk_id
) AS chunk;
"""
        self.assertEqual(sql, "".join(
            f"\\set v_ids '{json.dumps(batch, separators=(',', ':'))}'\n{statement}"
            for batch in (ids[:size], ids[size:])
        ))
        self.assertNotIn(ids[-1], repr(run.call_args.args[0]))

    def test_displayed_chunks_read_the_upload_builders_section_types(self) -> None:
        words = ("heading", "body", "table", "caption")
        ids = [f"{value:064x}" for value in range(len(words))]
        rows: list[dict[str, object]] = [
            {"chunk_id": chunk_id, "section_type": word, "opinion": None, "siblings": []}
            for chunk_id, word in zip(ids, words, strict=True)
        ]
        with patch.object(self.host, "run", return_value=completed(*rows)) as run:
            result = answer_record.read_displayed_chunks(ids, self.context)
        self.assertEqual(result, {
            chunk_id: answer_record.DisplayedChunkRow(word, None, None, ())
            for chunk_id, word in zip(ids, words, strict=True)
        })
        run.assert_called_once()

    def test_displayed_chunks_keep_the_rendered_cluster_and_every_member(self) -> None:
        slip = replace(self.opinion, reporter_cites=())
        own = answer_gates.CaseSibling(slip.cluster_id, slip.reporter_cites, None, "unpublished", 800)
        second_sibling = replace(self.sibling, cluster_id=93, reporter_cites=("814 Fict. 12",))
        vendor_only = replace(self.sibling, reporter_cites=("2099 WL 37",), length=None)
        shared = replace(own, reporter_cites=self.opinion.reporter_cites, precedential=self.sibling.precedential)
        preferred = replace(self.sibling, reporter_cites=("999 U.S. 901", *shared.reporter_cites))
        single = (own.cluster_id,)
        joined = (own.cluster_id, self.sibling.cluster_id)
        cases = (
            ("cited document", self.opinion, (shared, preferred), preferred.cluster_id, joined),
            ("rendered document", self.opinion, (shared, replace(self.sibling, reporter_cites=shared.reporter_cites)),
             own.cluster_id, joined),
            ("uncited pair", slip, (own, replace(own, cluster_id=own.cluster_id - 1)),
             own.cluster_id - 1, (own.cluster_id - 1, own.cluster_id)),
            ("one cited sibling", slip, (own, self.sibling), self.sibling.cluster_id, joined),
            ("split by length", slip, (replace(own, length=300), self.sibling), own.cluster_id, single),
            ("no sibling", slip, (), own.cluster_id, single),
            ("no cited sibling", slip, (own, vendor_only), own.cluster_id, single),
            ("several cited siblings", slip, (own, self.sibling, second_sibling), own.cluster_id, single),
            ("empty docket", replace(slip, docket=""), (own, self.sibling), own.cluster_id, single),
            ("own reporter cite", self.opinion, (replace(own, reporter_cites=self.opinion.reporter_cites), self.sibling),
             own.cluster_id, single),
        )
        for name, opinion, siblings, rendered, members in cases:
            row = {**self.chunk, "opinion": asdict(opinion), "siblings": [asdict(sibling) for sibling in siblings]}
            with self.subTest(name=name), patch.object(self.host, "run", return_value=completed(row)):
                actual = answer_record.read_displayed_chunks((self.chunk_id,), self.context)
                self.assertEqual(actual, {self.chunk_id: answer_record.DisplayedChunkRow("dissent", opinion, rendered, members)})
                for private in (self.sibling.caption, *self.sibling.reporter_cites):
                    assert private is not None
                    self.assertNotIn(private, repr(actual))

    def test_displayed_chunks_refuse_invalid_siblings_and_siblings_without_an_opinion(self) -> None:
        slip = {**self.chunk, "opinion": {**self.opinion_row, "reporter_cites": []}}
        sibling = asdict(self.sibling)
        for row in (
            {key: value for key, value in slip.items() if key != "siblings"},
            {**slip, "siblings": None},
            {**slip, "siblings": sibling},
            {**slip, "siblings": [sibling, {**sibling, "cluster_id": True}]},
            {**slip, "siblings": [{**sibling, "reporter_cites": [" "]}]},
            {**slip, "siblings": [{**sibling, "precedential": SENTINEL}]},
            {**slip, "siblings": [{**sibling, "length": True}]},
            {**slip, "opinion": None, "siblings": [sibling]},
        ):
            with self.subTest(row=row), patch.object(self.host, "run", return_value=completed(row)):
                self.assert_problem(
                    answer_record.read_displayed_chunks((self.chunk_id,), self.context),
                    "displayed chunk row is invalid", PRODUCTION,
                )

    def test_listed_clusters_scope_the_query_to_the_generation_and_list_source(self) -> None:
        ids = set(range(1, pool_coordinates.BATCH_SIZE + 3))
        with patch.object(self.host, "run", return_value=completed(self.cluster)) as run:
            result = answer_record.read_listed_clusters(self.name, ids, self.context)
        self.assertEqual(result, frozenset({self.cluster["cluster_id"]}))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], record.reader_argv(SIBLING))
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("-U") + 1], record.METRICS_ROLE)
        header, sql = run.call_args.kwargs["input"].split("\n", 1)
        self.assertEqual(read_psql_set(header, "v_name"), self.name)
        self.assert_batches(sql, sorted(map(str, ids)))
        self.assertIn("SELECT t.cluster_id\n", sql)
        self.assertIn("FROM public.cluster_treatment AS t", sql)
        self.assertIn("t.gen_id = :'v_name'", sql)
        self.assertIn("jsonb_array_elements(t.signals)", sql)
        self.assertIn("signal ->> 'source' = 'list'", sql)
        self.assertNotIn(self.name, sql)
        self.assertNotIn(self.name, repr(run.call_args.args[0]))

    def assert_problem(self, result: object, detail: str, directory: Path) -> None:
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, detail)
        self.assertEqual(result.fix, record.reader_logs_fix(directory))
        self.assertNotIn(SENTINEL, repr(result))

    def test_cluster_states_scope_the_query_and_project_only_id_and_state(self) -> None:
        ids = set(range(1, pool_coordinates.BATCH_SIZE + 3))
        rows = (self.cluster_state, {"cluster_id": max(ids), "state": "caution"})
        with patch.object(self.host, "run", return_value=completed(*rows)) as run:
            result = answer_record.read_cluster_states(self.name, ids, self.context)
        self.assertEqual(result, {row["cluster_id"]: row["state"] for row in rows})
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv, record.reader_argv(SIBLING))
        self.assertEqual(argv[argv.index("-U") + 1], record.METRICS_ROLE)
        header, sql = run.call_args.kwargs["input"].split("\n", 1)
        self.assertEqual(read_psql_set(header, "v_name"), self.name)
        self.assert_batches(sql, sorted(map(str, ids)))
        self.assertIn("SELECT t.cluster_id, t.state\n", sql)
        self.assertIn("FROM public.cluster_treatment AS t", sql)
        self.assertIn("t.gen_id = :'v_name'", sql)
        self.assertIn("t.cluster_id IN (", sql)
        self.assertNotIn("signals", sql)
        self.assertNotIn(self.name, sql)
        self.assertNotIn(self.name, repr(argv))

    def test_empty_reads_skip_the_record_and_invalid_bindings_refuse_before_psql(self) -> None:
        with patch.object(self.host, "run") as run:
            self.assertEqual(answer_record.read_displayed_chunks((), self.context), {})
            self.assertEqual(answer_record.read_listed_clusters(self.name, set(), self.context), frozenset())
            self.assertEqual(answer_record.read_cluster_states(self.name, set(), self.context), {})
            self.assert_problem(
                answer_record.read_cluster_states(SENTINEL, {91}, self.context),
                "cluster state read has an invalid generation name", SIBLING,
            )
            self.assert_problem(
                answer_record.read_listed_clusters(SENTINEL, {91}, self.context),
                "listed cluster read has an invalid generation name", SIBLING,
            )
            for cluster in (0, -1, True, 2**63):
                with self.subTest(cluster=cluster):
                    self.assert_problem(
                        answer_record.read_listed_clusters(self.name, {cluster}, self.context),
                        "listed cluster read has an invalid cluster id", SIBLING,
                    )
                    self.assert_problem(
                        answer_record.read_cluster_states(self.name, {cluster}, self.context),
                        "cluster state read has an invalid cluster id", SIBLING,
                    )
        run.assert_not_called()

    def test_malformed_duplicate_unrequested_and_failed_reads_are_content_free(self) -> None:
        invalid_states: tuple[object, ...] = ("none", SENTINEL, None, [], True)
        invalid_opinion_fields = {
            "cluster_id": (True, 0, 2**63, "91"),
            "court": (SENTINEL,),
            "docket": (7,),
            "reporter_cites": (SENTINEL, [1]),
        }
        for read, label, directory, row, invalid in (
            (
                lambda: answer_record.read_displayed_chunks(("a" * 64,), self.context),
                "displayed chunk", PRODUCTION, self.chunk,
                (
                    {**self.chunk, "chunk_id": SENTINEL}, {**self.chunk, "chunk_id": "b" * 64},
                    {**self.chunk, "section_type": SENTINEL}, {**self.chunk, "opinion": []},
                    {"chunk_id": self.chunk["chunk_id"], "section_type": self.chunk["section_type"], **self.cluster},
                    {**self.chunk, "opinion": {**self.opinion_row, "extra": SENTINEL}},
                    {**self.chunk, "opinion": {**self.opinion_row, "decided_date": "2097-04-02"}},
                    {**self.chunk, "opinion": {**self.opinion_row, "decided_date_is_approximate": False}},
                    {**self.chunk, "opinion": {key: value for key, value in self.opinion_row.items() if key != "docket"}},
                    *(
                        {**self.chunk, "opinion": {**self.opinion_row, field: value}}
                        for field, values in invalid_opinion_fields.items() for value in values
                    ),
                ),
            ),
            (
                lambda: answer_record.read_listed_clusters(self.name, {91}, self.context),
                "listed cluster", SIBLING, self.cluster,
                ({"cluster_id": value} for value in (92, 0, -1, 2**63, True, 91.0, "91", None)),
            ),
            (
                lambda: answer_record.read_cluster_states(self.name, {91}, self.context),
                "cluster state", SIBLING, self.cluster_state,
                (
                    self.cluster, {"state": "negative"},
                    *({**self.cluster_state, "cluster_id": value} for value in (92, 0, -1, 2**63, True, 91.0, "91", None)),
                    *({**self.cluster_state, "state": value} for value in invalid_states),
                ),
            ),
        ):
            outputs = [*(completed(bad) for bad in invalid), completed(row, row), completed({**row, "extra": SENTINEL})]
            for output in outputs:
                with self.subTest(label=label, output=output.stdout), patch.object(self.host, "run", return_value=output) as run:
                    self.assert_problem(read(), f"{label} row is invalid", directory)
                    run.assert_called_once()
            with patch.object(self.host, "run", return_value=completed(row, returncode=23)) as run:
                self.assert_problem(read(), f"{label} read failed (exit 23)", directory)
                run.assert_called_once()
            with patch.object(self.host, "run", side_effect=FileNotFoundError(SENTINEL)) as run:
                self.assert_problem(read(), f"{label} read could not run", directory)
                run.assert_called_once()


class FirstTextRead(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.started = datetime(2099, 1, 2, 3, 4, 5, tzinfo=UTC)
        self.message_id = "fictitious-message"

    def test_binds_both_bounds_and_all_id_batches_in_one_read(self) -> None:
        size = pool_coordinates.BATCH_SIZE
        ids = sorted(f"fictitious-message-{index}" for index in range(size + 2))
        with patch.object(self.host, "run", return_value=completed(
            {"message_id": ids[0], "first_text": 0},
            {"message_id": ids[1]},
            {"message_id": ids[-2], "first_text": None},
            {"message_id": ids[-1], "first_text": 130.5},
        )) as run:
            result = answer_record.read_first_text(self.host, SIBLING, (*reversed(ids), ids[-1]), self.started)
        self.assertEqual(result, {**dict.fromkeys(ids), ids[0]: 0.0, ids[-1]: 130.5})
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], record.reader_argv(SIBLING))
        self.assertNotIn("timeout", run.call_args.kwargs)
        header, *body = run.call_args.kwargs["input"].splitlines()
        self.assertEqual(read_psql_set(header, "v_started"), self.started.isoformat())
        bindings = [json.loads(read_psql_set(line, "v_ids")) for line in body if line.startswith("\\set v_ids ")]
        self.assertEqual(bindings, [ids[offset:offset + size] for offset in range(0, len(ids), size)])
        query = " ".join(line for line in body if not line.startswith("\\set"))
        for fragment in (
            "SELECT message_id, timings_ms -> 'first_text' AS first_text",
            "FROM public.turn_log", "message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))",
            "source = 'eval' AND at >= :'v_started'::timestamptz",
        ):
            self.assertEqual(query.count(fragment), len(bindings))
        for text in (ids[0], self.started.isoformat(), "gate_report", "outcome"):
            self.assertNotIn(text, query)

    def test_empty_reads_and_invalid_bindings_use_no_record_statement(self) -> None:
        with patch.object(self.host, "run") as run:
            self.assertEqual(answer_record.read_first_text(self.host, SIBLING, (), self.started), {})
            for ids, started, expected in (
                ((self.message_id,), self.started.replace(tzinfo=None), "run start with a time zone"),
                ((SENTINEL,), self.started, "invalid message id"),
            ):
                result = answer_record.read_first_text(self.host, SIBLING, ids, started)
                assert isinstance(result, Problem)
                self.assertIn(expected, result.problem)
                self.assertEqual(result.fix, record.reader_logs_fix(SIBLING))
                self.assertNotIn(SENTINEL, repr(result))
        run.assert_not_called()

    def test_invalid_duplicate_unrequested_and_failed_rows_refuse_with_the_logs_fix(self) -> None:
        row = {"message_id": self.message_id, "first_text": 1.25}
        invalid_ms: tuple[object, ...] = (-1, True, "2", [], float("inf"), float("nan"), 10**400)
        for reply, expected in (
            (completed(row, row), "first-text row is invalid"),
            (completed({**row, "message_id": "fictitious-unrequested"}), "first-text row is invalid"),
            (completed(row, returncode=23), "first-text read failed (exit 23)"),
            *((completed({**row, "first_text": invalid}), "first-text row is invalid")
              for invalid in invalid_ms),
        ):
            with self.subTest(reply=reply.stdout), patch.object(self.host, "run", return_value=reply) as run:
                result = answer_record.read_first_text(self.host, SIBLING, (self.message_id,), self.started)
                self.assertEqual(result, Problem(expected, record.reader_logs_fix(SIBLING)))
                run.assert_called_once()
