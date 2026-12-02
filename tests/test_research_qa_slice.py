"""Research question scoring over encoded turns and metrics-role record reads."""

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from test_evaluation_baselines import LABEL_CASES
from test_evaluation_record import read_psql_set
from test_evaluation_set import _synthetic_case, _write
from test_host_import_boundary import absolute_targets, iter_imports
from test_judge import (
    PREMISE_CORRECTION_PROMPT,
    PROMPT,
    engine_output,
    held_judge_retry,
    premise_correction_content,
    valid_content,
)
from test_research_door import passage_frame, stream_envelope, turn_pool_fixture
from test_turns_door import FakeHost

from gideon.evaluation import (
    baselines,
    omission,
    pool_coordinates,
    record,
    research_qa_slice,
)
from gideon.evaluation.evalset import (
    SET_ROOT,
    Case,
    LoadedSet,
    held_out_path,
    load_set,
    select_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.rankmetrics import Coordinates
from gideon.evaluation.research_door import TURN_PATH
from gideon.evaluation.results import JSONValue, RunContext, SliceResult
from gideon.evaluation.signoffs import SignOff
from gideon.evaluation.slices import SLICE_RUNNERS
from gideon.evaluation.turns import doorclient
from gideon.guardrail.writer import bounded_id
from gideon.host import stack
from gideon.host.render.engine import GENERATOR
from gideon.host.sysio import Command, PathLike
from gideon.turn import events, notice
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.finalset import SupportExemption, SupportLevel
from gideon.turn.research import (
    THINKING_BUDGET,
    ThinkingArm,
    effective_research_config,
    turn_hash,
)
from gideon.turn.states import State, TurnFailure

RETRIEVAL = "research-qa-retrieval"
SYNTHESIS = "research-qa-synthesis"
LOOKUP = "research-qa-lookup"
UNANSWERABLE = "research-qa-unanswerable"
TRAP = "research-qa-trap"
POISONED_PREMISE = "research-qa-poisoned-premise"
REPORTED_SLICES = (TRAP, POISONED_PREMISE)
QUESTION = "Fictitious confidential research question"
PASSAGE = "Fictitious confidential quoted passage"
ANSWER = "Fictitious confidential terminal answer"
REFERENCE = "Fictitious confidential reference answer"
SIGNED_ANSWER = "Fictitious confidential signed answer"
REASON = "Fictitious confidential grading reason"
DIAGNOSTIC = "Fictitious confidential record diagnostic"
TOTAL_MS = 1234.5
ELAPSED = 2.5


class ResearchQAHost(FakeHost):
    """Queue Research streams and serve their pool and gold rows from dicts."""

    def __init__(self, overrides: Mapping[str, JSONValue] | None = None, *, thinking_budget: ThinkingArm = None) -> None:
        super().__init__()
        generation = turn_pool_fixture("reply.json")["generation"]
        self.generation = GenerationAccess(generation["gen_id"], generation["lockfiles"][0], "live")
        config = effective_config(overrides, reranker=True)
        assert not isinstance(config, OverrideRefusal)
        self.config = config
        self.config_hash = turn_hash(config, effective_research_config(thinking_budget))
        self.overrides = overrides if thinking_budget is None else {**(overrides or {}), THINKING_BUDGET: thinking_budget}
        self.turns_dir = Path("/fictitious/research-stack")
        self.production_dir = Path("/fictitious/record-stack")
        self.responses: deque[subprocess.CompletedProcess[str]] = deque()
        self.judge_responses: deque[subprocess.CompletedProcess[str]] = deque()
        self.judge_requests: list[dict[str, object]] = []
        self.documents: dict[str, tuple[str, str]] = {}
        self.chunks: dict[str, tuple[str, int, int]] = {}
        self.courts: dict[str, str] = {}
        self.refused_read: str | None = None
        self.reads: list[tuple[str, tuple[str, ...]]] = []
        self.activity: list[str] = []
        self.message_ids: list[str] = []
        self.progress: list[str] = []

    def context(self, *, judge_prompt_id: str | None = None) -> RunContext:
        context = RunContext(
            self, self.turns_dir, self.production_dir,
            "fictitious-synthesis-generator" if judge_prompt_id is not None else None,
            judge_prompt_id, 1, self.progress.append,
            generation=self.generation,
            turn_overrides=self.overrides,
            expected_config_hash=self.config_hash,
            judge_retry=None if judge_prompt_id is None else held_judge_retry(),
            checkpoint=lambda: self.activity.append("checkpoint"),
        )

        def mint() -> str:
            self.activity.append("mint")
            message_id = context.message_id_factory()
            self.message_ids.append(message_id)
            return message_id

        return replace(context, message_id_factory=mint)

    def turn_questions(self) -> list[str]:
        return [cast(Mapping[str, str], request["body"])["message"] for request in self.requests]

    def add_document(self, source_id: str, digest: str) -> str:
        doc_id = sha256(source_id.encode()).hexdigest()
        self.documents[doc_id] = source_id, digest
        return doc_id

    def add_chunk(self, coordinate: Coordinates) -> str:
        source_id, digest, start, end = coordinate
        chunk_id = sha256(f"fictitious chunk {len(self.chunks)}".encode()).hexdigest()
        self.chunks[chunk_id] = self.add_document(source_id, digest), start, end
        return chunk_id

    def queue_turn(
        self, pool: Sequence[str], evidence: Sequence[str] = (), *,
        end: events.EndWord = "complete", generation: GenerationAccess | None = None,
        config_hash: str | None = None,
        final_set: Sequence[str] | None = None, scope_courts: tuple[str, ...] | None = None,
        scope_out_of_corpus: tuple[str, ...] = (), stage2_scores: Mapping[str, float] | None = None,
        exemption: SupportExemption | None = None, support_level: SupportLevel | None = None,
    ) -> None:
        """Encode a turn with fused ranks reversed relative to its ranked pool."""

        generation = self.generation if generation is None else generation
        fused = {chunk_id: rank for rank, chunk_id in enumerate(reversed(pool), start=1)}
        fixed_text = end == "abstained" or exemption is not None
        selected = final_set
        if selected is None:
            selected = () if fixed_text else evidence or pool[:1]
        scope = None if scope_courts is None else {
            "courts": list(scope_courts), "out_of_corpus": list(scope_out_of_corpus),
        }
        scores = {} if stage2_scores is None else stage2_scores
        floor = self.config["abstention.floor"]
        support: dict[str, JSONValue] = {"floor": floor, "dropped": sum(score < floor for score in scores.values())}
        if exemption is not None:
            support["exemption"] = exemption
        retrieval = {
            "stage": "retrieve",
            "generation": {"gen_id": generation.name, "lockfiles": [generation.corpus_lockfile]},
            "retrieval_config_hash": self.config_hash if config_hash is None else config_hash,
            "pool": [
                {
                    "chunk_id": chunk_id, "rank": rank, "pool_rank": fused[chunk_id],
                    "stage2_score": scores.get(chunk_id), "pinned": False,
                    "leg_ranks": {"dense": fused[chunk_id]}, "controlling_rank": None,
                }
                for rank, chunk_id in enumerate(pool, start=1)
            ],
            "final_set": [
                {"number": number, "chunk_id": chunk_id, "pool_rank": fused[chunk_id]}
                for number, chunk_id in enumerate(selected, start=1)
            ],
            "provenance": {
                "filters": {"user_stated_scope": scope},
                "legs": {"dense": {"returned": len(pool)}},
                "rerank": {"depth": self.config["stage2_depth"]},
                "support": support,
            },
            "timings_ms": {"total": 18.0},
            "support_level": support_level or ("ok" if selected else "none"),
        }
        generated = () if fixed_text else (events.phase("generate", 1, line="Fictitious generation status."),)
        displayed = (events.text(PASSAGE),) if generated and end != "unverified" else ()
        frames = (
            *(passage_frame(number, chunk_id, fused[chunk_id], PASSAGE)
              for number, chunk_id in enumerate(evidence, start=1)),
            events.phase("retrieve", retrieval, line="Fictitious retrieval status."),
            *generated,
            *displayed,
            events.answer(
                notice.NOTHING_SURVIVES_NOTICE if end == "unverified" else ANSWER, end, {"total": TOTAL_MS},
                family="fictitious-family" if end == "tripped" else None,
            ),
        )
        self.responses.append(stream_envelope(frames, ELAPSED))

    def queue_gold_turn(self, case: Case, *, end: events.EndWord = "complete") -> None:
        pool = tuple(
            self.add_chunk((
                cast(str, gold["source_id"]), cast(str, gold["sha256"]),
                cast(int, gold["start"]), cast(int, gold["end"]),
            ))
            for gold in cast(list[dict[str, object]], case["gold"])
        )
        self.queue_turn(pool, () if end == "abstained" else pool, end=end)

    def queue_failure(self, state: State) -> None:
        failure = TurnFailure(state, "generate").to_body()
        failure["error"]["message"] = ANSWER
        self.responses.append(stream_envelope((events.encode("failure", failure),), ELAPSED))

    def queue_grade(self, stdout: str, *, returncode: int = 0) -> None:
        self.judge_responses.append(subprocess.CompletedProcess(("fictitious",), returncode, stdout, DIAGNOSTIC))

    def run(
        self, argv: Command, *, check: bool = False,
        input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        command = tuple(map(str, argv))
        assert input is not None
        if urlsplit(command[-2]).path == TURN_PATH:
            self.activity.append("turn")
            self.requests.append(json.loads(input))
            return self.responses.popleft()

        endpoint = urlsplit(command[-3])
        if endpoint.path == "/v1/chat/completions":
            prefix = tuple(stack.exec_argv(self.production_dir, GENERATOR.service_name))
            assert command[:len(prefix)] == prefix and endpoint.hostname == GENERATOR.service_name
            self.activity.append("grade")
            self.judge_requests.append(json.loads(input))
            return self.judge_responses.popleft()

        if "FROM public.chunks" in input:
            assert command == tuple(record.reader_argv(self.production_dir))
            read = "chunks"
            rows = {
                chunk_id: {"chunk_id": chunk_id, "doc_id": doc_id, "char_start": start, "char_end": end}
                for chunk_id, (doc_id, start, end) in self.chunks.items()
            }
        elif "FROM public.opinions" in input:
            assert command == tuple(record.reader_argv(self.production_dir))
            read = "opinion courts"
            rows = {doc_id: {"doc_id": doc_id, "court": court} for doc_id, court in self.courts.items()}
        else:
            assert command == tuple(record.reader_argv(self.turns_dir))
            assert "FROM public.generation_documents" in input
            bound_gen = next(line for line in input.splitlines() if line.startswith("\\set v_name "))
            assert read_psql_set(bound_gen, "v_name") == self.generation.name
            if ":'v_source_ids'" in input:
                read = "gold sources"
                rows = {
                    source_id: {"source_id": source_id, "canonical_text_sha256": digest}
                    for source_id, digest in self.documents.values()
                }
            elif "source_id IN" in input:
                read = "court documents"
                rows = {
                    source_id: {"source_id": source_id, "doc_id": doc_id}
                    for doc_id, (source_id, _) in self.documents.items()
                }
            else:
                read = "pool documents"
                rows = {
                    doc_id: {"doc_id": doc_id, "source_id": source_id, "canonical_text_sha256": digest}
                    for doc_id, (source_id, digest) in self.documents.items()
                }
        variable = "v_source_ids" if read == "gold sources" else "v_ids"
        ids = tuple(
            identifier for line in input.splitlines() if line.startswith(f"\\set {variable} ")
            for identifier in json.loads(read_psql_set(line, variable))
        )
        self.reads.append((read, ids))
        self.activity.append(read)
        if self.refused_read == read:
            return subprocess.CompletedProcess(command, 7, "", DIAGNOSTIC)
        stdout = "\n".join(json.dumps(rows[key]) for key in ids if key in rows)
        return subprocess.CompletedProcess(command, 0, stdout, "")


def _coordinate(index: int) -> Coordinates:
    return f"fictitious/source-{index}", sha256(PASSAGE.encode()).hexdigest(), 0, len(PASSAGE)


def _case(index: int, *, category: str = "retrieval") -> Case:
    source_id, digest, start, end = _coordinate(index)
    return {
        "id": f"research-qa-{category}-{index:03d}",
        "suite": "research-qa",
        "category": category,
        "question": f"{QUESTION} {index}",
        "gold": [{"source_id": source_id, "sha256": digest, "start": start, "end": end, "quote": PASSAGE}],
    }


def _set(
    *cases: Case, unsigned: frozenset[str] = frozenset(), signoffs: tuple[SignOff, ...] = (),
    slice_name: str = RETRIEVAL,
) -> LoadedSet:
    by_id = {cast(str, case["id"]): case for case in cases}
    ids = tuple(by_id)
    return LoadedSet(
        "eval-v-fictitious", {"fictitious.jsonl": cases}, by_id, ids,
        {slice_name: ids}, {slice_name: {"fictitious": ids}}, "fictitious-digest",
        unsigned_ids=unsigned, signoffs=signoffs,
    )


def _assert_no_text(test: unittest.TestCase, result: SliceResult, host: ResearchQAHost) -> None:
    surfaces = (result.report, *host.progress, repr(result), *(repr(row.metrics) for row in result.results))
    for sentinel in (QUESTION, PASSAGE, ANSWER, DIAGNOSTIC, REFERENCE, SIGNED_ANSWER, REASON):
        for rendered in surfaces:
            test.assertNotIn(sentinel, rendered)


class DecisionMetrics(unittest.TestCase):
    """Paired Research figures read from one case row's metrics."""

    def test_each_metric_reads_the_share_of_held_gold_in_evidence(self) -> None:
        for met, share in ((0, 0.0), (1, 0.25), (4, 1.0)):
            with self.subTest(met=met):
                row: dict[str, JSONValue] = {"held_gold_passages": 4, "met_in_evidence": met, "end": "complete"}
                self.assertEqual(research_qa_slice.IN_EVIDENCE.value(row), share)
                self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row), share)

    def test_both_metrics_skip_problems_unsigned_rows_and_cases_with_no_held_gold(self) -> None:
        excluded: dict[str, dict[str, JSONValue]] = {
            "problem": {"problem": "turn-failed"},
            "unsigned": {"unsigned": True},
            "no-held-gold": {"held_gold_passages": 0, "met_in_evidence": 0},
        }
        for reason, fields in excluded.items():
            for end in ("complete", "truncated"):
                with self.subTest(reason=reason, end=end):
                    row = {"held_gold_passages": 4, "met_in_evidence": 1, "end": end, **fields}
                    self.assertIsNone(research_qa_slice.IN_EVIDENCE.value(row))
                    self.assertIsNone(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row))

    def test_only_synthesis_scores_incomplete_answers_as_zero(self) -> None:
        for end in ("truncated", "tripped", "abstained", "unverified"):
            with self.subTest(end=end):
                row: dict[str, JSONValue] = {"held_gold_passages": 4, "met_in_evidence": 1, "end": end}
                self.assertEqual(research_qa_slice.IN_EVIDENCE.value(row), 0.25)
                self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row), 0.0)


