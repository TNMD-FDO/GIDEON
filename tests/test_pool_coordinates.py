"""Pool coordinates, passage facts, courts, and decision facts resolve through metrics-role reads."""

import hashlib
import json
import subprocess
import unittest
from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_evaluation_baselines import assert_import_boundary
from test_evaluation_record import read_psql_set
from test_research_door import turn_pool_fixture, turn_pool_reply
from test_turns_door import FakeHost
from test_worker_lexical import opinion_for

from gideon.evaluation import pool_coordinates, record
from gideon.evaluation.rankmetrics import Coordinates
from gideon.evaluation.results import RunContext
from gideon.host import stack
from gideon.host.report import Problem
from gideon.worker import lexical

PRODUCTION = Path("/fictitious/production-rendered")
SIBLING = Path("/fictitious/sibling-rendered")
SENTINEL = "Fictitious record diagnostic text"
DECISION_FACTS = pool_coordinates.DecisionFacts(
    2, "fictitious1", "Fictitious docket 97-112", ("1 Fict. Rep. 2", "3 Fict. Rep. 4"),
)


def completed(*rows: object, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(("fixture",), returncode, "\n".join(map(json.dumps, rows)), SENTINEL)


def _decision_row(doc_id: str, facts: pool_coordinates.DecisionFacts) -> dict[str, object]:
    return {"doc_id": doc_id, **asdict(facts)}


class CoordinateReads(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.context = RunContext(
            self.host, SIBLING, PRODUCTION, served_model_name=None,
            judge_prompt_id=None, repeats=1, progress=lambda _: None,
        )
        data = turn_pool_fixture("coordinates.json")
        self.chunks: dict[str, dict[str, Any]] = {row["chunk_id"]: row for row in data["chunks"]}
        self.manifest: dict[str, dict[str, Any]] = {row["doc_id"]: row for row in data["manifest"]}
        reply = turn_pool_reply()
        self.name = reply["generation"]["gen_id"]
        self.ordered_ids = tuple(
            entry["chunk_id"] for entry in sorted(reply["pool"], key=lambda entry: entry["rank"])
        )

    def respond(self, argv: list[str], *, input: str) -> subprocess.CompletedProcess[str]:
        if argv == record.reader_argv(PRODUCTION):
            self.assertIn("FROM public.chunks", input)
            self.assertIn("SELECT chunk_id, doc_id, char_start, char_end", input)
            self.assertIn("WHERE chunk_id IN", input)
            self.assertNotIn("public.generation_documents", input)
            rows = self.chunks
        else:
            self.assertEqual(argv, record.reader_argv(SIBLING))
            self.assertIn("FROM public.generation_documents", input)
            self.assertIn("SELECT doc_id, source_id, canonical_text_sha256", input)
            self.assertIn("WHERE gen_id = :'v_name' AND doc_id IN", input)
            line = next(line for line in input.splitlines() if line.startswith("\\set v_name "))
            self.assertEqual(read_psql_set(line, "v_name"), self.name)
            self.assertNotIn(self.name, argv)
            self.assertNotIn("public.chunks", input)
            rows = self.manifest
        batches = [
            json.loads(read_psql_set(line, "v_ids"))
            for line in input.splitlines() if line.startswith("\\set v_ids ")
        ]
        self.assertEqual(input.count("jsonb_array_elements_text(:'v_ids'::jsonb)"), len(batches))
        self.assertEqual(input.count("SELECT row_to_json("), len(batches))
        self.assertNotIn("JOIN", input.upper())
        for batch in batches:
            self.assertTrue(0 < len(batch) <= pool_coordinates.BATCH_SIZE)
            self.assertFalse(set(batch).intersection(argv))
        return completed(*(rows[key] for batch in batches for key in batch if key in rows))

    def test_two_stacks_read_each_distinct_id_in_bounded_batches_and_keep_rank_order(self) -> None:
        pools = {"fictitious-a": self.ordered_ids, "fictitious-b": self.ordered_ids[2::-1]}
        batch_size = min(len(self.chunks), len(self.manifest)) // 2
        with (
            patch.object(pool_coordinates, "BATCH_SIZE", batch_size),
            patch.object(self.host, "run", side_effect=self.respond) as run,
        ):
            result = pool_coordinates.read_coordinates(self.name, pools, self.context)

        self.assertEqual(run.call_count, 2)
        expected_ids = (
            (PRODUCTION, set(self.ordered_ids)),
            (SIBLING, {self.chunks[key]["doc_id"] for key in self.ordered_ids}),
        )
        for call, (directory, ids) in zip(run.call_args_list, expected_ids, strict=True):
            self.assertEqual(call.args[0], record.reader_argv(directory))
            bindings = [
                json.loads(read_psql_set(line, "v_ids"))
                for line in call.kwargs["input"].splitlines() if line.startswith("\\set v_ids ")
            ]
            self.assertGreater(len(bindings), 1)
            self.assertEqual(Counter(key for batch in bindings for key in batch), Counter(ids))

        coordinates = {
            key: (
                self.manifest[row["doc_id"]]["source_id"],
                self.manifest[row["doc_id"]]["canonical_text_sha256"], row["char_start"], row["char_end"],
            )
            for key, row in self.chunks.items()
        }
        self.assertEqual(result, {case: tuple(coordinates[key] for key in pool) for case, pool in pools.items()})

    def test_absent_chunk_and_absent_manifest_row_leave_unresolved_ranks(self) -> None:
        missing, unheld = self.ordered_ids[:2]
        unheld_doc = self.chunks[unheld]["doc_id"]
        held = next(
            key for key in self.ordered_ids[2:] if self.chunks[key]["doc_id"] != unheld_doc
        )
        held_chunk = self.chunks[held]
        held_doc = self.manifest[held_chunk["doc_id"]]
        del self.chunks[missing]
        del self.manifest[unheld_doc]
        pools = {"fictitious": (missing, held, unheld), "fictitious-empty": ()}
        with patch.object(self.host, "run", side_effect=self.respond):
            result = pool_coordinates.read_coordinates(self.name, pools, self.context)

        coordinate = (
            held_doc["source_id"], held_doc["canonical_text_sha256"], held_chunk["char_start"], held_chunk["char_end"],
        )
        self.assertEqual(result, {"fictitious": (None, coordinate, None), "fictitious-empty": ()})

    def test_empty_pools_skip_the_record(self) -> None:
        with patch.object(self.host, "run") as run:
            result = pool_coordinates.read_coordinates(self.name, {"fictitious-empty": ()}, self.context)
        run.assert_not_called()
        self.assertEqual(result, {"fictitious-empty": ()})

    def test_read_coordinates_keeps_both_scripts_byte_stable(self) -> None:
        chunk_id = self.ordered_ids[0]
        chunk = self.chunks[chunk_id]
        doc_id = chunk["doc_id"]
        document = self.manifest[doc_id]
        with patch.object(self.host, "run", side_effect=(completed(chunk), completed(document))) as run:
            result = pool_coordinates.read_coordinates(self.name, {"fictitious": (chunk_id,)}, self.context)

        self.assertEqual(result, {"fictitious": ((
            document["source_id"], document["canonical_text_sha256"], chunk["char_start"], chunk["char_end"],
        ),)})
        chunk_call, manifest_call = run.call_args_list
        self.assertEqual(chunk_call.args[0], record.reader_argv(PRODUCTION))
        self.assertEqual(chunk_call.kwargs["input"], f"""\\set v_ids '["{chunk_id}"]'
SELECT row_to_json(chunk) FROM (
    SELECT chunk_id, doc_id, char_start, char_end FROM public.chunks
    WHERE chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY chunk_id
) AS chunk;
""")
        self.assertEqual(manifest_call.args[0], record.reader_argv(SIBLING))
        self.assertEqual(manifest_call.kwargs["input"], f"""\\set v_name '{self.name}'
\\set v_ids '["{doc_id}"]'
SELECT row_to_json(manifest) FROM (
    SELECT doc_id, source_id, canonical_text_sha256 FROM public.generation_documents
    WHERE gen_id = :'v_name' AND doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id, source_id
) AS manifest;
""")

    def test_read_courts_keeps_both_scripts_byte_stable(self) -> None:
        document = next(iter(self.manifest.values()))
        source_id, doc_id = document["source_id"], document["doc_id"]
        with patch.object(self.host, "run", side_effect=(
            completed({"source_id": source_id, "doc_id": doc_id}),
            completed({"doc_id": doc_id, "court": "fictitious1"}),
        )) as run:
            result = pool_coordinates.read_courts(self.name, {source_id}, self.context)

        self.assertEqual(result, {source_id: "fictitious1"})
        manifest_call, court_call = run.call_args_list
        self.assertEqual(manifest_call.kwargs["input"], f"""\\set v_name '{self.name}'
\\set v_ids '["{source_id}"]'
SELECT row_to_json(manifest) FROM (
    SELECT source_id, doc_id FROM public.generation_documents
    WHERE gen_id = :'v_name' AND source_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY source_id
) AS manifest;
""")
        self.assertEqual(court_call.kwargs["input"], f"""\\set v_ids '["{doc_id}"]'
SELECT row_to_json(opinion) FROM (
    SELECT doc_id, court FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;
""")

    def assert_problem(self, result: object, directory: Path, detail: str) -> None:
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, detail)
        self.assertIn(stack.logs_fix(directory, record.POSTGRES_SERVICE), result.fix)
        self.assertNotIn(SENTINEL, repr(result))

    def test_chunk_read_refuses_invalid_foreign_and_duplicate_rows(self) -> None:
        chunk_id, other = self.ordered_ids[:2]
        row = self.chunks[chunk_id]
        cases = (
            subprocess.CompletedProcess(("fixture",), 0, SENTINEL, ""),
            completed([row]),
            completed({**row, "extra": SENTINEL}),
            completed({**row, "chunk_id": SENTINEL}),
            completed({**row, "doc_id": SENTINEL}),
            completed({**row, "char_start": True}),
            completed({**row, "char_start": -1}),
            completed({**row, "char_end": row["char_start"]}),
            completed(self.chunks[other]),
            completed(row, row),
        )
        for index, output in enumerate(cases):
            with self.subTest(index=index), patch.object(self.host, "run", return_value=output) as run:
                result = pool_coordinates.read_coordinates(self.name, {"fictitious": (chunk_id,)}, self.context)
                run.assert_called_once()
                self.assert_problem(result, PRODUCTION, "pool chunk row is invalid")

    def test_manifest_read_refuses_invalid_foreign_and_ambiguous_rows(self) -> None:
        chunk_id = self.ordered_ids[0]
        chunk = self.chunks[chunk_id]
        row = self.manifest[chunk["doc_id"]]
        other = next(value for key, value in self.manifest.items() if key != chunk["doc_id"])
        cases = (
            subprocess.CompletedProcess(("fixture",), 0, SENTINEL, ""),
            completed([row]),
            completed({**row, "extra": SENTINEL}),
            completed({**row, "doc_id": SENTINEL}),
            completed({**row, "source_id": SENTINEL}),
            completed({**row, "canonical_text_sha256": SENTINEL}),
            completed(other),
            completed(row, row),
            completed(row, {**row, "source_id": "fictitious:second-source"}),
        )
        for index, output in enumerate(cases):
            with self.subTest(index=index), patch.object(self.host, "run", side_effect=(completed(chunk), output)):
                result = pool_coordinates.read_coordinates(self.name, {"fictitious": (chunk_id,)}, self.context)
                self.assert_problem(result, SIBLING, "generation manifest row is invalid")

    def test_duplicates_across_batches_are_refused_on_both_records(self) -> None:
        first_id = self.ordered_ids[0]
        first = self.chunks[first_id]
        second_id = next(key for key in self.ordered_ids if self.chunks[key]["doc_id"] != first["doc_id"])
        second = self.chunks[second_id]
        document, other = (self.manifest[row["doc_id"]] for row in (first, second))
        cases = (
            ((completed(first, second, first),), PRODUCTION, "pool chunk row is invalid"),
            ((completed(first, second), completed(document, other, document)), SIBLING, "generation manifest row is invalid"),
        )
        for outputs, directory, detail in cases:
            with (
                self.subTest(directory=directory),
                patch.object(pool_coordinates, "BATCH_SIZE", 1),
                patch.object(self.host, "run", side_effect=outputs),
            ):
                result = pool_coordinates.read_coordinates(self.name, {"fictitious": (first_id, second_id)}, self.context)
                self.assert_problem(result, directory, detail)

    def test_unavailable_or_nonzero_reads_refuse_with_their_own_stack_fix(self) -> None:
        chunk_id = self.ordered_ids[0]
        chunk = self.chunks[chunk_id]
        document = self.manifest[chunk["doc_id"]]
        failed_exit = 23
        cases = (
            ((OSError(SENTINEL),), PRODUCTION, "pool chunk read could not run"),
            ((completed(chunk, returncode=failed_exit),), PRODUCTION, f"pool chunk read failed (exit {failed_exit})"),
            ((completed(chunk), OSError(SENTINEL)), SIBLING, "generation manifest read could not run"),
            ((completed(chunk), completed(document, returncode=failed_exit)), SIBLING, f"generation manifest read failed (exit {failed_exit})"),
        )
        for outputs, directory, detail in cases:
            with self.subTest(directory=directory, detail=detail), patch.object(self.host, "run", side_effect=outputs) as run:
                result = pool_coordinates.read_coordinates(self.name, {"fictitious": (chunk_id,)}, self.context)
                self.assert_problem(result, directory, detail)
                self.assertEqual(run.call_count, len(outputs))

    def test_courts_read_selected_manifest_then_production_opinions_in_bounded_batches(self) -> None:
        known, no_opinion, shared, no_document = (f"fictitious:source-{index}" for index in range(4))
        known_doc, other_doc = "a" * 64, "b" * 64
        court = "fictitious1"
        documents = {known: known_doc, no_opinion: other_doc, shared: known_doc}
        source_ids = {known, no_opinion, shared, no_document}
        batch_size = 1
        with (
            patch.object(pool_coordinates, "BATCH_SIZE", batch_size),
            patch.object(self.host, "run", side_effect=(
                completed(*({"source_id": source, "doc_id": doc} for source, doc in documents.items())),
                completed({"doc_id": known_doc, "court": court}),
            )) as run,
        ):
            result = pool_coordinates.read_courts(self.name, source_ids, self.context)

        self.assertEqual(result, {known: court, shared: court})
        manifest, opinions = run.call_args_list
        self.assertEqual(manifest.args[0], record.reader_argv(SIBLING))
        self.assertEqual(opinions.args[0], record.reader_argv(PRODUCTION))
        manifest_sql = manifest.kwargs["input"]
        opinions_sql = opinions.kwargs["input"]
        generation, = (line for line in manifest_sql.splitlines() if line.startswith("\\set v_name "))
        self.assertEqual(read_psql_set(generation, "v_name"), self.name)
        self.assertNotIn(self.name, manifest.args[0])
        self.assertNotIn("v_name", opinions_sql)
        reads = (
            (manifest, manifest_sql, source_ids, "SELECT source_id, doc_id FROM public.generation_documents",
             "WHERE gen_id = :'v_name' AND source_id IN"),
            (opinions, opinions_sql, {known_doc, other_doc}, "SELECT doc_id, court FROM public.opinions",
             "WHERE doc_id IN"),
        )
        for call, sql, ids, select, where in reads:
            batches = [
                json.loads(read_psql_set(line, "v_ids"))
                for line in sql.splitlines() if line.startswith("\\set v_ids ")
            ]
            self.assertFalse(ids.intersection(call.args[0]))
            self.assertEqual(batches, [[identifier] for identifier in sorted(ids)])
            self.assertEqual(sql.count(select), len(batches))
            self.assertEqual(sql.count(where), len(batches))
            self.assertEqual(sql.count("jsonb_array_elements_text(:'v_ids'::jsonb)"), len(batches))
            self.assertNotIn("JOIN", sql.upper())

    def test_courts_skip_reads_without_source_or_document_ids(self) -> None:
        with patch.object(self.host, "run", return_value=completed()) as run:
            self.assertEqual(pool_coordinates.read_courts(self.name, set(), self.context), {})
            run.assert_not_called()
            self.assertEqual(pool_coordinates.read_courts(self.name, {"fictitious:missing"}, self.context), {})
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], record.reader_argv(SIBLING))

    def test_courts_refuse_malformed_duplicate_and_unrequested_rows_on_both_stacks(self) -> None:
        source_id = "fictitious:source"
        doc_id, other_doc = "a" * 64, "b" * 64
        document = {"source_id": source_id, "doc_id": doc_id}
        opinion = {"doc_id": doc_id, "court": "fictitious1"}
        cases = (
            ((), SIBLING, "generation manifest", (
                completed({"source_id": source_id}),
                completed({**document, "source_id": SENTINEL}),
                completed({**document, "doc_id": SENTINEL}),
                completed({**document, "extra": SENTINEL}),
                completed({**document, "source_id": "fictitious:other-source"}),
                completed(document, {**document, "doc_id": other_doc}),
            )),
            ((completed(document),), PRODUCTION, "opinion court", (
                completed({"doc_id": doc_id}),
                completed({**opinion, "doc_id": SENTINEL}),
                completed({**opinion, "court": SENTINEL}),
                completed({**opinion, "court": 1}),
                completed({**opinion, "extra": SENTINEL}),
                completed({**opinion, "doc_id": other_doc}),
                completed(opinion, opinion),
            )),
        )
        for preceding, directory, label, outputs in cases:
            for index, output in enumerate(outputs):
                with (
                    self.subTest(label=label, index=index),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = pool_coordinates.read_courts(self.name, {source_id}, self.context)
                    self.assert_problem(result, directory, f"{label} row is invalid")
                    self.assertEqual(run.call_count, len(preceding) + 1)

    def test_courts_refuse_invalid_generation_before_any_read(self) -> None:
        with patch.object(self.host, "run") as run:
            result = pool_coordinates.read_courts(SENTINEL, {"fictitious:source"}, self.context)
        run.assert_not_called()
        self.assertEqual(result, Problem("generation name is invalid", "Select a recorded generation, then retry."))

    def test_read_decision_facts_keeps_both_scripts_byte_stable(self) -> None:
        source_id, doc_id = "fictitious:source", "a" * 64
        facts = replace(DECISION_FACTS, cluster_id=2**63 - 1)
        with patch.object(self.host, "run", side_effect=(
            completed({"source_id": source_id, "doc_id": doc_id}),
            completed(_decision_row(doc_id, facts)),
        )) as run:
            result = pool_coordinates.read_decision_facts(self.name, {source_id}, self.context)

        self.assertEqual(result, {source_id: facts})
        manifest, opinions = run.call_args_list
        self.assertEqual(manifest.args[0], record.reader_argv(SIBLING))
        self.assertEqual(opinions.args[0], record.reader_argv(PRODUCTION))
        self.assertEqual(manifest.kwargs["input"], f"""\\set v_name '{self.name}'
\\set v_ids '["{source_id}"]'
SELECT row_to_json(manifest) FROM (
    SELECT source_id, doc_id FROM public.generation_documents
    WHERE gen_id = :'v_name' AND source_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY source_id
) AS manifest;
""")
        self.assertEqual(opinions.kwargs["input"], f"""\\set v_ids '["{doc_id}"]'
SELECT row_to_json(opinion) FROM (
    SELECT doc_id, cluster_id, court, docket, reporter_cites
    FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;
""")

    def test_decision_facts_read_turns_manifest_then_production_opinions_in_bounded_batches(self) -> None:
        known, shared, other, no_opinion, no_document = (f"fictitious:source-{index}" for index in range(5))
        known_doc, other_doc, missing_doc = "a" * 64, "b" * 64, "c" * 64
        other_facts = replace(DECISION_FACTS, cluster_id=3, docket=None)
        documents = {known: known_doc, shared: known_doc, other: other_doc, no_opinion: missing_doc}
        source_ids = set(documents) | {no_document}
        with (
            patch.object(pool_coordinates, "BATCH_SIZE", 1),
            patch.object(self.host, "run", side_effect=(
                completed(*({"source_id": source, "doc_id": doc} for source, doc in documents.items())),
                completed(
                    _decision_row(known_doc, DECISION_FACTS),
                    _decision_row(other_doc, other_facts),
                ),
            )) as run,
        ):
            result = pool_coordinates.read_decision_facts(self.name, source_ids, self.context)

        self.assertEqual(result, {known: DECISION_FACTS, shared: DECISION_FACTS, other: other_facts})
        reads = ((SIBLING, source_ids), (PRODUCTION, set(documents.values())))
        for call, (directory, ids) in zip(run.call_args_list, reads, strict=True):
            self.assertEqual(call.args[0], record.reader_argv(directory))
            self.assertNotIn(self.name, call.args[0])
            self.assertFalse(ids.intersection(call.args[0]))
            sql = call.kwargs["input"]
            batches = [
                json.loads(read_psql_set(line, "v_ids"))
                for line in sql.splitlines() if line.startswith("\\set v_ids ")
            ]
            self.assertEqual(batches, [[identifier] for identifier in sorted(ids)])
            self.assertEqual(sql.count("jsonb_array_elements_text(:'v_ids'::jsonb)"), len(batches))

    def test_decision_facts_skip_reads_without_source_or_document_ids(self) -> None:
        with patch.object(self.host, "run", return_value=completed()) as run:
            self.assertEqual(pool_coordinates.read_decision_facts(self.name, set(), self.context), {})
            run.assert_not_called()
            self.assertEqual(pool_coordinates.read_decision_facts(self.name, {"fictitious:missing"}, self.context), {})
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], record.reader_argv(SIBLING))

    def test_decision_facts_refuse_invalid_generation_before_any_read(self) -> None:
        with patch.object(self.host, "run") as run:
            result = pool_coordinates.read_decision_facts(SENTINEL, {"fictitious:source"}, self.context)
        run.assert_not_called()
        self.assertEqual(result, Problem("generation name is invalid", "Select a recorded generation, then retry."))

    def test_decision_facts_refuse_malformed_duplicate_and_unrequested_rows_on_both_stacks(self) -> None:
        source_id, doc_id, other_doc = "fictitious:source", "a" * 64, "b" * 64
        document = {"source_id": source_id, "doc_id": doc_id}
        opinion = _decision_row(doc_id, DECISION_FACTS)
        invalid_fields = {
            "cluster_id": (None, True, "2", 2.0, 0, -1, 2**63),
            "court": (SENTINEL, 1),
            "docket": (7,),
            "reporter_cites": ("1 Fict. Rep. 2", [1]),
        }
        cases = (
            ((), SIBLING, "generation manifest", (
                completed({"source_id": source_id}),
                completed({**document, "source_id": SENTINEL}),
                completed({**document, "doc_id": SENTINEL}),
                completed({**document, "doc_id": None}),
                completed({**document, "doc_id": True}),
                completed({**document, "extra": SENTINEL}),
                completed({**document, "source_id": "fictitious:unrequested"}),
                completed(document, {**document, "doc_id": other_doc}),
            )),
            ((completed(document),), PRODUCTION, "opinion decision facts", (
                completed({"doc_id": doc_id}),
                completed({**opinion, "doc_id": SENTINEL}),
                completed({**opinion, "extra": SENTINEL}),
                completed({**opinion, "decided_date": "2097-04-13"}),
                completed({**opinion, "decided_date_is_approximate": False}),
                completed({**opinion, "doc_id": other_doc}),
                completed(opinion, opinion),
                *(completed({key: value for key, value in opinion.items() if key != missing}) for missing in opinion),
                *(completed({**opinion, field: value}) for field, values in invalid_fields.items() for value in values),
            )),
        )
        for preceding, directory, label, outputs in cases:
            for index, output in enumerate(outputs):
                with (
                    self.subTest(label=label, index=index),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = pool_coordinates.read_decision_facts(self.name, {source_id}, self.context)
                    self.assert_problem(result, directory, f"{label} row is invalid")
                    self.assertEqual(run.call_count, len(preceding) + 1)

    def test_failed_decision_facts_reads_refuse_with_the_fix_for_the_queried_stack(self) -> None:
        source_id, doc_id = "fictitious:source", "a" * 64
        document = {"source_id": source_id, "doc_id": doc_id}
        opinion = _decision_row(doc_id, DECISION_FACTS)
        exit_code = 23
        for preceding, directory, label, row in (
            ((), SIBLING, "generation manifest", document),
            ((completed(document),), PRODUCTION, "opinion decision facts", opinion),
        ):
            for output, detail in (
                (OSError(SENTINEL), "could not run"),
                (completed(row, returncode=exit_code), f"failed (exit {exit_code})"),
            ):
                with (
                    self.subTest(label=label, detail=detail),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = pool_coordinates.read_decision_facts(self.name, {source_id}, self.context)
                    self.assert_problem(result, directory, f"{label} read {detail}")
                    self.assertEqual(run.call_count, len(preceding) + 1)

    def test_imports_stay_within_record_coordinates_context_and_host_seams(self) -> None:
        assert_import_boundary(self, pool_coordinates, {
            "gideon.evaluation", "gideon.evaluation.record", "gideon.evaluation.rankmetrics", "gideon.evaluation.results",
            "gideon.host", "gideon.host.index.sample", "gideon.host.render.worker", "gideon.host.report", "gideon.host.stack",
            "gideon.host.staging", "gideon.host.sysio", "gideon.host.worker",
        })


class PassageFactReads(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.name = turn_pool_reply()["generation"]["gen_id"]
        fixture = turn_pool_fixture("coordinates.json")
        self.chunks: dict[str, dict[str, Any]] = {
            row["chunk_id"]: {
                **row, "content_hash": hashlib.sha256(f"Fictitious passage {row['chunk_id']}".encode()).hexdigest(),
            }
            for row in fixture["chunks"]
        }
        self.manifest: dict[str, dict[str, Any]] = {row["doc_id"]: row for row in fixture["manifest"]}
        self.decided = date(2099, 1, 2)
        self.opinions: dict[str, dict[str, Any]] = {
            doc_id: {
                "doc_id": doc_id, "case_name": f"{SENTINEL} v. Example {ordinal}" if ordinal % 2 else None,
                "reporter_cites": ["3 Fiction 4", "7 Fiction 8"],
                "docket": "Fictitious docket" if ordinal % 2 == 0 else None,
                "court": "fictitious1", "decided_date": self.decided.isoformat(),
            }
            for ordinal, doc_id in enumerate(self.manifest)
        }

    def read(self, ids: set[str], turns_dir: Path = SIBLING) -> dict[str, pool_coordinates.PassageFacts | None] | Problem:
        return pool_coordinates.read_passage_facts(
            self.name, ids, self.host, production_dir=PRODUCTION, turns_dir=turns_dir,
        )

    def test_bounded_reads_join_chunk_hashes_manifest_and_opinions_on_both_stacks(self) -> None:
        batch_size = min(len(self.chunks), len(self.manifest)) // 2
        chunk_ids = set(self.chunks)
        document_ids = {chunk["doc_id"] for chunk in self.chunks.values()}
        self.assertLess(len(document_ids), len(chunk_ids))
        for turns_dir in (SIBLING, PRODUCTION):
            with (
                self.subTest(turns_dir=turns_dir),
                patch.object(pool_coordinates, "BATCH_SIZE", batch_size),
                patch.object(self.host, "run", side_effect=(
                    completed(*self.chunks.values()), completed(*self.manifest.values()), completed(*self.opinions.values()),
                )) as run,
            ):
                result = self.read(chunk_ids, turns_dir)

            reads = (
                (PRODUCTION, chunk_ids, "SELECT chunk_id, doc_id, char_start, char_end, content_hash FROM public.chunks"),
                (turns_dir, document_ids, "SELECT doc_id, source_id, canonical_text_sha256 FROM public.generation_documents"),
                (PRODUCTION, document_ids, "SELECT doc_id, case_name, reporter_cites, docket, court, decided_date FROM public.opinions"),
            )
            for call, (directory, ids, select) in zip(run.call_args_list, reads, strict=True):
                self.assertEqual(call.args[0], record.reader_argv(directory))
                sql = call.kwargs["input"]
                batches = [
                    json.loads(read_psql_set(line, "v_ids"))
                    for line in sql.splitlines() if line.startswith("\\set v_ids ")
                ]
                self.assertGreater(len(batches), 1)
                self.assertTrue(all(0 < len(batch) <= batch_size for batch in batches))
                self.assertEqual(Counter(key for batch in batches for key in batch), Counter(ids))
                self.assertEqual(sql.count(select), len(batches))
                self.assertEqual(sql.count("jsonb_array_elements_text(:'v_ids'::jsonb)"), len(batches))
                self.assertFalse(ids.intersection(call.args[0]))
                self.assertNotIn(self.name, call.args[0])
                generation = [line for line in sql.splitlines() if line.startswith("\\set v_name ")]
                self.assertEqual([read_psql_set(line, "v_name") for line in generation],
                                 [self.name] if "generation_documents" in select else [])

            assert isinstance(result, dict)
            self.assertEqual(result.keys(), self.chunks.keys())
            for chunk_id, chunk in self.chunks.items():
                doc_id = chunk["doc_id"]
                document, opinion = self.manifest[doc_id], self.opinions[doc_id]
                facts = result[chunk_id]
                self.assertEqual(facts, pool_coordinates.PassageFacts(
                    (document["source_id"], document["canonical_text_sha256"], chunk["char_start"], chunk["char_end"]),
                    chunk["content_hash"], opinion["case_name"], tuple(opinion["reporter_cites"]),
                    opinion["docket"], opinion["court"], self.decided,
                ))
                for sentinel in (SENTINEL, "Fiction 4", "Fictitious docket", opinion["court"], self.decided.isoformat()):
                    self.assertNotIn(sentinel, repr(facts))

    def test_missing_chunk_manifest_or_opinion_leaves_absence_for_that_id(self) -> None:
        by_document = {row["doc_id"]: row for row in self.chunks.values()}
        absent_chunk, absent_document, absent_opinion, held = list(by_document.values())[:4]
        ids = {row["chunk_id"] for row in (absent_chunk, absent_document, absent_opinion, held)}
        with patch.object(self.host, "run", side_effect=(
            completed(absent_document, absent_opinion, held),
            completed(self.manifest[absent_opinion["doc_id"]], self.manifest[held["doc_id"]]),
            completed(self.opinions[absent_document["doc_id"]], self.opinions[held["doc_id"]]),
        )):
            result = self.read(ids)

        assert isinstance(result, dict)
        self.assertEqual(result.keys(), ids)
        self.assertIsInstance(result[held["chunk_id"]], pool_coordinates.PassageFacts)
        self.assertTrue(all(result[row["chunk_id"]] is None for row in (absent_chunk, absent_document, absent_opinion)))

    def test_read_passage_facts_keeps_the_chunk_and_opinion_scripts_byte_stable(self) -> None:
        chunk_id, chunk = next(iter(self.chunks.items()))
        doc_id = chunk["doc_id"]
        with patch.object(self.host, "run", side_effect=(
            completed(chunk), completed(self.manifest[doc_id]), completed(self.opinions[doc_id]),
        )) as run:
            result = self.read({chunk_id})

        assert isinstance(result, dict)
        self.assertIsInstance(result[chunk_id], pool_coordinates.PassageFacts)
        chunk_call, _, opinion_call = run.call_args_list
        self.assertEqual(chunk_call.kwargs["input"], f"""\\set v_ids '["{chunk_id}"]'
SELECT row_to_json(chunk) FROM (
    SELECT chunk_id, doc_id, char_start, char_end, content_hash FROM public.chunks
    WHERE chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY chunk_id
) AS chunk;
""")
        self.assertEqual(opinion_call.kwargs["input"], f"""\\set v_ids '["{doc_id}"]'
SELECT row_to_json(opinion) FROM (
    SELECT doc_id, case_name, reporter_cites, docket, court, decided_date FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;
""")

    def test_passage_facts_are_limited_to_the_bound_pipeline(self) -> None:
        old_id, old_chunk = next(iter(self.chunks.items()))
        new_id = hashlib.sha256(b"Fictitious chunk on the newer pipeline").hexdigest()
        new_chunk = {**old_chunk, "chunk_id": new_id}
        doc_id = old_chunk["doc_id"]
        chunk_ids = {old_id, new_id}

        for pipeline, held, absent_id in (
            ("2099.7.1", old_chunk, new_id),
            ("2099.7.2", new_chunk, old_id),
        ):
            with (
                self.subTest(pipeline=pipeline),
                patch.object(self.host, "run", side_effect=(
                    completed(held), completed(self.manifest[doc_id]), completed(self.opinions[doc_id]),
                )) as run,
            ):
                result = pool_coordinates.read_passage_facts(
                    self.name, chunk_ids, self.host, production_dir=PRODUCTION, turns_dir=SIBLING, pipeline=pipeline,
                )

            assert isinstance(result, dict)
            self.assertEqual(result.keys(), chunk_ids)
            self.assertIsInstance(result[held["chunk_id"]], pool_coordinates.PassageFacts)
            self.assertIsNone(result[absent_id])
            chunk_call, manifest_call, opinion_call = run.call_args_list
            self.assertEqual(chunk_call.args[0], record.reader_argv(PRODUCTION))
            pipeline_bind, ids_bind, *_ = chunk_call.kwargs["input"].splitlines()
            self.assertEqual(read_psql_set(pipeline_bind, "v_pipeline"), pipeline)
            self.assertEqual(json.loads(read_psql_set(ids_bind, "v_ids")), sorted(chunk_ids))
            self.assertIn("AND pipeline = :'v_pipeline'", chunk_call.kwargs["input"])
            self.assertNotIn("v_pipeline", manifest_call.kwargs["input"] + opinion_call.kwargs["input"])

    def test_invalid_generation_and_empty_ids_skip_reads(self) -> None:
        with patch.object(self.host, "run", return_value=completed()) as run:
            self.assertEqual(self.read(set()), {})
            self.name = SENTINEL
            result = self.read(set(self.chunks))
            self.assertEqual(result, Problem("generation name is invalid", "Select a recorded generation, then retry."))
            run.assert_not_called()

    def test_malformed_duplicate_and_unrequested_rows_are_refused(self) -> None:
        chunk = next(iter(self.chunks.values()))
        doc_id = chunk["doc_id"]
        document, opinion = self.manifest[doc_id], self.opinions[doc_id]
        other = next(identifier for identifier in self.manifest if identifier != doc_id)
        cases = (
            ((), PRODUCTION, "pool chunk", (
                completed({name: value for name, value in chunk.items() if name != "content_hash"}),
                completed({**chunk, "content_hash": SENTINEL}), completed({**chunk, "char_start": True}),
                completed({**chunk, "extra": SENTINEL}),
                completed(next(row for row in self.chunks.values() if row != chunk)), completed(chunk, chunk),
            )),
            ((completed(chunk),), SIBLING, "generation manifest", (
                completed({**document, "source_id": SENTINEL}), completed(self.manifest[other]), completed(document, document),
            )),
            ((completed(chunk), completed(document)), PRODUCTION, "opinion caption", (
                completed({name: value for name, value in opinion.items() if name != "case_name"}),
                completed({**opinion, "case_name": True}), completed({**opinion, "docket": []}),
                completed({**opinion, "reporter_cites": SENTINEL}), completed({**opinion, "reporter_cites": [None]}),
                completed({**opinion, "court": SENTINEL}), completed({**opinion, "decided_date": None}),
                completed({**opinion, "decided_date": "2099-02-30"}),
                completed({**opinion, "decided_date": self.decided.isoformat().replace("-", "")}),
                completed({**opinion, "extra": SENTINEL}), completed(self.opinions[other]), completed(opinion, opinion),
            )),
        )
        for preceding, directory, label, outputs in cases:
            for index, output in enumerate(outputs):
                with (
                    self.subTest(label=label, index=index),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = self.read({chunk["chunk_id"]})
                self.assertEqual(result, Problem(
                    f"{label} row is invalid", f"Run {stack.logs_fix(directory, record.POSTGRES_SERVICE)}, then retry.",
                ))
                self.assertEqual(run.call_count, len(preceding) + 1)
                self.assertNotIn(SENTINEL, repr(result))

    def test_unavailable_and_nonzero_reads_refuse_with_their_record_fix(self) -> None:
        chunk = next(iter(self.chunks.values()))
        doc_id = chunk["doc_id"]
        rows = (chunk, self.manifest[doc_id], self.opinions[doc_id])
        stages = ((PRODUCTION, "pool chunk"), (SIBLING, "generation manifest"), (PRODUCTION, "opinion caption"))
        exit_code = 27
        for index, (directory, label) in enumerate(stages):
            for output, detail in (
                (OSError(SENTINEL), "could not run"),
                (completed(rows[index], returncode=exit_code), f"failed (exit {exit_code})"),
            ):
                with (
                    self.subTest(label=label, detail=detail),
                    patch.object(self.host, "run", side_effect=(*(completed(row) for row in rows[:index]), output)) as run,
                ):
                    result = self.read({chunk["chunk_id"]})
                self.assertEqual(result, Problem(
                    f"{label} read {detail}", f"Run {stack.logs_fix(directory, record.POSTGRES_SERVICE)}, then retry.",
                ))
                self.assertEqual(run.call_count, index + 1)


class ChunkIdReads(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.name = turn_pool_reply()["generation"]["gen_id"]
        fixture = turn_pool_fixture("coordinates.json")
        self.chunk = fixture["chunks"][0]
        self.document = next(row for row in fixture["manifest"] if row["doc_id"] == self.chunk["doc_id"])
        self.coordinate: Coordinates = (
            self.document["source_id"], self.document["canonical_text_sha256"],
            self.chunk["char_start"], self.chunk["char_end"],
        )

    def read(self, coordinates: set[Coordinates]) -> dict[Coordinates, str | None] | Problem:
        return pool_coordinates.read_chunk_ids(
            self.name, coordinates, self.host, production_dir=PRODUCTION, turns_dir=SIBLING,
        )

    def test_matches_the_manifest_hash_and_exact_span_and_takes_the_lowest_chunk_id(self) -> None:
        source_id, digest, start, end = self.coordinate
        stale_source, missing_source = "fictitious:stale-source", "fictitious:missing-source"
        other_digest = hashlib.sha256(b"Fictitious other canonical text").hexdigest()
        stale_document = {
            "source_id": stale_source, "doc_id": "e" * 64, "canonical_text_sha256": other_digest,
        }
        stale = (stale_source, digest, start, end)
        missing = (missing_source, digest, start, end)
        wrong_span = (source_id, digest, start, end + 1)
        low, high = "a" * 64, "b" * 64
        with patch.object(self.host, "run", side_effect=(
            completed(self.document, stale_document),
            completed({**self.chunk, "chunk_id": high}, {**self.chunk, "chunk_id": low}),
        )) as run:
            result = self.read({self.coordinate, stale, missing, wrong_span})

        self.assertEqual(result, {self.coordinate: low, stale: None, missing: None, wrong_span: None})
        manifest_call, chunk_call = run.call_args_list
        self.assertEqual(manifest_call.args[0], record.reader_argv(SIBLING))
        self.assertEqual(chunk_call.args[0], record.reader_argv(PRODUCTION))
        sources = json.dumps(sorted((source_id, stale_source, missing_source)), separators=(",", ":"))
        self.assertEqual(manifest_call.kwargs["input"], f"""\\set v_name '{self.name}'
\\set v_ids '{sources}'
SELECT row_to_json(manifest) FROM (
    SELECT source_id, doc_id, canonical_text_sha256 FROM public.generation_documents
    WHERE gen_id = :'v_name' AND source_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY source_id
) AS manifest;
""")
        doc_id = self.document["doc_id"]
        spans = json.dumps(sorted((f"{doc_id}:{start}:{end}", f"{doc_id}:{start}:{end + 1}")), separators=(",", ":"))
        self.assertEqual(chunk_call.kwargs["input"], f"""\\set v_ids '{spans}'
SELECT row_to_json(chunk) FROM (
    SELECT chunks.chunk_id, chunks.doc_id, chunks.char_start, chunks.char_end FROM public.chunks AS chunks
    JOIN (
        SELECT split_part(span, ':', 1) AS doc_id, split_part(span, ':', 2)::integer AS char_start,
            split_part(span, ':', 3)::integer AS char_end
        FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS span
    ) AS wanted USING (doc_id, char_start, char_end)
    ORDER BY chunks.chunk_id
) AS chunk;
""")

    def test_source_and_span_binds_are_bounded(self) -> None:
        batch_size = pool_coordinates.BATCH_SIZE
        digest = self.coordinate[1]
        manifest = [
            {"source_id": f"fictitious:source-{index}", "doc_id": f"{index:064x}", "canonical_text_sha256": digest}
            for index in range(batch_size + 1)
        ]
        chunks = [
            {"chunk_id": hashlib.sha256(row["doc_id"].encode()).hexdigest(),
             "doc_id": row["doc_id"], "char_start": 0, "char_end": 1}
            for row in manifest
        ]
        expected: dict[Coordinates, str] = {
            (document["source_id"], digest, 0, 1): str(chunk["chunk_id"])
            for document, chunk in zip(manifest, chunks, strict=True)
        }
        with patch.object(self.host, "run", side_effect=(completed(*manifest), completed(*chunks))) as run:
            result = self.read(set(expected))

        self.assertEqual(result, expected)
        requested = (
            sorted(row["source_id"] for row in manifest),
            sorted(f"{row['doc_id']}:0:1" for row in manifest),
        )
        for call, directory, ids in zip(run.call_args_list, (SIBLING, PRODUCTION), requested, strict=True):
            self.assertEqual(call.args[0], record.reader_argv(directory))
            sql = call.kwargs["input"]
            bindings = [
                json.loads(read_psql_set(line, "v_ids"))
                for line in sql.splitlines() if line.startswith("\\set v_ids ")
            ]
            self.assertEqual(bindings, [ids[:batch_size], ids[batch_size:]])
            self.assertEqual(sql.count("jsonb_array_elements_text(:'v_ids'::jsonb)"), len(bindings))
            self.assertFalse(set(ids).intersection(call.args[0]))
            self.assertNotIn(self.name, call.args[0])

    def test_empty_requests_and_unheld_sources_skip_unneeded_reads(self) -> None:
        source_id, _, start, end = self.coordinate
        changed = (source_id, hashlib.sha256(b"Fictitious changed text").hexdigest(), start, end)
        with patch.object(self.host, "run", return_value=completed(self.document)) as run:
            self.assertEqual(self.read(set()), {})
            run.assert_not_called()
            self.assertEqual(self.read({changed}), {changed: None})
            run.assert_called_once()

    def test_invalid_generation_refuses_before_reading(self) -> None:
        self.name = SENTINEL
        with patch.object(self.host, "run") as run:
            self.assertEqual(self.read({self.coordinate}), Problem("generation name is invalid", "Select a recorded generation, then retry."))
        run.assert_not_called()

    def test_malformed_duplicate_and_unrequested_rows_are_refused(self) -> None:
        invalid_json = subprocess.CompletedProcess(("fixture",), 0, SENTINEL, "")
        manifest, chunk = self.document, self.chunk
        cases = (
            ((), SIBLING, "generation manifest", (
                invalid_json, completed([manifest]), completed({**manifest, "extra": SENTINEL}),
                completed({**manifest, "doc_id": SENTINEL}), completed({**manifest, "source_id": SENTINEL}),
                completed({**manifest, "canonical_text_sha256": SENTINEL}),
                completed({**manifest, "source_id": "fictitious:unrequested"}),
                completed(manifest, {**manifest, "doc_id": "e" * 64}),
            )),
            ((completed(manifest),), PRODUCTION, "pool chunk", (
                invalid_json, completed([chunk]), completed({**chunk, "extra": SENTINEL}),
                completed({**chunk, "chunk_id": SENTINEL}), completed({**chunk, "doc_id": SENTINEL}),
                completed({**chunk, "char_start": True}), completed({**chunk, "char_start": -1}),
                completed({**chunk, "char_end": chunk["char_start"]}),
                completed({**chunk, "doc_id": "f" * 64}), completed({**chunk, "char_end": chunk["char_end"] + 1}),
                completed(chunk, chunk),
            )),
        )
        for preceding, directory, label, outputs in cases:
            for index, output in enumerate(outputs):
                with (
                    self.subTest(label=label, index=index),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = self.read({self.coordinate})
                    self.assertEqual(result, Problem(
                        f"{label} row is invalid", f"Run {stack.logs_fix(directory, record.POSTGRES_SERVICE)}, then retry.",
                    ))
                    self.assertNotIn(SENTINEL, repr(result))
                    self.assertEqual(run.call_count, len(preceding) + 1)

    def test_failed_reads_refuse_with_the_fix_for_the_queried_stack(self) -> None:
        exit_code = 23
        for preceding, directory, label, row in (
            ((), SIBLING, "generation manifest", self.document),
            ((completed(self.document),), PRODUCTION, "pool chunk", self.chunk),
        ):
            for output, detail in (
                (OSError(SENTINEL), "could not run"),
                (completed(row, returncode=exit_code), f"failed (exit {exit_code})"),
            ):
                with (
                    self.subTest(label=label, detail=detail),
                    patch.object(self.host, "run", side_effect=(*preceding, output)) as run,
                ):
                    result = self.read({self.coordinate})
                    self.assertEqual(result, Problem(
                        f"{label} read {detail}", f"Run {stack.logs_fix(directory, record.POSTGRES_SERVICE)}, then retry.",
                    ))
                    self.assertEqual(run.call_count, len(preceding) + 1)


class PassageCaptions(unittest.TestCase):
    def test_caption_matches_the_worker_with_missing_parts_and_whitespace(self) -> None:
        opinion = replace(
            opinion_for(), case_name="  Fictitious\tName\n v.  Example ",
            reporter_cites=("3\tFiction   4", "", "  7 Fiction\n8 "), docket="  Fictitious\tDocket\n 1 ",
        )
        coordinate = ("fictitious:opinion", hashlib.sha256(b"Fictitious canonical text").hexdigest(), 0, 1)
        content_hash = hashlib.sha256(b"F").hexdigest()
        for case in (opinion, replace(opinion, case_name=None), replace(opinion, docket=None)):
            with self.subTest(has_name=case.case_name is not None, has_docket=case.docket is not None):
                facts = pool_coordinates.PassageFacts(
                    coordinate, content_hash, case.case_name, case.reporter_cites, case.docket, case.court, case.decided_date,
                )
                self.assertEqual(pool_coordinates.caption_for(facts), lexical.caption_for(case))