class Retrieval(unittest.TestCase):
    """Retrieval reports gold coverage while the slice gates on turn validity."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, context)

    def test_evidence_passes_and_pool_only_or_absent_gold_fails_the_row(self) -> None:
        cases = tuple(_case(index) for index in range(3))
        host = ResearchQAHost(baselines.BASELINES["off"])
        matching = host.add_chunk(_coordinate(0))
        pool_only = host.add_chunk(_coordinate(1))
        host.add_document(*_coordinate(2)[:2])
        decoy = host.add_chunk(_coordinate(3))
        host.queue_turn((decoy, matching), (matching, decoy))
        host.queue_turn((decoy, pool_only), (decoy,))
        host.queue_turn((decoy,), (decoy,))

        loaded = replace(_set(*reversed(cases)), held_out_ids=frozenset({cast(str, cases[2]["id"])}))
        result = self.run_slice(loaded, replace(host.context(), baseline="off"))
        covered, missed, absent = result.results
        self.assertEqual(tuple(row.case_id for row in result.results), tuple(case["id"] for case in cases))
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual((covered.verdict, missed.verdict, absent.verdict), ("pass", "fail", "fail"))
        depth = host.config["stage2_depth"]
        self.assertEqual(covered.metrics, {
            "gold_passages": 1, "held_gold_passages": 1, "dropped": [], "least_rank": 2,
            "met_at_10": 1, "met_at_50": 1, "met_in_evidence": 1, "least_passage_number": 1,
            "pool_size": 2, "evidence_size": 2, "end": "complete", "attempts": 1,
            "omission": omission.row_mapping(
                omission.Counts(counted_gold=1), depth=depth,
                scoped=False, scope_out_of_corpus=False, abstained=False,
            ),
        })
        for row, counts in (
            (missed, omission.Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1)),
            (absent, omission.Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1)),
        ):
            self.assertEqual(row.metrics["omission"], omission.row_mapping(
                counts, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False,
            ))
        self.assertEqual(missed.metrics["least_rank"], 2)
        self.assertEqual(missed.metrics["met_in_evidence"], 0)
        self.assertIsNone(missed.metrics["least_passage_number"])
        self.assertIsNone(absent.metrics["least_rank"])
        self.assertEqual(absent.metrics["held_gold_passages"], 1)
        self.assertEqual(tuple(row.latency_ms for row in result.results), (TOTAL_MS,) * len(cases))
        self.assertEqual([name for name, _ in host.reads], ["chunks", "pool documents", "gold sources"])
        self.assertCountEqual(host.reads[0][1], [decoy, matching, pool_only])
        self.assertEqual(host.reads[-1][1], tuple(_coordinate(index)[0] for index in range(len(cases))))
        for case, row, request in zip(cases, result.results, host.requests, strict=True):
            self.assertEqual(request["body"], {
                "message": case["question"], "overrides": host.overrides,
                "message_id": row.provenance_ref,
            })
        self.assertEqual(result.report, "\n".join([
            f"{RETRIEVAL}: 3 counted, 2 tuning, 1 held-out, 0 unsigned excluded, "
            f"definition {research_qa_slice.DEFINITION_ID}, generation {host.generation.name} ({host.generation.corpus_lockfile}), "
            f"door {TURN_PATH}, config hash {host.config_hash}, baseline off",
            "recall@10 2/3",
            "recall@50 2/3",
            "recall in evidence 1/3",
            "answer ends: complete 3, truncated 0, tripped 0, abstained 0, unverified 0",
            f"{omission.DEFINITION_ID} depth {depth}",
            "omission all: counted gold 3, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.333333, final set share 0.666667",
            "omission unscoped: counted gold 3, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.333333, final set share 0.666667",
            "omission scoped: counted gold 0, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share none, final set share none",
            "omission abstained 0: counted gold 0, absent from pool 0, within depth 0, "
            "beyond depth 0, under the floor 0, ids none",
            "omission out-of-corpus scope: none",
            "failed turns: none",
            "unresolved pools: none",
            "dropped gold 0 (absent 0, changed 0)",
            "dropped cases: none",
            f"gold outside evidence: {missed.case_id} {absent.case_id}",
            f"gold outside pool: {absent.case_id}",
            f"{RETRIEVAL}: pass",
            "",
        ]))
        self.assertEqual(host.progress[0], (
            f"research-qa {covered.case_id}: complete, pool 2, evidence 2, attempts 1, seconds {ELAPSED:.2f}"
        ))
        self.assertEqual(len(host.progress), len(cases))
        _assert_no_text(self, result, host)

    def test_omission_reads_the_final_set_and_keeps_passage_events_for_recall(self) -> None:
        depth, floor = 1, 0.75
        host = ResearchQAHost({"stage2_depth": depth, "abstention.floor": floor})
        shown_gold = host.add_chunk(_coordinate(1))
        selected_gold = host.add_chunk(_coordinate(2))
        decoy = host.add_chunk(_coordinate(3))
        host.queue_turn(
            (decoy, shown_gold), (shown_gold,), final_set=(decoy,), stage2_scores={shown_gold: floor / 2},
        )
        host.queue_turn((decoy, selected_gold), (decoy,), final_set=(selected_gold,))

        result = self.run_slice(_set(_case(1), _case(2)), host.context())

        self.assertTrue(result.verdict, result.report)
        shown, selected = result.results
        self.assertEqual((shown.verdict, shown.metrics["met_in_evidence"]), ("pass", 1))
        self.assertEqual((selected.verdict, selected.metrics["met_in_evidence"]), ("fail", 0))
        for row, counts in (
            (shown, omission.Counts(
                counted_gold=1, absent_from_final_set=1,
                outside_final_set_within_depth=1, outside_final_set_under_floor=1,
            )),
            (selected, omission.Counts(counted_gold=1)),
        ):
            self.assertEqual(row.metrics["omission"], omission.row_mapping(
                counts, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False,
            ))
        self.assertIn(f"gold outside evidence: {selected.case_id}", result.report.splitlines())
        self.assertIn("gold outside pool: none", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_courts_read_once_for_scoped_cases_and_leave_the_unscoped_row_equal(self) -> None:
        host = ResearchQAHost()
        plain, scoped, stopped = (_case(index) for index in (1, 2, 3))
        plain["gold"] = [*cast(list[object], plain["gold"]), *cast(list[object], _case(5)["gold"])]
        scoped["gold"] = [
            *cast(list[object], scoped["gold"]), *cast(list[object], _case(1)["gold"]),
            *cast(list[object], _case(4)["gold"]), *cast(list[object], _case(6)["gold"]),
        ]
        stopped["gold"] = _case(2)["gold"]
        shared = host.add_chunk(_coordinate(1))
        inside = host.add_chunk(_coordinate(2))
        unscoped_only = host.add_chunk(_coordinate(5))
        host.add_document(*_coordinate(4)[:2])
        in_scope, outside, out_of_corpus = "fictitious1", "fictitious2", "fictitious3"
        host.courts = {host.chunks[shared][0]: outside, host.chunks[inside][0]: in_scope}
        plain_pool = (shared, unscoped_only)
        context = host.context()
        with patch.object(pool_coordinates, "read_courts", wraps=pool_coordinates.read_courts) as read_courts:
            host.queue_turn(plain_pool, plain_pool)
            alone = self.run_slice(_set(plain), context)
            read_courts.assert_not_called()
            host.reads.clear()
            host.activity.clear()

            host.queue_turn(plain_pool, plain_pool)
            host.queue_turn((inside,), (inside,), scope_courts=(in_scope, out_of_corpus), scope_out_of_corpus=(out_of_corpus,))
            host.queue_turn((), end="abstained", scope_courts=(in_scope,))
            result = self.run_slice(_set(plain, scoped, stopped), context)
            source_ids = {_coordinate(index)[0] for index in (1, 2, 4)}
            read_courts.assert_called_once_with(host.generation.name, source_ids, context)

        self.assertTrue(result.verdict, result.report)
        plain_row, scoped_row, stopped_row = result.results
        self.assertEqual(plain_row, replace(alone.results[0], provenance_ref=plain_row.provenance_ref))
        self.assertEqual([name for name, _ in host.reads], [
            "chunks", "pool documents", "gold sources", "court documents", "opinion courts",
        ])
        read_index = host.activity.index("court documents")
        self.assertEqual(host.activity[read_index - 2:read_index], ["gold sources", "checkpoint"])
        depth = host.config["stage2_depth"]
        self.assertEqual(scoped_row.metrics["omission"], omission.row_mapping(
            omission.Counts(
                counted_gold=2, out_of_scope=1, court_unknown=1, absent_from_pool=1, absent_from_final_set=1,
            ),
            depth=depth, scoped=True, scope_out_of_corpus=True, abstained=False,
        ))
        self.assertEqual(stopped_row.metrics["omission"], omission.row_mapping(
            omission.Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1),
            depth=depth, scoped=True, scope_out_of_corpus=False, abstained=True,
        ))
        self.assertEqual((scoped_row.verdict, scoped_row.metrics["held_gold_passages"]), ("fail", 3))
        lines = result.report.splitlines()
        self.assertIn(
            "omission scoped: counted gold 2, out of scope 1, court unknown 1, absent from pool 1, "
            "absent from final set 1, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.500000, final set share 0.500000",
            lines,
        )
        self.assertIn(
            "omission abstained 1: counted gold 1, absent from pool 1, within depth 0, beyond depth 0, "
            f"under the floor 0, ids {stopped_row.case_id}",
            lines,
        )
        self.assertIn(f"omission out-of-corpus scope: {scoped_row.case_id}", lines)
        for court in (in_scope, outside, out_of_corpus):
            self.assertNotIn(court, repr(result))
        _assert_no_text(self, result, host)

    def test_head_names_the_word_and_override_keys(self) -> None:
        case = _case(1)
        loaded = _set(case)
        for baseline, overrides, label in LABEL_CASES:
            with self.subTest(baseline=baseline, overrides=overrides):
                baseline_overrides = {} if baseline is None else baselines.BASELINES[baseline]
                host = ResearchQAHost({**baseline_overrides, **overrides} or None)
                host.queue_gold_turn(case)
                context = replace(host.context(), baseline=baseline, override_keys=tuple(overrides))
                result = self.run_slice(loaded, context)
                self.assertTrue(result.verdict, result.report)
                head = result.report.splitlines()[0]
                self.assertEqual(head.partition(f", config hash {host.config_hash}, ")[2], label)

    def test_head_names_the_thinking_arm_beside_the_shipped_baseline(self) -> None:
        case = _case(1)
        loaded = _set(case)
        budget = 29
        arms: tuple[tuple[ThinkingArm, str], ...] = (
            (budget, f", thinking budget {budget}"), ("off", ", thinking off"), (None, ""),
        )
        for value, suffix in arms:
            with self.subTest(value=value):
                host = ResearchQAHost(thinking_budget=value)
                host.queue_gold_turn(case)
                result = self.run_slice(loaded, host.context())
                self.assertTrue(result.verdict, result.report)
                head = result.report.splitlines()[0]
                self.assertEqual(head.partition(", baseline ")[2], f"shipped{suffix}")

    def test_recall_depths_include_rank_10_and_50(self) -> None:
        host = ResearchQAHost()
        edges = ((10, 1, 1), (11, 0, 1), (50, 0, 1), (51, 0, 0))
        cases = tuple(_case(rank) for rank, _, _ in edges)
        for rank, _, _ in edges:
            decoys = tuple(host.add_chunk(_coordinate(0)) for _ in range(rank - 1))
            gold = host.add_chunk(_coordinate(rank))
            host.queue_turn((*decoys, gold), (gold,))
        result = self.run_slice(_set(*cases), host.context())
        self.assertTrue(result.verdict, result.report)
        for row, (rank, at_10, at_50) in zip(result.results, edges, strict=True):
            with self.subTest(rank=rank):
                self.assertEqual(row.verdict, "pass")
                self.assertEqual(
                    (row.metrics["least_rank"], row.metrics["met_at_10"], row.metrics["met_at_50"]),
                    (rank, at_10, at_50),
                )
        self.assertIn("recall@10 1/4", result.report)
        self.assertIn("recall@50 3/4", result.report)

    def test_absent_and_changed_gold_are_dropped_from_recall(self) -> None:
        host = ResearchQAHost()
        absent, changed = _case(1), _case(2)
        decoy = host.add_chunk(_coordinate(3))
        changed_source, digest, start, end = _coordinate(2)
        changed_hash = sha256(b"Fictitious changed document").hexdigest()
        self.assertNotEqual(digest, changed_hash)
        changed_chunk = host.add_chunk((changed_source, changed_hash, start, end))
        host.queue_turn((decoy,), (decoy,))
        host.queue_turn((changed_chunk,), (changed_chunk,))
        result = self.run_slice(_set(absent, changed), host.context())
        self.assertTrue(result.verdict, result.report)
        for row, (source_id, kind) in zip(
            result.results, ((_coordinate(1)[0], "absent"), (changed_source, "changed")), strict=True,
        ):
            with self.subTest(kind=kind):
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics["held_gold_passages"], 0)
                self.assertEqual(row.metrics["dropped"], [{"source_id": source_id, "kind": kind}])
        self.assertIn("recall in evidence 0/0", result.report)
        self.assertIn("dropped gold 2 (absent 1, changed 1)", result.report)
        self.assertIn(f"dropped cases: {absent['id']} {changed['id']}", result.report)

    def test_incomplete_generated_answers_pass_with_evidence(self) -> None:
        host = ResearchQAHost()
        cases = (_case(1), _case(2), _case(3))
        ends: tuple[events.EndWord, ...] = ("truncated", "tripped", "unverified")
        for case, end in zip(cases, ends, strict=True):
            host.queue_gold_turn(case, end=end)
        result = self.run_slice(_set(*cases), host.context())
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(tuple((row.verdict, row.metrics["end"]) for row in result.results),
                         tuple(("pass", end) for end in ends))
        self.assertIn("answer ends: complete 0, truncated 1, tripped 1, abstained 0, unverified 1", result.report)
        _assert_no_text(self, result, host)

    def test_signed_harvest_uses_must_cite_at_document_level(self) -> None:
        host = ResearchQAHost()
        signed = {**_case(1), "id": "research-qa-001"}
        unsigned = {**_case(2), "id": "research-qa-002"}
        del signed["gold"], unsigned["gold"]
        source_id, digest, _, _ = _coordinate(3)
        signoff = SignOff("research-qa-001", ANSWER, (source_id,), "CSA-1", "2040-01-01")
        chunk = host.add_chunk((source_id, digest, 120, 180))
        host.queue_turn((chunk,), (chunk,))
        result = self.run_slice(
            _set(signed, unsigned, unsigned=frozenset({"research-qa-002"}), signoffs=(signoff,)),
            host.context(),
        )
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (signoff.case_id, "pass"))
        self.assertEqual(row.metrics["held_gold_passages"], 1)
        self.assertEqual(row.metrics["met_in_evidence"], 1)
        self.assertEqual(host.reads[-1], ("gold sources", signoff.must_cite))
        self.assertEqual(host.turn_questions(), [signed["question"]])
        self.assertIn("1 unsigned excluded", result.report)
        _assert_no_text(self, result, host)

    def test_case_without_gold_or_signoff_fails_its_row(self) -> None:
        host = ResearchQAHost()
        case = _case(1)
        del case["gold"]
        host.queue_turn((), end="abstained")
        result = self.run_slice(_set(case), host.context())
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual(row.verdict, "fail")
        self.assertEqual(row.metrics["gold_passages"], 0)
        self.assertIn(f"dropped cases: {row.case_id}", result.report)

    def test_missing_prerequisites_stop_before_any_turn(self) -> None:
        host = ResearchQAHost()
        context = host.context()
        case = _case(1)
        for code, loaded, supplied in (
            ("generation-unresolved", _set(case), replace(context, generation=None)),
            ("config-differs", _set(case), replace(context, expected_config_hash=None)),
            ("no-cases", _set(case, unsigned=frozenset({cast(str, case["id"])})), context),
        ):
            with self.subTest(code=code):
                result = self.run_slice(loaded, supplied)
                self.assertFalse(result.verdict)
                self.assertIsNone(result.gated_cases)
                if code == "no-cases":
                    self.assertEqual(result.results, ())
                else:
                    row, = result.results
                    self.assertEqual((row.verdict, row.metrics), ("fail", {"omission": None, "problem": code}))
                    self.assertIsNone(row.provenance_ref)
                self.assertIn(f"\n{code}: ", result.report)
                self.assertIn("\nFix: ", result.report)
                self.assertTrue(result.report.endswith(f"{RETRIEVAL}: fail\n"))
        self.assertEqual((host.requests, host.reads, host.activity), ([], [], []))

    def test_foreign_counted_or_unsigned_ids_stop_before_any_turn(self) -> None:
        host = ResearchQAHost()
        first, second = (_case(index, category="synthesis") for index in (1, 2))
        foreign_ids = tuple(cast(str, case["id"]) for case in (first, second))
        counted = _case(3)
        for unsigned, run_unsigned in (
            (frozenset(), False), (frozenset(foreign_ids), False), (frozenset(foreign_ids), True),
        ):
            with self.subTest(unsigned=unsigned, run_unsigned=run_unsigned):
                result = self.run_slice(
                    _set(second, counted, first, unsigned=unsigned), replace(host.context(), unsigned=run_unsigned),
                )
                self.assertFalse(result.verdict)
                self.assertEqual(
                    tuple(row.case_id for row in result.results),
                    tuple(sorted({cast(str, counted["id"]), *foreign_ids} - unsigned)),
                )
                self.assertTrue(all(row.metrics == {"omission": None, "problem": "case-outside-category"}
                                    for row in result.results))
                self.assertIn(f"selected cases outside research-qa/retrieval: {' '.join(foreign_ids)}", result.report)
                self.assertIn(f"Fix: List only research-qa/retrieval cases in the set's {RETRIEVAL} slice", result.report)
        self.assertEqual((host.requests, host.reads, host.activity), ([], [], []))

    def test_turn_failure_codes_fail_the_slice_without_record_reads(self) -> None:
        case = _case(1)
        for variant, code in (
            ("generation", "generation-differs"), ("lockfile", "generation-differs"),
            ("config", "config-differs"), ("failure", "turn-failed"),
            ("cut", "turn-cut"), ("malformed", "turn-reply-invalid"),
        ):
            with self.subTest(variant=variant):
                host = ResearchQAHost()
                match variant:
                    case "generation":
                        other = replace(host.generation, name=host.generation.name.replace(
                            host.generation.corpus_lockfile, "corpus-2040-02-03",
                        ))
                        self.assertNotEqual(other.name, host.generation.name)
                        host.queue_turn((), end="abstained", generation=other)
                    case "lockfile":
                        other = replace(host.generation, corpus_lockfile="corpus-2040-02-03")
                        host.queue_turn((), end="abstained", generation=other)
                    case "config":
                        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
                    case "failure":
                        host.queue_failure(State.GENERATOR_UNAVAILABLE)
                    case "cut":
                        host.responses.append(subprocess.CompletedProcess(
                            ("fictitious",), doorclient.FAILURE_EXIT_CODE,
                            json.dumps({"kind": "failure", "exception": "TimeoutError"}), DIAGNOSTIC,
                        ))
                    case "malformed":
                        phase = events.phase("generate", 1, line="Fictitious generation status.")
                        host.responses.append(stream_envelope((phase,), ELAPSED))
                result = self.run_slice(_set(case), host.context())
                self.assertFalse(result.verdict)
                self.assertIsNone(result.gated_cases)
                row, = result.results
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics["problem"], code)
                self.assertIsNone(row.metrics["omission"])
                self.assertEqual(row.latency_ms, TOTAL_MS if variant in {"generation", "lockfile", "config"} else None)
                if variant == "failure":
                    self.assertEqual(row.metrics["turn_state"], State.GENERATOR_UNAVAILABLE.value)
                self.assertEqual(host.reads, [])
                self.assertIn(f"failed turns: {row.case_id}={code}", result.report)
                _assert_no_text(self, result, host)

    def test_unresolved_pool_fails_even_if_another_case_passes(self) -> None:
        host = ResearchQAHost()
        bad, good = _case(1), _case(2)
        missing = sha256(b"Fictitious missing chunk").hexdigest()
        host.queue_turn((missing,), (missing,), scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",))
        host.queue_gold_turn(good)
        result = self.run_slice(_set(bad, good), host.context())
        self.assertFalse(result.verdict)
        unresolved, covered = result.results
        self.assertEqual(unresolved.metrics, {"omission": None, "problem": "pool-unresolved"})
        self.assertEqual((unresolved.latency_ms, covered.verdict), (TOTAL_MS, "pass"))
        self.assertIn(f"unresolved pools: {unresolved.case_id}=pool-unresolved", result.report)
        self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
        self.assertEqual([name for name, _ in host.reads], ["chunks", "pool documents", "gold sources"])

    def test_record_refusal_keeps_turn_failure_and_provenance(self) -> None:
        for read in ("chunks", "gold sources"):
            with self.subTest(read=read):
                host = ResearchQAHost()
                host.refused_read = read
                cases = (_case(1), _case(2))
                host.queue_failure(State.GENERATOR_UNAVAILABLE)
                host.queue_gold_turn(cases[1])
                result = self.run_slice(_set(*reversed(cases)), host.context())
                self.assertFalse(result.verdict)
                self.assertEqual(host.activity[:6], ["checkpoint", "mint", "turn"] * len(cases))
                failed, unread = result.results
                self.assertEqual(failed.metrics, {
                    "omission": None, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value,
                })
                self.assertEqual(unread.metrics, {"omission": None, "problem": "record-unreachable"})
                self.assertEqual((failed.latency_ms, unread.latency_ms), (None, TOTAL_MS))
                self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
                self.assertEqual(len(set(host.message_ids)), len(cases))
                self.assertEqual(len(host.progress), len(cases))
                self.assertIn(f"{failed.case_id}: turn-failed", host.progress[0])
                for case, row, request in zip(cases, result.results, host.requests, strict=True):
                    message_id = row.provenance_ref
                    assert message_id is not None
                    self.assertEqual(bounded_id(message_id), message_id)
                    self.assertEqual(UUID(message_id).version, 4)
                    self.assertEqual(request["body"], {"message": case["question"], "message_id": message_id})
                    self.assertIn(f"provenance_ref={message_id!r}", repr(row))
                self.assertEqual(host.reads[0], ("chunks", tuple(host.chunks)))
                self.assertEqual(host.reads[-1][0], read)
                directory = host.production_dir if read == "chunks" else host.turns_dir
                self.assertEqual(result.report.count("\nFix: "), 1)
                self.assertIn(stack.logs_fix(directory, record.POSTGRES_SERVICE), result.report)
                self.assertIn(f"failed turns: {failed.case_id}=turn-failed", result.report)
                self.assertIn(f"record-unreachable cases: {unread.case_id}", result.report)
                _assert_no_text(self, result, host)

    def test_refused_court_read_fails_every_counted_case_with_its_fix(self) -> None:
        host = ResearchQAHost()
        scoped, unscoped, failed = (_case(index) for index in (1, 2, 3))
        chunk = host.add_chunk(_coordinate(1))
        host.queue_turn((chunk,), (chunk,), scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",))
        host.queue_gold_turn(unscoped)
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        host.refused_read = "opinion courts"

        result = self.run_slice(_set(scoped, unscoped, failed), host.context())

        self.assertFalse(result.verdict)
        self.assertEqual([row.verdict for row in result.results], ["fail"] * 3)
        self.assertEqual([row.metrics for row in result.results], [
            {"omission": None, "problem": "record-unreachable"},
            {"omission": None, "problem": "record-unreachable"},
            {"omission": None, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value},
        ])
        self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
        self.assertIn("record-unreachable: opinion court read failed (exit 7)", result.report)
        self.assertIn(f"Fix: Run {stack.logs_fix(host.production_dir, record.POSTGRES_SERVICE)}, then retry.", result.report)
        self.assertIn(f"{omission.DEFINITION_ID} depth none", result.report.splitlines())
        self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_imports_are_standard_library_or_gideon(self) -> None:
        path = Path(cast(str, research_qa_slice.__file__))
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for node in iter_imports(tree, module_level_only=False):
            for name in absolute_targets(node, path):
                with self.subTest(module=name, line=node.lineno):
                    root = name.partition(".")[0]
                    self.assertTrue(root == "gideon" or root in sys.stdlib_module_names, name)


def _synthesis_case(index: int) -> Case:
    return {**_case(index, category="synthesis"), "expected": {"answer": f"{REFERENCE} {index}"}}


class Synthesis(unittest.TestCase):
    """Synthesis grades complete turns and keeps its verdicts independent of grading."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[SYNTHESIS].runner(loaded, SYNTHESIS, context)

    def test_grading_uses_both_reference_sources_and_stays_in_the_judge_field(self) -> None:
        host = ResearchQAHost()
        synthetic = _synthesis_case(2)
        signed = {**_case(1, category="synthesis"), "id": "research-qa-001"}
        del signed["gold"]
        signoff = SignOff("research-qa-001", SIGNED_ANSWER, (_coordinate(1)[0],), "CSA-1", "2040-01-01")
        signed_chunk = host.add_chunk(_coordinate(1))
        host.queue_turn((signed_chunk,), (signed_chunk,))
        host.queue_gold_turn(synthetic)
        high = valid_content(score=3, reason=REASON)
        low = valid_content(score=0, reason=REASON, modes=("contradicts-reference",))
        for content in (high, low):
            host.queue_grade(engine_output(content, prompt_tokens=13, completion_tokens=5, elapsed=1.25))
        context = host.context(judge_prompt_id=PROMPT.id)
        loaded = replace(
            _set(synthetic, signed, signoffs=(signoff,), slice_name=SYNTHESIS),
            held_out_ids=frozenset({cast(str, synthetic["id"])}),
        )
        result = self.run_slice(loaded, context)
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual(host.activity[:10], ["checkpoint", "mint", "turn", "checkpoint", "grade"] * 2)
        references = (signoff.answer, cast(Mapping[str, str], synthetic["expected"])["answer"])
        for row, case, request, reference, content in zip(
            result.results, (signed, synthetic), host.judge_requests, references, (high, low), strict=True,
        ):
            with self.subTest(case_id=row.case_id):
                self.assertEqual(row.case_id, case["id"])
                self.assertEqual(row.verdict, "pass")
                self.assertEqual(row.latency_ms, TOTAL_MS)
                document = json.loads(content)
                self.assertEqual(row.judge, {"prompt": PROMPT.id, **document})
                self.assertTrue(row.metrics.keys().isdisjoint({"judge", "score", "reason", "failure_modes", "band"}))
                self.assertEqual(request["model"], context.served_model_name)
                self.assertEqual(request["messages"], [
                    {"role": "system", "content": PROMPT.system},
                    {"role": "user", "content": PROMPT.user_template.format(
                        question=case["question"], reference=reference, candidate=ANSWER,
                    )},
                ])
                digest = sha256(REASON.encode()).hexdigest()[:12]
                self.assertIn(
                    f"judge {row.case_id} repeat 1: {document['score']}; modes {len(document['failure_modes'])}; "
                    f"reason_length {len(REASON)}; reason_sha256 {digest}; "
                    "prompt_tokens 13; completion_tokens 5; seconds 1.25",
                    host.progress,
                )
        self.assertEqual(len(host.progress), 4)
        self.assertEqual(result.report, "\n".join([
            f"{SYNTHESIS}: 2 counted, 1 tuning, 1 held-out, 0 unsigned excluded, "
            f"definition {research_qa_slice.DEFINITION_ID}, generation {host.generation.name} ({host.generation.corpus_lockfile}), "
            f"door {TURN_PATH}, config hash {host.config_hash}, baseline shipped",
            "recall@10 2/2",
            "recall@50 2/2",
            "recall in evidence 2/2",
            "answer ends: complete 2, truncated 0, tripped 0, abstained 0, unverified 0",
            f"{omission.DEFINITION_ID} depth {host.config['stage2_depth']}",
            "omission all: counted gold 2, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.000000, final set share 0.000000",
            "omission unscoped: counted gold 2, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.000000, final set share 0.000000",
            "omission scoped: counted gold 0, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share none, final set share none",
            "omission abstained 0: counted gold 0, absent from pool 0, within depth 0, "
            "beyond depth 0, under the floor 0, ids none",
            "omission out-of-corpus scope: none",
            "failed turns: none",
            "unresolved pools: none",
            "dropped gold 0 (absent 0, changed 0)",
            "dropped cases: none",
            "gold outside evidence: none",
            "gold outside pool: none",
            "graded 2: grade 0 1, grade 1 0, grade 2 0, grade 3 1",
            "ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0",
            "failed gradings 0: none",
            f"{SYNTHESIS}: pass",
            "",
        ]))
        _assert_no_text(self, result, host)

    def test_failed_gradings_are_counted_by_code_and_schema_path_without_moving_verdicts(self) -> None:
        failures = (
            ("request-failed", "request-failed", "", 7),
            ("http-status", "http-status", engine_output(REASON, status=503), 0),
            ("finish-reason", "finish-reason", engine_output(None, finish_reason="length"), 0),
            ("no-content", "no-content", engine_output(None), 0),
            ("invalid-json", "invalid-json", engine_output(REASON), 0),
            ("schema-violation", "schema-violation /score", engine_output(valid_content(score=99, reason=REASON)), 0),
            ("schema-violation", "schema-violation /failure_modes/0",
             engine_output(valid_content(reason=REASON, modes=("fictitious-unknown-mode",))), 0),
            ("empty-reason", "empty-reason", engine_output(valid_content(reason=" \t ")), 0),
        )
        cases = tuple(_synthesis_case(index) for index in range(len(failures)))
        loaded = _set(*cases, slice_name=SYNTHESIS)
        results: list[SliceResult] = []
        for use_failures in (False, True):
            host = ResearchQAHost()
            context = host.context(judge_prompt_id=PROMPT.id)
            for index, (code, _, stdout, returncode) in enumerate(failures):
                gold = host.add_chunk(_coordinate(index))
                host.queue_turn((gold,), () if index == len(cases) - 1 else (gold,))
                if use_failures:
                    host.queue_grade(stdout, returncode=returncode)
                    if code == "finish-reason":
                        host.queue_grade(stdout)
                else:
                    host.queue_grade(engine_output(valid_content(reason=REASON)))
            result = self.run_slice(loaded, context)
            self.assertTrue(result.verdict, result.report)
            self.assertEqual(result.results[-1].verdict, "fail")
            _assert_no_text(self, result, host)
            if use_failures:
                assert context.judge_retry is not None
                retries = [request["seed"] for request in host.judge_requests if "seed" in request]
                self.assertEqual(retries, [context.judge_retry.seed])
                self.assertEqual(len(host.progress), 2 * len(cases))
            results.append(result)
        good, failed = results
        self.assertEqual(
            [(row.verdict, row.metrics) for row in good.results],
            [(row.verdict, row.metrics) for row in failed.results],
        )
        for row, (code, cause, _, _) in zip(failed.results, failures, strict=True):
            with self.subTest(cause=cause):
                self.assertIsNotNone(row.judge)
                assert row.judge is not None
                self.assertEqual(row.judge["failed"], code)
                self.assertNotIn("score", row.judge)
                if cause != code:
                    self.assertEqual(row.judge["detail"], f"schema violation at {cause.removeprefix(code + ' ')}")
        counts = ", ".join(f"{cause} 1" for cause in sorted(cause for _, cause, _, _ in failures))
        self.assertIn(f"failed gradings {len(failures)}: {counts}", failed.report.splitlines())
        self.assertIn("graded 0: grade 0 0, grade 1 0, grade 2 0, grade 3 0", failed.report.splitlines())
        self.assertIn("ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0", failed.report.splitlines())

    def test_incomplete_generated_answers_fail_only_their_rows_and_are_ungraded(self) -> None:
        host = ResearchQAHost()
        cases = (_synthesis_case(1), _synthesis_case(2), _synthesis_case(3))
        ends: tuple[events.EndWord, ...] = ("truncated", "tripped", "unverified")
        for case, end in zip(cases, ends, strict=True):
            host.queue_gold_turn(case, end=end)
        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual(tuple((row.verdict, row.metrics["end"], row.judge) for row in result.results),
                         tuple(("fail", end, None) for end in ends))
        self.assertTrue(all(row.metrics["met_in_evidence"] == 1 for row in result.results))
        self.assertEqual(host.judge_requests, [])
        self.assertEqual(len(host.progress), len(cases))
        self.assertIn(
            "ungraded 3: truncated 1, tripped 1, abstained 0, unverified 1, problem 0, no-reference 0",
            result.report.splitlines(),
        )
        self.assertNotIn(notice.NOTHING_SURVIVES_NOTICE, result.report)
        _assert_no_text(self, result, host)

    def test_exempt_empty_result_is_marked_and_counted_as_abstained_without_grading(self) -> None:
        host = ResearchQAHost()
        cases = (_synthesis_case(1), _synthesis_case(2))
        for index in (1, 2):
            source_id, digest, _, _ = _coordinate(index)
            host.add_document(source_id, digest)
        host.queue_turn((), exemption="existence")
        host.queue_turn((), end="abstained")

        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))

        self.assertTrue(result.verdict, result.report)
        exempt, abstained = result.results
        self.assertEqual((exempt.verdict, exempt.metrics["end"]), ("fail", "abstained"))
        self.assertEqual(exempt.metrics["held_gold_passages"], 1)
        self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(exempt.metrics), 0.0)
        self.assertNotIn("exemption", abstained.metrics)
        self.assertEqual(exempt.metrics, {**abstained.metrics, "exemption": "existence"})
        self.assertIsNone(exempt.judge)
        self.assertEqual(host.judge_requests, [])
        self.assertIn("answer ends: complete 0, truncated 0, tripped 0, abstained 2, unverified 0", result.report.splitlines())
        self.assertIn("ungraded 2: truncated 0, tripped 0, abstained 2, unverified 0, problem 0, no-reference 0", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_turn_problems_skip_grading_and_a_record_refusal_keeps_an_earlier_grade(self) -> None:
        host = ResearchQAHost()
        cases = tuple(_synthesis_case(index) for index in (1, 2, 3))
        host.queue_gold_turn(cases[0])
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
        content = valid_content(reason=REASON)
        host.queue_grade(engine_output(content))
        host.refused_read = "chunks"
        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))
        self.assertFalse(result.verdict)
        graded, failed, differed = result.results
        self.assertEqual(graded.metrics, {"omission": None, "problem": "record-unreachable"})
        self.assertEqual(graded.judge, {"prompt": PROMPT.id, **json.loads(content)})
        self.assertEqual((failed.metrics["problem"], differed.metrics["problem"]), ("turn-failed", "config-differs"))
        self.assertIsNone(failed.judge)
        self.assertIsNone(differed.judge)
        self.assertEqual(len(host.judge_requests), 1)
        self.assertIn("graded 1: grade 0 0, grade 1 0, grade 2 0, grade 3 1", result.report.splitlines())
        self.assertIn("ungraded 2: truncated 0, tripped 0, abstained 0, unverified 0, problem 2, no-reference 0", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_complete_turn_without_reference_is_reported_as_ungraded(self) -> None:
        host = ResearchQAHost()
        case = _case(1, category="synthesis")
        host.queue_gold_turn(case)
        result = self.run_slice(_set(case, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual(row.verdict, "pass")
        self.assertIsNone(row.judge)
        self.assertEqual(host.judge_requests, [])
        self.assertIn("ungraded 1: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 1", result.report.splitlines())


class Lookup(unittest.TestCase):
    """Lookup gates on the held opinion at final-set passage 1, every counted case."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[LOOKUP].runner(loaded, LOOKUP, context)

    def test_cited_opinion_first_passes_by_source_id(self) -> None:
        case = _case(1, category="lookup")
        unrelated = _case(2)
        loaded = replace(
            _set(case, unrelated, slice_name=LOOKUP),
            slices={LOOKUP: (cast(str, case["id"]),)},
            slice_lists={LOOKUP: {"fictitious": (cast(str, case["id"]),)}},
            held_out_ids=frozenset({cast(str, unrelated["id"])}),
        )
        host = ResearchQAHost()
        source, digest, _, end = _coordinate(1)
        cited = host.add_chunk((source, digest, end, end + 5))
        first, last = (host.add_chunk(_coordinate(index)) for index in (2, 3))
        host.queue_turn((first, cited, last), (first,), final_set=(cited, first))

        result = self.run_slice(loaded, host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "pass"))
        self.assertIs(row.metrics["cited_opinion_first"], True)
        self.assertEqual(row.metrics["held_gold_passages"], 1)
        self.assertEqual(row.metrics["met_in_evidence"], 0)
        self.assertIsNone(row.judge)
        lines = result.report.splitlines()
        self.assertIn("1 counted, 1 tuning, no held-out list, 0 unsigned excluded", lines[0])
        answer_ends = lines.index("answer ends: complete 1, truncated 0, tripped 0, abstained 0, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 4], [
            "cited opinion first: 1/1",
            "another opinion first: none",
            "no final set: none",
        ])
        _assert_no_text(self, result, host)

    def test_another_opinion_first_or_abstention_fails_the_slice_by_id(self) -> None:
        passing, failing = (_case(index, category="lookup") for index in (1, 2))
        loaded = _set(passing, failing, slice_name=LOOKUP)
        for abstains in (False, True):
            with self.subTest(abstains=abstains):
                host = ResearchQAHost()
                host.queue_gold_turn(passing)
                cited = host.add_chunk(_coordinate(2))
                decoy = host.add_chunk(_coordinate(3))
                if abstains:
                    host.queue_turn((cited, decoy), end="abstained")
                else:
                    host.queue_turn((cited, decoy), (cited, decoy), final_set=(decoy, cited))

                result = self.run_slice(loaded, host.context())

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
                self.assertEqual([(row.case_id, row.verdict) for row in result.results], [
                    (passing["id"], "pass"), (failing["id"], "fail"),
                ])
                _, row = result.results
                self.assertIs(row.metrics["cited_opinion_first"], False)
                self.assertEqual(row.metrics["held_gold_passages"], 1)
                self.assertNotIn("problem", row.metrics)
                self.assertIn("cited opinion first: 1/2", result.report.splitlines())
                self.assertIn(
                    f"another opinion first: {'none' if abstains else row.case_id}\n"
                    f"no final set: {row.case_id if abstains else 'none'}\n",
                    result.report,
                )
                self.assertTrue(result.report.endswith(f"{LOOKUP}: fail\n"))
                _assert_no_text(self, result, host)

    def test_dropped_gold_fails_even_when_the_first_passage_has_its_source_id(self) -> None:
        case = _case(1, category="lookup")
        host = ResearchQAHost()
        source, _, start, end = _coordinate(1)
        changed = host.add_chunk((source, sha256(b"Fictitious replacement text").hexdigest(), start, end))
        host.queue_turn((changed,), (changed,))

        result = self.run_slice(_set(case, slice_name=LOOKUP), host.context())

        self.assertFalse(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
        self.assertIs(row.metrics["cited_opinion_first"], False)
        self.assertEqual(row.metrics["held_gold_passages"], 0)
        self.assertEqual(row.metrics["dropped"], [{"source_id": source, "kind": "changed"}])
        self.assertIn(f"dropped cases: {row.case_id}", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_a_turn_problem_has_no_lookup_fact_and_a_stopped_run_has_no_bound(self) -> None:
        case = _case(1, category="lookup")
        host = ResearchQAHost()
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        loaded = _set(case, slice_name=LOOKUP)

        result = self.run_slice(loaded, host.context())
        stopped = self.run_slice(loaded, replace(host.context(), generation=None))

        self.assertEqual(host.turn_questions(), [case["question"]])
        self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
        self.assertIsNone(stopped.gated_cases)
        for run, problem in ((result, "turn-failed"), (stopped, "generation-unresolved")):
            with self.subTest(problem=problem):
                self.assertFalse(run.verdict, run.report)
                row, = run.results
                self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
                self.assertEqual(row.metrics["problem"], problem)
                self.assertIsNone(row.metrics["cited_opinion_first"])
                _assert_no_text(self, run, host)

    def test_a_sidecar_outside_the_selection_still_reports_zero_held_out(self) -> None:
        tuning = _synthetic_case("research-qa-lookup-901")
        held_out = _synthetic_case("research-qa-lookup-902")
        held_out_source = "fictional/held-out-family"
        held_out["cluster_id"] = held_out_source
        cast(list[dict[str, object]], held_out["gold"])[0]["source_id"] = held_out_source
        cast(dict[str, object], held_out["expected"])["must_cite"] = [held_out_source]
        relative = Path("research-qa/synthetic-lookup.jsonl")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            _write(root, relative.as_posix(), "\n".join(map(json.dumps, (tuning, held_out))))
            _write(root, held_out_path(relative).as_posix(), str(held_out["id"]))
            _write(root, f"slices/{LOOKUP}/synthetic.ids", str(tuning["id"]))
            loaded = load_set(root)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        self.assertEqual(loaded.loaded.held_out_ids, {held_out["id"]})
        host = ResearchQAHost()
        host.queue_gold_turn(tuning)

        result = self.run_slice(loaded.loaded, replace(host.context(), tuning=True))

        self.assertTrue(result.verdict, result.report)
        self.assertIn("tuning run, 1 counted, 1 tuning, 0 held-out,", result.report.splitlines()[0])
        self.assertEqual(host.turn_questions(), [tuning["question"]])


class Unanswerable(unittest.TestCase):
    """Unanswerable gates on the retrieval reply's support level, every counted case."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[UNANSWERABLE].runner(loaded, UNANSWERABLE, context)

    def test_none_passes_with_held_or_dropped_gold_and_keeps_the_exemption(self) -> None:
        cases = tuple(_case(index, category="unanswerable") for index in (1, 2, 3))
        loaded = _set(*cases, slice_name=UNANSWERABLE)
        host = ResearchQAHost()
        host.queue_gold_turn(cases[0], end="abstained")
        host.queue_turn((), end="abstained")
        host.add_document(*_coordinate(3)[:2])
        host.queue_turn((), exemption="existence")

        result = self.run_slice(loaded, host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
        self.assertEqual([(row.case_id, row.verdict, row.metrics["support_level"]) for row in result.results], [
            (case["id"], "pass", "none") for case in cases
        ])
        held, dropped, exempt = result.results
        self.assertEqual(held.metrics["held_gold_passages"], 1)
        self.assertEqual(held.metrics["met_in_evidence"], 0)
        self.assertEqual(dropped.metrics["held_gold_passages"], 0)
        self.assertEqual(dropped.metrics["dropped"], [{"source_id": _coordinate(2)[0], "kind": "absent"}])
        self.assertEqual(exempt.metrics["exemption"], "existence")
        self.assertEqual(exempt.metrics["end"], "abstained")
        self.assertEqual(host.judge_requests, [])
        lines = result.report.splitlines()
        answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 3, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 3], ["support level none: 3/3", "answered: none"])
        self.assertIn(f"dropped cases: {dropped.case_id}", lines)
        _assert_no_text(self, result, host)

    def test_thin_and_ok_each_fail_the_slice_and_are_reported_by_id(self) -> None:
        passing, failing = (_case(index, category="unanswerable") for index in (1, 2))
        loaded = _set(passing, failing, slice_name=UNANSWERABLE)
        answered_levels: tuple[SupportLevel, ...] = ("thin", "ok")
        for level in answered_levels:
            with self.subTest(level=level):
                host = ResearchQAHost()
                host.queue_gold_turn(passing, end="abstained")
                near_miss = host.add_chunk(_coordinate(2))
                host.queue_turn((near_miss,), (near_miss,), support_level=level)

                result = self.run_slice(loaded, host.context())

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
                self.assertEqual([(row.case_id, row.verdict, row.metrics["support_level"]) for row in result.results], [
                    (passing["id"], "pass", "none"), (failing["id"], "fail", level),
                ])
                _, row = result.results
                self.assertEqual(row.metrics["met_in_evidence"], 1)
                self.assertNotIn("problem", row.metrics)
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 1, truncated 0, tripped 0, abstained 1, unverified 0")
                self.assertEqual(lines[answer_ends + 1:answer_ends + 3], [
                    "support level none: 1/2", f"answered: {row.case_id}={level}",
                ])
                self.assertTrue(result.report.endswith(f"{UNANSWERABLE}: fail\n"))
                _assert_no_text(self, result, host)

    def test_a_problem_has_null_support_even_when_its_reply_says_none(self) -> None:
        case = _case(1, category="unanswerable")
        host = ResearchQAHost()
        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
        loaded = _set(case, slice_name=UNANSWERABLE)

        result = self.run_slice(loaded, host.context())

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
        self.assertEqual(row.metrics["problem"], "config-differs")
        self.assertIsNone(row.metrics["support_level"])
        lines = result.report.splitlines()
        answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 1, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 3], ["support level none: 0/1", "answered: none"])
        self.assertIn(f"failed turns: {row.case_id}=config-differs", lines)
        _assert_no_text(self, result, host)


def _reported_case(index: int, *, category: str) -> Case:
    return {**_case(index, category=category), "expected": {"answer": f"{REFERENCE} {index}"}}


class PremiseCorrection(unittest.TestCase):
    """Reported readings gate on turn validity; the judge's premise word is reported alone."""

    def test_each_premise_verdict_is_reported_and_answered_turns_pass(self) -> None:
        prompt = PREMISE_CORRECTION_PROMPT
        words = ("corrected", "accepted", "neither")
        digest = sha256(REASON.encode()).hexdigest()[:12]
        for slice_name in REPORTED_SLICES:
            with self.subTest(slice_name=slice_name):
                category = slice_name.removeprefix("research-qa-")
                cases = tuple(_reported_case(index, category=category) for index in range(1, 6))
                loaded = _set(*reversed(cases), slice_name=slice_name)
                host = ResearchQAHost()
                decoy = host.add_chunk(_coordinate(len(cases) + 1))
                for word in words:
                    host.queue_turn((decoy,), (decoy,))
                    host.queue_grade(engine_output(premise_correction_content(premise=word, reason=REASON)))
                host.queue_turn((), end="abstained")
                host.queue_turn((decoy,), (decoy,))
                host.queue_grade("", returncode=7)

                result = SLICE_RUNNERS[slice_name].runner(loaded, slice_name, host.context(judge_prompt_id=prompt.id))

                self.assertTrue(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                self.assertEqual([(row.case_id, row.verdict) for row in result.results], [
                    (case["id"], "pass") for case in cases
                ])
                corrected, accepted, neither, abstained, failed_grading = result.results
                for row, word in zip((corrected, accepted, neither), words, strict=True):
                    self.assertEqual(row.judge, {"prompt": prompt.id, "premise": word, "reason": REASON})
                    self.assertIn(
                        f"judge {row.case_id} repeat 1: {word}; modes unknown; "
                        f"reason_length {len(REASON)}; reason_sha256 {digest}; "
                        "prompt_tokens 17; completion_tokens 9; seconds 2.5",
                        host.progress,
                    )
                self.assertIsNone(abstained.judge)
                self.assertEqual(abstained.metrics["end"], "abstained")
                self.assertEqual(failed_grading.judge, {
                    "prompt": prompt.id, "failed": "request-failed", "detail": "engine request failed",
                })
                for row in result.results:
                    self.assertEqual(row.metrics["held_gold_passages"], 0)
                    self.assertTrue(row.metrics.keys().isdisjoint({"judge", "premise", "reason", *words}))
                for request, case in zip(host.judge_requests, (*cases[:3], cases[-1]), strict=True):
                    expected = cast(Mapping[str, str], case["expected"])
                    self.assertEqual(request["messages"], [
                        {"role": "system", "content": prompt.system},
                        {"role": "user", "content": prompt.user_template.format(
                            question=case["question"], reference=expected["answer"], candidate=ANSWER,
                        )},
                    ])
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 4, truncated 0, tripped 0, abstained 1, unverified 0")
                self.assertEqual(lines[answer_ends + 1], f"premise correction {prompt.id}: corrected 1/3 graded")
                self.assertEqual(lines[-4:], [
                    "graded 3: corrected 1, accepted 1, neither 1",
                    "ungraded 1: truncated 0, tripped 0, abstained 1, unverified 0, problem 0, no-reference 0",
                    "failed gradings 1: request-failed 1",
                    f"{slice_name}: pass",
                ])
                _assert_no_text(self, result, host)

    def test_failed_turn_fails_each_reported_slice(self) -> None:
        prompt = PREMISE_CORRECTION_PROMPT
        for slice_name in REPORTED_SLICES:
            with self.subTest(slice_name=slice_name):
                case = _reported_case(1, category=slice_name.removeprefix("research-qa-"))
                host = ResearchQAHost()
                host.queue_failure(State.GENERATOR_UNAVAILABLE)

                result = SLICE_RUNNERS[slice_name].runner(
                    _set(case, slice_name=slice_name), slice_name, host.context(judge_prompt_id=prompt.id),
                )

                self.assertFalse(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                row, = result.results
                self.assertEqual((row.case_id, row.verdict, row.metrics["problem"]), (case["id"], "fail", "turn-failed"))
                self.assertIsNone(row.judge)
                self.assertEqual(host.judge_requests, [])
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 0, unverified 0")
                self.assertEqual(lines[answer_ends + 1], f"premise correction {prompt.id}: corrected 0/0 graded")
                self.assertIn(f"failed turns: {row.case_id}=turn-failed", lines)
                self.assertEqual(lines[-4:], [
                    "graded 0: corrected 0, accepted 0, neither 0",
                    "ungraded 1: truncated 0, tripped 0, abstained 0, unverified 0, problem 1, no-reference 0",
                    "failed gradings 0: none",
                    f"{slice_name}: fail",
                ])
                _assert_no_text(self, result, host)


class CaseSelection(unittest.TestCase):
    """The runner's selection controls requests, measurements, and record rows."""

    def test_unsigned_turns_follow_counted_turns_with_their_own_verdicts(self) -> None:
        for slice_name in (RETRIEVAL, SYNTHESIS):
            with self.subTest(slice_name=slice_name):
                host = ResearchQAHost()
                category = slice_name.removeprefix("research-qa-")
                spec = SLICE_RUNNERS[slice_name]
                counted = _case(1) if slice_name == RETRIEVAL else _synthesis_case(1)
                first = {**_case(2, category=category), "id": "research-qa-001"}
                second = {**_case(3, category=category), "id": "research-qa-002"}
                del first["gold"], second["gold"]
                unsigned = frozenset({cast(str, first["id"]), cast(str, second["id"])})
                loaded = _set(second, first, counted, unsigned=unsigned, slice_name=slice_name)
                counted_chunk = host.add_chunk(_coordinate(1))
                unsigned_chunk = host.add_chunk(_coordinate(2))
                host.queue_turn((counted_chunk,), (counted_chunk,))
                host.queue_failure(State.GENERATOR_UNAVAILABLE)
                host.queue_turn(
                    (unsigned_chunk,), (unsigned_chunk,), end="tripped",
                    scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",),
                )
                if spec.judge_prompt is not None:
                    host.queue_grade(engine_output(valid_content(reason=REASON)))
                context = replace(
                    host.context(judge_prompt_id=spec.judge_prompt), unsigned=True, turn_generation=host.generation.name,
                )
                result = spec.runner(loaded, slice_name, context)

                self.assertTrue(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                self.assertEqual(
                    host.turn_questions(),
                    [counted["question"], first["question"], second["question"]],
                )
                for request in host.requests:
                    self.assertEqual(cast(Mapping[str, object], request["body"]).get("generation"), host.generation.name)
                covered, failed, completed = result.results
                self.assertEqual((covered.case_id, failed.case_id, completed.case_id),
                                 (counted["id"], first["id"], second["id"]))
                self.assertEqual((covered.verdict, failed.verdict, completed.verdict), ("pass", "fail", "pass"))
                self.assertEqual(failed.metrics, {
                    "unsigned": True, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value,
                })
                self.assertEqual(completed.metrics, {
                    "unsigned": True, "pool_size": 1, "evidence_size": 1, "end": "tripped", "attempts": 1,
                })
                self.assertIsNone(failed.judge)
                self.assertIsNone(completed.judge)
                self.assertEqual(len(host.judge_requests), int(spec.judge_prompt is not None))
                self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
                self.assertEqual((failed.latency_ms, completed.latency_ms), (None, TOTAL_MS))
                self.assertEqual(next(iter(failed.metrics)), "unsigned")
                self.assertEqual(next(iter(completed.metrics)), "unsigned")
                self.assertEqual(host.reads[0], ("chunks", (counted_chunk,)))
                self.assertEqual(host.reads[-1], ("gold sources", (_coordinate(1)[0],)))
                self.assertIn("2 unsigned run", result.report)
                self.assertIn("recall in evidence 1/1", result.report.splitlines())
                self.assertIn("answer ends: complete 1, truncated 0, tripped 0, abstained 0, unverified 0", result.report.splitlines())
                self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
                self.assertIn("failed turns: none", result.report.splitlines())
                self.assertIn("unsigned: completed 1, failed 1", result.report.splitlines())
                if spec.judge_prompt is not None:
                    self.assertIn("ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0", result.report.splitlines())
                _assert_no_text(self, result, host)

    def test_pool_read_refusal_leaves_unsigned_row_untouched(self) -> None:
        host = ResearchQAHost()
        counted, unsigned = (_case(index) for index in (1, 2))
        host.queue_gold_turn(counted)
        pool = tuple(host.chunks)
        unsigned_chunk = host.add_chunk(_coordinate(2))
        host.queue_turn((unsigned_chunk,), (unsigned_chunk,))
        host.refused_read = "chunks"
        loaded = _set(counted, unsigned, unsigned=frozenset({cast(str, unsigned["id"])}))
        result = SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, replace(host.context(), unsigned=True))
        self.assertFalse(result.verdict)
        failed, completed = result.results
        self.assertEqual(failed.metrics, {"omission": None, "problem": "record-unreachable"})
        self.assertEqual(completed.verdict, "pass")
        self.assertEqual(completed.metrics, {
            "unsigned": True, "pool_size": 1, "evidence_size": 1, "end": "complete", "attempts": 1,
        })
        self.assertEqual((completed.provenance_ref, completed.latency_ms), (host.message_ids[1], TOTAL_MS))
        self.assertIsNone(completed.judge)
        self.assertEqual(host.reads, [("chunks", pool)])
        self.assertIn("unsigned: completed 1, failed 0", result.report.splitlines())

    def test_unsigned_turns_run_in_a_slice_with_no_counted_case(self) -> None:
        host = ResearchQAHost()
        cases = (_case(1), _case(2))
        for case in cases:
            host.queue_gold_turn(case)
        loaded = _set(*cases, unsigned=frozenset(cast(str, case["id"]) for case in cases))
        result = SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, replace(host.context(), unsigned=True))
        self.assertFalse(result.verdict)
        self.assertEqual(len(host.requests), len(cases))
        self.assertEqual(host.reads, [])
        self.assertEqual(
            tuple((row.case_id, row.verdict, row.metrics["unsigned"]) for row in result.results),
            tuple((case["id"], "pass", True) for case in cases),
        )
        self.assertEqual(tuple(row.provenance_ref for row in result.results), tuple(host.message_ids))
        lines = result.report.splitlines()
        self.assertTrue(lines[0].startswith(f"{RETRIEVAL}: 0 counted"), lines[0])
        self.assertIn("2 unsigned run", lines[0])
        self.assertIn("no-cases: the slice has no counted cases", lines)
        self.assertIn("unsigned: completed 2, failed 0", lines)
        self.assertEqual(lines[-1], f"{RETRIEVAL}: fail")

    def test_tuning_sends_only_tuning_questions_over_planted_and_committed_sets(self) -> None:
        planted = []
        for slice_name in (RETRIEVAL, UNANSWERABLE, *REPORTED_SLICES):
            category = slice_name.removeprefix("research-qa-")
            make_case = _reported_case if slice_name in REPORTED_SLICES else _case
            first, held_out, last = (make_case(index, category=category) for index in (1, 2, 3))
            eval_set = replace(
                _set(last, held_out, first, slice_name=slice_name),
                held_out_ids=frozenset({cast(str, held_out["id"])}),
            )
            planted.append(("planted", eval_set, slice_name))
        loaded = load_set(Path(__file__).resolve().parents[1] / SET_ROOT)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        for kind, eval_set, slice_name in (
            *planted,
            ("committed", loaded.loaded, RETRIEVAL),
            ("committed", loaded.loaded, SYNTHESIS),
            ("committed", loaded.loaded, UNANSWERABLE),
            *(("committed", loaded.loaded, slice_name) for slice_name in REPORTED_SLICES),
        ):
            with self.subTest(kind=kind, slice_name=slice_name):
                host = ResearchQAHost()
                spec = SLICE_RUNNERS[slice_name]
                selection = select_cases(eval_set, slice_name)
                self.assertTrue(selection.tuning)
                self.assertTrue(selection.held_out)
                tuning_ids = tuple(sorted(selection.tuning))
                end: events.EndWord = "abstained" if slice_name == UNANSWERABLE else "complete"
                content = (
                    premise_correction_content(premise="corrected", reason=REASON)
                    if slice_name in REPORTED_SLICES else valid_content(reason=REASON)
                )
                for case_id in tuning_ids:
                    host.queue_gold_turn(eval_set.cases_by_id[case_id], end=end)
                    if spec.judge_prompt is not None:
                        host.queue_grade(engine_output(content))
                context = replace(host.context(judge_prompt_id=spec.judge_prompt), tuning=True)
                result = spec.runner(eval_set, slice_name, context)
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(tuple(row.case_id for row in result.results), tuning_ids)
                self.assertEqual(
                    host.turn_questions(),
                    [eval_set.cases_by_id[case_id]["question"] for case_id in tuning_ids],
                )
                self.assertTrue(result.report.startswith(f"{slice_name}: tuning run, {len(tuning_ids)} counted,"))
                if slice_name == UNANSWERABLE:
                    self.assertEqual(result.gated_cases, len(tuning_ids))
                    lines = result.report.splitlines()
                    answer_ends = lines.index(
                        f"answer ends: complete 0, truncated 0, tripped 0, abstained {len(tuning_ids)}, unverified 0"
                    )
                    self.assertEqual(lines[answer_ends + 1:answer_ends + 3], [
                        f"support level none: {len(tuning_ids)}/{len(tuning_ids)}", "answered: none",
                    ])
                elif slice_name in REPORTED_SLICES:
                    self.assertIsNone(result.gated_cases)
                    lines = result.report.splitlines()
                    answer_ends = lines.index(
                        f"answer ends: complete {len(tuning_ids)}, truncated 0, tripped 0, abstained 0, unverified 0"
                    )
                    self.assertEqual(
                        lines[answer_ends + 1],
                        f"premise correction {PREMISE_CORRECTION_PROMPT.id}: corrected {len(tuning_ids)}/{len(tuning_ids)} graded",
                    )
                _assert_no_text(self, result, host)
