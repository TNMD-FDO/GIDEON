"""The turn row's projections hold ids, words, and numbers alone, and its writer stays silent."""

import ast
import json
import re
import sys
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast, get_args
from unittest.mock import Mock, patch

from test_turn_hold import PARAGRAPH_CONFIG, citation_inputs

from gideon import __version__, guardrail
from gideon.evaluation import evalset
from gideon.turn import (
    citation,
    details,
    freeform,
    hold,
    kinds,
    lean,
    links,
    notice,
    pincite,
    plan,
    quotes,
    readycount,
    repair,
    turnlog,
)
from gideon.turn.carry import Thread, provenance_entry
from gideon.turn.finalset import SUPPORT_LEVELS, FinalHit, SupportLevel
from gideon.turn.fusion import PoolEntry
from gideon.turn.generation import MATTERS_COLLECTION, TURN_COLLECTION
from gideon.turn.heading import HEADING_RULE
from gideon.turn.provenance import plan_provenance
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    PARAPHRASE_PINCITE,
    RELEASE_UNIT,
    AnalysisRepairArm,
    ParaphrasePinciteArm,
    ReleaseUnit,
)
from gideon.turn.snapshot import SNAPSHOT_VERDICTS
from gideon.turn.states import State, TurnFailure, store_failure

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations/0034_turn_log.sql"
SENTINEL = "Fictitious free text: the violet harbor gate"


class TurnLog(unittest.TestCase):
    def setUp(self) -> None:
        self.dispatch = self.enterContext(patch.object(guardrail, "dispatch_event_row"))
        self.turn = turnlog.TurnLog(
            source=guardrail.EVAL_SOURCE, chat_id="fixture-chat_1", message_id="fixture-message_2",
            stop_after=None, retrieval_config_hash="fixture-config-hash", overrides=None, plan_mode="off",
        )

    def test_thread_is_kept_with_or_without_reply_provenance(self) -> None:
        ids = ("a" * 64, SENTINEL, "b" * 64, "x" * 129, "c" * 64)
        thread = Thread("held", ids, frozenset(ids[1:]))
        held = {"held_ids": [ids[0], ids[2], ids[4]], "held_matter_ids": [ids[2], ids[4]]}
        self.turn.thread = thread
        self.turn.provenance = None
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["provenance"], {"carry": {"state": "held", "thread_size": len(ids), **held}})

        reply = {"carry": provenance_entry(thread, seated=1), "history": {"entries": 2}}
        copy = json.loads(json.dumps(reply))
        self.turn.provenance = reply
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["provenance"], {**copy, "carry": {**copy["carry"], **held}})
        self.assertEqual(reply, copy)
        self.assertNotIn(SENTINEL, repr(kept))

        self.turn.thread = None
        self.turn.provenance = {"history": {"entries": 2}}
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["provenance"], self.turn.provenance)

    def test_carried_pool_reservation_and_evidence_seat_are_kept(self) -> None:
        entry = PoolEntry("fixture-carried", 3, 0.0, (), "fixture-cluster", False, "persuasive", rank=3, carried=True)
        hit = FinalHit(2, entry.chunk_id, entry.pool_rank, entry.rank, None, entry.authority_tier, "carried", None, "fixture-doc", 4)
        self.turn.pool = [entry.to_wire(), {**entry.to_wire(), "reserved": "fixture-unknown"}]
        self.turn.evidence = [hit]
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["pool"], [entry.to_wire(), {**entry.to_wire(), "reserved": None}])
        self.assertEqual(kept["evidence"], [hit.to_wire()])

    def test_cited_case_pool_reservation_evidence_provenance_and_time_are_kept(self) -> None:
        entry = PoolEntry("fixture-cited-case", 3, 0.0, (), "fixture-cluster", False, "persuasive", rank=3, cited_case=True)
        hit = FinalHit(2, entry.chunk_id, entry.pool_rank, entry.rank, 0.1, entry.authority_tier,
                       "cited_case", None, "fixture-doc", 4)
        self.turn.pool = [entry.to_wire()]
        self.turn.evidence = [hit]
        self.turn.provenance = {"cited_cases": {"state": "searched", "seated": 1}}
        self.turn.timings_ms = {"cited_cases": 200.0}
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["pool"], [entry.to_wire()])
        self.assertEqual(kept["evidence"], [hit.to_wire()])
        self.assertEqual(kept["provenance"], self.turn.provenance)
        timings = kept["timings_ms"]
        assert isinstance(timings, dict)
        self.assertEqual(timings["cited_cases"], 200.0)

    def test_out_of_corpus_snapshot_and_court_keep_only_the_case_cite_vocabulary(self) -> None:
        private = "[FICTIONAL TEST ONLY] violet snapshot citation sentinel"
        cite = {"type": "case_cite", "resolved": "unresolved"}
        court = "fictional-court"
        section = {"type": "bare_section", "resolved": "unresolved"}
        self.turn.provenance = {"out_of_corpus_objects": [
            *({**cite, "snapshot": verdict, "court": court, "volume": 999, "year": 2098, "reporter": private}
              for verdict in SNAPSHOT_VERDICTS),
            {**cite, "snapshot": private, "court": court},
            {**cite, "snapshot": SNAPSHOT_VERDICTS[0], "court": private},
            {**cite, "snapshot": None, "court": "x" * 129},
            {**section, "snapshot": SNAPSHOT_VERDICTS[0], "court": court},
        ]}

        kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert kept is not None
        self.assertEqual(kept["out_of_corpus_objects"], [
            *({**cite, "snapshot": verdict, "court": court} for verdict in SNAPSHOT_VERDICTS),
            {**cite, "court": court},
            {**cite, "snapshot": SNAPSHOT_VERDICTS[0]},
            cite,
            section,
        ])
        self.assertEqual(kept["provenance"], {})
        self.assertNotIn(private, repr(self.dispatch.call_args.args))

    def test_volume_wait_is_projected_into_the_row_timings_only(self) -> None:
        self.turn.outcome = "reply"
        self.turn.timings_ms = {"total": 17.0}
        for wait, value in ((None, {}), (4.25, {"snapshot_volumes": 4.25}), (-1.0, {"snapshot_volumes": 0.0}),
                            (float("inf"), {})):
            with self.subTest(wait=wait):
                self.turn.snapshot_volumes_ms = wait
                kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                self.assertEqual(kept["timings_ms"], {"total": 17.0, **value})
                self.assertEqual(self.turn.timings_ms, {"total": 17.0})

    def test_dispatched_columns_follow_the_migration_in_order(self) -> None:
        sql = MIGRATION.read_text(encoding="utf-8")
        ddl = re.search(r"CREATE TABLE IF NOT EXISTS (\w+) \(\n(.*?)\n\) PARTITION", sql, re.DOTALL)
        partition = re.search(r"CREATE OR REPLACE FUNCTION (\w+)\(", sql)
        assert ddl is not None and partition is not None
        id_column, at_column, *columns = re.findall(r"^    ([a-z_]+) [a-z]+", ddl[2], re.MULTILINE)
        self.assertEqual((id_column, at_column), ("id", "at"))
        added = (ROOT / "migrations/0070_turn_log_failure_cause.sql").read_text(encoding="utf-8")
        columns.extend(re.findall(r"ALTER TABLE turn_log ADD COLUMN IF NOT EXISTS ([a-z_]+) [a-z]+;", added))
        self.assertEqual(turnlog.TURN_LOG_COLUMNS, tuple(columns))

        self.assertEqual(self.turn.sent_count, 0)
        self.turn.sent_count = 2
        kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert kept is not None
        self.assertEqual(tuple(kept), turnlog.TURN_LOG_COLUMNS)
        self.dispatch.assert_called_once()
        table, function, names, values = self.dispatch.call_args.args
        self.assertEqual((table, function, names), (ddl[1], partition[1], tuple(columns)))
        self.assertEqual(len(values), len(columns))

    def test_failure_cause_is_kept_only_on_a_failed_row(self) -> None:
        failure = store_failure("dense", error=OSError("Fictitious store error"))
        self.turn.failure_state = failure.state
        self.turn.failure_word = failure.word
        self.turn.failure_cause = failure.cause
        for outcome in (*get_args(turnlog.Outcome), None):
            with self.subTest(outcome=outcome):
                self.turn.outcome = outcome
                self.dispatch.reset_mock()
                kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                assert kept is not None
                expected = failure.cause if outcome == "failed" else None
                self.assertEqual(kept["failure_cause"], expected)
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                self.assertEqual(dict(zip(columns, values, strict=True))["failure_cause"], expected)
        self.turn.outcome = "failed"
        self.turn.failure_state = State.STORE_REPLY_INVALID
        self.turn.failure_cause = TurnFailure(State.STORE_REPLY_INVALID, "dense", cause="503").cause
        self.assertIsNone(turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["failure_cause"])

    def test_form_request_marks_only_the_log_copy_of_provenance(self) -> None:
        reply: dict[str, object] = {"history": {"entries": 2}}
        self.turn.provenance = reply
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertEqual(kept["provenance"], reply)
        self.assertNotIn("form_request", reply)
        self.turn.has_form_request = True
        # A stray text value under the same key must never survive the projection.
        reply["form_request"] = SENTINEL
        recorded = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert recorded is not None
        self.assertEqual(recorded["provenance"], {"history": {"entries": 2}, "form_request": True})
        self.assertNotIn(SENTINEL, repr(self.dispatch.call_args.args))
        self.assertEqual(reply["form_request"], SENTINEL)

    def test_form_request_creates_provenance_on_an_early_failure(self) -> None:
        self.turn.outcome = "failed"
        self.turn.failure_state = State.STORE_REPLY_INVALID
        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        self.assertIsNone(kept["provenance"])
        self.turn.has_form_request = True
        recorded = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert recorded is not None
        self.assertEqual(recorded["provenance"], {"form_request": True})
        self.assertIsNone(self.turn.provenance)

    def test_plan_mode_is_kept_in_the_dispatched_row(self) -> None:
        for mode in ("on", "fallback"):
            with self.subTest(mode=mode):
                self.dispatch.reset_mock()
                self.turn.plan_mode = mode
                self.turn.provenance = {"plan_mode": mode}
                turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                row = dict(zip(columns, values, strict=True))
                self.assertEqual(row["plan_mode"], mode)
                self.assertEqual(json.loads(row["provenance"]), self.turn.provenance)

    def test_reasoning_end_marks_accept_only_nonnegative_integers(self) -> None:
        attempt = turnlog.AttemptCounters(thinking=True)
        self.turn.engine_counters = [
            attempt,
            replace(attempt, reasoning_end_marks=0),
            replace(attempt, reasoning_end_marks=2),
            *(replace(attempt, reasoning_end_marks=cast(int, invalid)) for invalid in (-1, "2", 2.0, True, False)),
        ]
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)

        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        counts = [entry["reasoning_end_marks"] for entry in json.loads(row["engine_counters"])]
        self.assertEqual(counts, [None, 0, 2, None, None, None, None, None])

    def test_projects_the_row_without_free_text(self) -> None:
        self.turn.chat_id = SENTINEL
        self.turn.message_id = "x" * 129
        planned = plan.QueryPlan(
            intent="doctrinal", sub_queries=(SENTINEL, "Fictitious second query"), case_names=(),
            case_names_dropped=0, history_messages=0, completion_tokens=None,
        )
        self.turn.plan_mode = planned.mode
        provenance = {
            "plan_mode": planned.mode, "route": planned.intent, "plan": plan_provenance(planned),
            "sub_queries": [{"source": "plan", "index": index} for index, _ in enumerate(planned.sub_queries, start=1)],
            "legs": {"dense_1": {"returned": 2}},
            "final_set": {"scope_dropped": 0},
            "support": {"out_of_corpus_scope": False},
        }
        objects = [
            {"index": 0, "type": "reporter", "resolved": "fixture-court", "hits": 2, "text": SENTINEL},
            {"index": 1, "type": SENTINEL, "resolved": {"text": SENTINEL}},
            {"index": 2, "type": "case_cite", "resolved": "unresolved_in_scope", "citing_hits": 2},
            {"type": "court", "resolved": "fixture-circuit"},
        ]
        self.turn.provenance = {**provenance, "out_of_corpus_objects": objects}
        entry = {
            "chunk_id": "fixture-chunk", "pool_rank": 1, "score": 0.25, "leg_ranks": {"dense_1": 1, "lexical_2": 2},
            "dupe_cluster": "fixture-cluster", "boilerplate": False, "pinned": True, "object": 0,
            "authority_tier": "circuit_published",
            "reserved": "controlling", "controlling_rank": 2, "matter_rank": None,
            "rank": 2, "stage2_score": 0.0,
        }
        self.turn.pool = [
            {**entry, "text": SENTINEL},
            {
                **entry, "chunk_id": SENTINEL, "dupe_cluster": SENTINEL, "authority_tier": "fixture-unrecognized-tier",
                "reserved": SENTINEL, "controlling_rank": True, "rank": 1, "stage2_score": float("nan"),
            },
        ]
        hit = FinalHit(7, "fixture-chunk", 1, 2, 0.0, "circuit_published", "pin", 0, "fixture-opinion", 3)
        self.turn.evidence = [hit, SimpleNamespace(
            number=0, chunk_id=SENTINEL, pool_rank=True, rank=-1, stage2_score=float("nan"), authority_tier=SENTINEL,
            seat=SENTINEL, object=False, doc_id=SENTINEL, tokens=0, caption=SENTINEL, text=SENTINEL,
        )]
        budget = 23
        self.turn.engine_counters = [
            turnlog.AttemptCounters(True, "length", 12, 7, 3, thinking_budget=budget, reasoning_end_marks=2),
            turnlog.AttemptCounters(False, SENTINEL, -1, 4, call="repair"),
        ]
        citations = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=True, resolved=-1, outside_final_set=2, malformed=1,
            full=1, short=0, sections={"majority": 1, "heading": 2, "table": 3, "dissent": -1, SENTINEL: 1},
            badges={"persuasive": 1, "published": 1, "unknown": True, SENTINEL: 1},
            footnotes_unnumbered=0, docket_form=0, entries=(
                citation.TagEntry(1, 7, "fixture-chunk", risk="negative"),
                citation.TagEntry(2, 8, reason="outside_final_set"),
                citation.TagEntry(3, None, reason="malformed"),
                citation.TagEntry(
                    4, 0, SENTINEL, cast(citation.TagFailureReason, SENTINEL), cast(citation.RiskState, SENTINEL),
                ),
            ), entries_truncated=False,
            risk={"negative": 1, "caution": 2, SENTINEL: 1},
            bare_markers=True,
            bare_marker_entries=(
                citation.BareMarkerEntry(1, hit.number, hit.chunk_id),
                citation.BareMarkerEntry(2, 0, None),
                citation.BareMarkerEntry(0, -1, SENTINEL),
            ),
            bare_marker_entries_truncated=cast(bool, SENTINEL),
            bare_markers_removed=-1,
            separator_runs=citation.SeparatorRunCounts(punctuation=-1, word=True),
        )
        check = "tag_resolution"
        quote_check = next(check.id for check in hold.CHECKS if check.id == "quote_verbatim")
        position = hold.Position(2, 1)
        removed = hold.HoldEntry(
            position, check, "outside_final_set", (hit.number, 8, True, -2),
            (hit.chunk_id, SENTINEL, "fixture-unknown-chunk"), "removed",
        )
        quote_held = hold.HoldEntry(
            hold.Position(2, 3), quote_check, "not_in_passage", (hit.number,), (hit.chunk_id,), "removed", ordinal=2,
        )
        self.turn.gate_report = hold.HoldReport(
            sentence_rule=hold.SENTENCE_RULE, kind_rule=kinds.KIND_RULE, freeform_rule=freeform.FREEFORM_RULE,
            release_unit=cast(Literal["paragraph"], SENTINEL),
            paragraphs_released=True, sentences_checked=3, source_claims=2, source_claims_shown=-1,
            kinds={"source_claim": 2, "user_fact": True, "analysis": -1, cast(kinds.SentenceKind, SENTINEL): 7},
            checks={check: hold.CheckCounts(2, -1, 1), quote_check: hold.CheckCounts(1, 0, 1), SENTINEL: hold.CheckCounts(9, 0, 0)},
            entries=(
                removed, replace(removed, reason="malformed"),
                hold.HoldEntry(hold.Position(2, 2), check, "malformed", (), (), "repaired"),
                quote_held, replace(quote_held, ordinal=True),
                hold.HoldEntry(hold.Position(0, True), SENTINEL, SENTINEL, (), (SENTINEL,), cast(hold.HeldEnd, SENTINEL)),
            ),
            entries_truncated=False, citations=citations,
            sentences=hold.CheckCounts(3, True, -1),
            tallies={
                quote_check: {
                    "read": 3, "passed": True, "unjudged": -1, "not_in_passage": 2,
                    "bracket_too_wide": cast(int, SENTINEL), SENTINEL: 1,
                },
                "nested_citation": {"names": 5, "name_sentences": 2, SENTINEL: 99},
                "details": {
                    "read": 3, "matched": 2, "unmatched_number": 1, "sentences_number": 1,
                    "names_read": 9, "names_unmatched": 4, "sentences_unmatched_name": 2,
                    "number_words_read": 12, "number_words_passages_lack": 6, "number_words_all_sources_lack": 3,
                    "user_held": True, "sentences_time": -1, "unmatched_date": cast(int, SENTINEL), SENTINEL: 9,
                },
                "web_link": {"read": 5, "quoted": 2, "user_held": True, "held": -1, SENTINEL: 9},
                check: {"read": 99},
            },
        )
        self.turn.repair = repair.RepairOutcome(
            thinking_arm=cast(Literal["off"], SENTINEL),
            sent=True, outcome=cast(repair.RepairWord, SENTINEL),
            tag_counts=repair.RewriteTagCounts(3, -1, 2, True, bare_markers=True),
            ends={position: (citation.TextPiece(SENTINEL),)}, finish_reason="stop", usage=None, trip=None,
        )

        kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert kept is not None
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        self.assertNotIn(SENTINEL, repr(self.dispatch.call_args.args))
        self.assertIsNone(row["chat_id"])
        self.assertIsNone(row["message_id"])
        self.assertEqual(json.loads(row["provenance"]), provenance)
        self.assertEqual(self.turn.provenance["out_of_corpus_objects"], objects)
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), [
            {"type": "reporter", "resolved": "fixture-court"},
            {"type": "unknown", "resolved": "unresolved"},
            {"type": "case_cite", "resolved": "unresolved_in_scope"},
            {"type": "court", "resolved": "fixture-circuit"},
        ])
        self.assertEqual(json.loads(row["pool"]), [
            entry, {**entry, "chunk_id": None, "dupe_cluster": None, "authority_tier": None,
                    "reserved": None, "controlling_rank": None, "rank": 1, "stage2_score": None},
        ])
        self.assertEqual(json.loads(row["evidence"]), [hit.to_wire(), dict.fromkeys(hit.to_wire())])
        for column in ("provenance", "out_of_corpus_objects", "pool", "evidence", "engine_counters", "gate_report"):
            with self.subTest(column=column):
                self.assertEqual(kept[column], json.loads(row[column]))
        self.assertEqual(json.loads(row["engine_counters"]), [
            {"call": "answer", "thinking": True, "thinking_budget": budget, "finish_reason": "length",
             "prompt_tokens": 12, "completion_tokens": 7, "reasoning_tokens": 3, "reasoning_end_marks": 2},
            {"call": "repair", "thinking": False, "thinking_budget": None, "finish_reason": None,
             "prompt_tokens": None, "completion_tokens": 4, "reasoning_tokens": None, "reasoning_end_marks": None},
        ])
        self.assertEqual(json.loads(row["gate_report"]), {
            "citation_format": citation.CITATION_FORMAT,
            "quote_rule": quotes.QUOTE_RULE,
            "pincite_rule": pincite.PINCITE_RULE,
            "quotes": {"read": 3, "not_in_passage": 2},
            "nested": {"names": 5, "name_sentences": 2},
            "details": {
                "read": 3, "matched": 2, "unmatched_number": 1, "sentences_number": 1,
                "names_read": 9, "names_unmatched": 4, "sentences_unmatched_name": 2,
                "number_words_read": 12, "number_words_passages_lack": 6, "number_words_all_sources_lack": 3,
            },
            "links": {"read": 5, "quoted": 2},
            "tag_resolution": {"tags": None, "resolved": None, "unresolved": 2, "malformed": 1},
            "bare_markers": {
                "count": None,
                "entries": [
                    {"ordinal": 1, "number": hit.number, "chunk_id": hit.chunk_id},
                    {"ordinal": 2, "number": 0, "chunk_id": None},
                    {"ordinal": None, "number": None, "chunk_id": None},
                ],
                "entries_truncated": None,
            },
            "citations": {
                "full": 1, "short": 0, "sections": {"majority": 1, "heading": 2, "table": 3}, "badges": {"persuasive": 1},
                "bare_markers_removed": None,
                "separator_runs": {"punctuation": None, "word": None},
                "risk": {"negative": 1, "caution": 2},
                "footnotes_unnumbered": 0, "docket_form": 0,
                "pincites": {}, "pincite_basis": {}, "unpinciteable_lines": 0, "pincite_hits": [],
            },
            "entries": [
                {"ordinal": 1, "number": 7, "chunk_id": "fixture-chunk", "reason": None, "risk": "negative"},
                {"ordinal": 2, "number": 8, "chunk_id": None, "reason": "outside_final_set", "risk": None},
                {"ordinal": 3, "number": None, "chunk_id": None, "reason": "malformed", "risk": None},
                {"ordinal": 4, "number": None, "chunk_id": None, "reason": None, "risk": None},
            ],
            "entries_truncated": False,
            "sentence_rule": hold.SENTENCE_RULE,
            "kind_rule": kinds.KIND_RULE,
            "freeform_rule": freeform.FREEFORM_RULE,
            "link_rule": links.LINK_RULE,
            "detail_rule": details.DETAIL_RULE,
            "equivalence_list": details.EQUIVALENCE_LIST,
            "hold": {
                "release_unit": None,
                ANALYSIS_REPAIR: "off",
                PARAPHRASE_PINCITE: "off",
                "lean_rule": lean.LEAN_RULE,
                "lean": {key: dict.fromkeys(lean.LEAN_SHAPES, 0) for key in ("read", "removed")},
                "heading_rule": HEADING_RULE,
                "headings": {"shown": 0, "dropped": 0, "removed": 0},
                "paragraphs_released": None, "sentences_checked": 3, "source_claims": 2, "source_claims_shown": None,
                "kinds": {"source_claim": 2},
                "sentences": {"held": 3, "repaired": None, "removed": None},
                "checks": {
                    check: {"held": 2, "repaired": None, "removed": 1},
                    quote_check: {"held": 1, "repaired": 0, "removed": 1},
                },
                "entries": [
                    {
                        "position": {"paragraph": 2, "sentence": 1}, "check": check, "reason": reason,
                        "quotation": None, "tag_numbers": [hit.number, 8],
                        "chunk_ids": [hit.chunk_id, "fixture-unknown-chunk"], "end": "removed",
                    }
                    for reason in ("outside_final_set", "malformed")
                ] + [
                    {
                        "position": {"paragraph": 2, "sentence": 2}, "check": check, "reason": "malformed",
                        "quotation": None, "tag_numbers": [], "chunk_ids": [], "end": "repaired",
                    },
                    *[
                        {
                            "position": {"paragraph": 2, "sentence": 3}, "check": quote_check, "reason": "not_in_passage",
                            "quotation": ordinal, "tag_numbers": [hit.number], "chunk_ids": [hit.chunk_id], "end": "removed",
                        }
                        for ordinal in (2, None)
                    ],
                    {
                        "position": {"paragraph": None, "sentence": None}, "check": None, "reason": None,
                        "quotation": None, "tag_numbers": [], "chunk_ids": [], "end": None,
                    },
                ],
                "entries_truncated": False,
            },
            "repair": {
                "thinking_arm": None, "sent": None, "outcome": None,
                "tag_resolution": {"tags": 3, "resolved": None, "unresolved": 2, "malformed": None},
                "bare_markers": None,
            },
        })
        self.assertIsNone(row["support_level"])
        self.assertEqual(json.loads(row["misses"]), [
            {
                "kind": "sentence_removed", "position": {"paragraph": position.paragraph, "sentence": position.sentence},
                "check": check, "reason": "outside_final_set", "chunk_ids": [hit.chunk_id], "stage2_scores": [hit.stage2_score],
            },
            {
                "kind": "sentence_removed", "position": {"paragraph": 2, "sentence": 3},
                "check": quote_check, "reason": "not_in_passage", "chunk_ids": [hit.chunk_id], "stage2_scores": [hit.stage2_score],
            },
        ])

    def test_free_citation_uses_the_declared_rule_and_removed_sentence_misses(self) -> None:
        base = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        reasons = get_args(freeform.FreeCitationReason)
        entries = tuple(
            hold.HoldEntry(hold.Position(1, number), "free_citation", reason, (), (), "removed")
            for number, reason in enumerate(reasons, 1)
        )
        counts = hold.CheckCounts(len(entries), 0, len(entries))
        self.turn.gate_report = replace(base, checks={"free_citation": counts}, entries=entries, sentences=counts)

        values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)

        projected = cast(dict[str, Any], values["gate_report"])
        self.assertEqual(projected["freeform_rule"], freeform.FREEFORM_RULE)
        self.assertEqual(projected["hold"]["checks"], {"free_citation": {
            "held": len(entries), "repaired": 0, "removed": len(entries),
        }})
        shared = [
            {"position": {"paragraph": 1, "sentence": number}, "check": "free_citation", "reason": reason, "chunk_ids": []}
            for number, reason in enumerate(reasons, 1)
        ]
        self.assertEqual(projected["hold"]["entries"], [
            {**entry, "quotation": None, "tag_numbers": [], "end": "removed"} for entry in shared
        ])
        self.assertEqual(values["misses"], [
            {**entry, "kind": "sentence_removed", "stage2_scores": []} for entry in shared
        ])

        self.turn.gate_report = replace(self.turn.gate_report, freeform_rule=True)
        invalid = cast(dict[str, object], turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["gate_report"])
        self.assertIsNone(invalid["freeform_rule"])

    def test_details_reasons_and_versions_use_the_declared_shape(self) -> None:
        self.assertEqual(turnlog._CHECK_REASONS["details"], get_args(details.FigureType))
        base = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        for versions, expected in (((7101, 7102), (7101, 7102)), ((True, 0), (None, None))):
            with self.subTest(versions=versions):
                self.turn.gate_report = replace(base, detail_rule=versions[0], equivalence_list=versions[1])
                row = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                report = cast(dict[str, object], row["gate_report"])
                self.assertEqual((report["detail_rule"], report["equivalence_list"]), expected)

    def test_projects_bounded_pincite_counts_using_the_declared_words_and_ids(self) -> None:
        first = FinalHit(1, "fixture-pinned-chunk", 1, 1, None, "state_home", "score", None, "fixture-opinion", 3)
        second = replace(first, number=2, chunk_id="fixture-other-chunk")
        self.turn.evidence = (first, second)
        report = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        counts = {"pinned": 1, "ranged": 2, "no_reporter": 3, "no_anchor": 4, "unbound": 5, "uncovered": 6}
        self.turn.gate_report = replace(report, citations=replace(
            report.citations,
            pincites={**counts, "unpinciteable": 5, SENTINEL: 4},
            pincite_basis={"quotation": 3, "passage": 17, "span": 1, SENTINEL: 2},
            unpinciteable_lines=2,
            pincite_hits=(
                citation.PinciteHitCounts(first.number, first.chunk_id, {"pinned": 1, SENTINEL: 1}),
                citation.PinciteHitCounts(True, SENTINEL, {"ranged": 2, "unbound": -1, "uncovered": True}),
                citation.PinciteHitCounts(second.number + 1, "fixture-extra-chunk", {"no_anchor": 1}),
            ),
        ))

        kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        projected = cast(dict[str, object], kept["gate_report"])
        self.assertEqual(projected["pincite_rule"], pincite.PINCITE_RULE)
        citations = cast(dict[str, object], projected["citations"])
        expected = {
            "pincites": counts,
            "pincite_basis": {"quotation": 3, "passage": 17, "span": 1},
            "unpinciteable_lines": 2,
            "pincite_hits": [
                {"number": first.number, "chunk_id": first.chunk_id, "pincites": {"pinned": 1}},
                {"number": None, "chunk_id": None, "pincites": {"ranged": 2}},
            ],
        }
        self.assertEqual({key: citations[key] for key in expected}, expected)
        self.assertNotIn(SENTINEL, repr(projected))

    def test_row_caps_bare_marker_entries_and_keeps_the_counts(self) -> None:
        limit = citation.TAG_ENTRY_LIMIT
        entries = tuple(citation.BareMarkerEntry(ordinal, 0, None) for ordinal in range(1, limit + 2))
        report = hold.ParagraphHold((), PARAGRAPH_CONFIG, **citation_inputs()).report
        self.turn.repair = repair.RepairOutcome(
            thinking_arm="off", sent=1, outcome="complete",
            tag_counts=repair.RewriteTagCounts(0, 0, 0, 0, bare_markers=2),
            ends={}, finish_reason="stop", usage=None, trip=None,
        )
        for kept_entries, cut in ((entries, False), (entries[:limit], True)):
            with self.subTest(cut=cut):
                self.turn.gate_report = replace(report, citations=replace(
                    report.citations, bare_markers=len(entries), bare_marker_entries=kept_entries,
                    bare_marker_entries_truncated=cut, bare_markers_removed=1,
                ))
                values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                projected = cast(dict[str, dict[str, object]], values["gate_report"])
                self.assertEqual(projected["bare_markers"], {
                    "count": len(entries),
                    "entries": [{"ordinal": ordinal, "number": 0, "chunk_id": None} for ordinal in range(1, limit + 1)],
                    "entries_truncated": True,
                })
                self.assertEqual(projected["citations"], {
                    "full": 0, "short": 0, "bare_markers_removed": 1, "separator_runs": {"punctuation": 0, "word": 0},
                    "sections": {}, "badges": {}, "risk": {}, "footnotes_unnumbered": 0, "docket_form": 0,
                    "pincites": {}, "pincite_basis": {}, "unpinciteable_lines": 0, "pincite_hits": [],
                })
                self.assertEqual(projected["repair"]["bare_markers"], 2)

    def test_separator_runs_null_invalid_counts_and_invalid_records(self) -> None:
        report = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        for counts, expected in (
            (citation.SeparatorRunCounts(2, 3), {"punctuation": 2, "word": 3}),
            (citation.SeparatorRunCounts(-1, 0), {"punctuation": None, "word": 0}),
            (citation.SeparatorRunCounts(0, True), {"punctuation": 0, "word": None}),
            (citation.SeparatorRunCounts(cast(int, 1.0), cast(int, SENTINEL)), {"punctuation": None, "word": None}),
            ({"punctuation": 2, "word": 3}, {"punctuation": None, "word": None}),
        ):
            with self.subTest(counts=counts):
                self.turn.gate_report = replace(report, citations=replace(
                    report.citations, separator_runs=cast(citation.SeparatorRunCounts, counts),
                ))
                values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                projected = cast(dict[str, dict[str, object]], values["gate_report"])
                self.assertEqual(projected["citations"]["separator_runs"], expected)

    def test_gate_report_is_kept_only_for_turns_that_can_send_generator_text(self) -> None:
        paragraph_hold = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs())
        paragraph_hold.feed(citation.TagReader(()).feed("A fictitious passage. [SRC:1]"))
        paragraph_hold.finish()
        result = paragraph_hold.resolve()
        assert result is not None
        self.turn.gate_report = result.report
        cases: tuple[tuple[turnlog.Outcome, SupportLevel, bool], ...] = (
            ("complete", "ok", True), ("truncated", "thin", True), ("tripped", "ok", True),
            ("failed", "ok", True), ("disconnected", "ok", True), ("unverified", "ok", True),
            ("reply", "ok", False), ("abstained", "none", False), ("complete", "none", False),
        )
        for outcome, level, kept in cases:
            with self.subTest(outcome=outcome, level=level):
                self.turn.outcome = outcome
                self.turn.support_level = level
                report = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["gate_report"]
                self.assertEqual(report is not None, kept)

    def test_kind_check_reasons_and_immediate_removal_reach_the_row(self) -> None:
        for check in ("analysis_rule", "user_fact"):
            with self.subTest(check=check):
                self.assertEqual(turnlog._CHECK_REASONS[check], get_args(kinds.DetailType))

        paragraph_hold = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs())
        paragraph_hold.feed((citation.TextPiece(f"{SENTINEL} charged $719."),))
        (release,) = paragraph_hold.finish()
        self.turn.outcome = "complete"
        self.turn.support_level = "ok"
        self.turn.gate_report = release.report
        kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        assert kept is not None
        self.assertEqual(kept["misses"], [{
            "kind": "sentence_removed", "position": {"paragraph": 1, "sentence": 1},
            "check": "analysis_rule", "reason": "figure", "chunk_ids": [], "stage2_scores": [],
        }])
        report = cast(dict[str, dict[str, object]], kept["gate_report"])["hold"]
        self.assertEqual(report["kinds"], {"source_claim": 0, "user_fact": 0, "analysis": 1})
        self.assertEqual(
            cast(dict[str, object], report["checks"])["analysis_rule"], {"held": 0, "repaired": 0, "removed": 1},
        )
        self.assertNotIn(SENTINEL, repr(kept))

    def test_link_rule_and_counts_project_only_the_allowed_values(self) -> None:
        base = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        self.assertEqual(base.link_rule, links.LINK_RULE)
        self.assertEqual(turnlog._CHECK_REASONS["web_link"], get_args(links.LinkReason))
        counts = {"read": 7, "quoted": 2, "user_held": 3, "held": 2}
        for version, expected in ((links.LINK_RULE, links.LINK_RULE), (0, None), (-1, None), (True, None), (SENTINEL, None)):
            with self.subTest(version=version):
                self.turn.gate_report = replace(base, link_rule=cast(int, version), tallies={"web_link": counts})
                report = cast(dict[str, object], turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["gate_report"])
                self.assertEqual(report["link_rule"], expected)
                self.assertEqual(report["links"], counts)
                self.assertNotIn(SENTINEL, repr(report))
        for invalid in (None, SENTINEL, {"read": True, "quoted": -1, "user_held": SENTINEL, "held": 0, SENTINEL: 7}):
            with self.subTest(invalid=invalid):
                self.turn.gate_report = replace(base, tallies={"web_link": cast(Mapping[str, int], invalid)})
                report = cast(dict[str, object], turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["gate_report"])
                self.assertEqual(report["links"], {"held": 0} if isinstance(invalid, dict) else {})
                self.assertNotIn(SENTINEL, repr(report))

    def test_lean_rule_and_counts_project_only_the_allowed_values(self) -> None:
        base = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        unknown = cast(lean.LeanShape, SENTINEL)
        counts = hold.LeanCounts(
            read={"restatement": 7, "list_item": True, "ordinal": -1, unknown: 9},
            removed={"restatement": cast(int, SENTINEL), "list_item": 0, "ordinal": 2, unknown: 3},
        )
        for version, expected in ((lean.LEAN_RULE, lean.LEAN_RULE), (0, None), (-1, None), (True, None), (SENTINEL, None)):
            with self.subTest(version=version):
                self.turn.gate_report = replace(base, lean_rule=cast(int, version), lean=counts)
                row = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                report = cast(dict[str, dict[str, object]], row["gate_report"])["hold"]
                self.assertEqual(report["lean_rule"], expected)
                self.assertEqual(report["lean"], {"read": {"restatement": 7}, "removed": {"list_item": 0, "ordinal": 2}})
                self.assertNotIn(SENTINEL, repr(report))

    def test_lean_removal_has_a_count_and_no_sentence_removed_miss(self) -> None:
        paragraph_hold = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs())
        paragraph_hold.feed((citation.TextPiece(f"{SENTINEL} charged $719. In other words, the clerk recorded a charge."),))
        (release,) = paragraph_hold.finish()
        self.assertEqual(release.sentences[1].reason, notice.LEANED_ON_REMOVED)
        self.turn.outcome = "complete"
        self.turn.support_level = "ok"
        self.turn.gate_report = release.report
        row = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        report = cast(dict[str, dict[str, object]], row["gate_report"])["hold"]
        counts = dict.fromkeys(lean.LEAN_SHAPES, 0) | {"restatement": 1}
        self.assertEqual(report["lean"], {"read": counts, "removed": counts})
        self.assertEqual(row["misses"], [{
            "kind": "sentence_removed", "position": {"paragraph": 1, "sentence": 1},
            "check": "analysis_rule", "reason": "figure", "chunk_ids": [], "stage2_scores": [],
        }])

    def test_heading_rule_and_counts_project_only_the_allowed_values(self) -> None:
        base = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        counts = hold.HeadingCounts(shown=7, dropped=3, removed=2)
        for version, expected in ((HEADING_RULE, HEADING_RULE), (0, None), (-1, None), (True, None), (SENTINEL, None)):
            with self.subTest(version=version):
                self.turn.gate_report = replace(base, heading_rule=cast(int, version), headings=counts)
                row = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                report = cast(dict[str, dict[str, object]], row["gate_report"])["hold"]
                self.assertEqual(report["heading_rule"], expected)
                self.assertEqual(report["headings"], {"shown": 7, "dropped": 3, "removed": 2})
                self.assertNotIn(SENTINEL, repr(report))
        for invalid in (hold.HeadingCounts(True, -1, cast(int, SENTINEL)), None, SENTINEL):
            with self.subTest(counts=invalid):
                self.turn.gate_report = replace(base, headings=cast(hold.HeadingCounts, invalid))
                row = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                report = cast(dict[str, dict[str, object]], row["gate_report"])["hold"]
                self.assertEqual(report["headings"], {"shown": None, "dropped": None, "removed": None})
                self.assertNotIn(SENTINEL, repr(report))

    def test_unverified_answer_records_only_dropped_and_removed_headings(self) -> None:
        draft = (
            "## Lantern\nThe fictitious ferry waits.\n\n"
            "## 729 days\nThe fictitious gate waits.\n\n"
            "## Harbor\nThe fictitious record failed [SRC:9]."
        )
        reader = citation.TagReader(())
        gate = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs())
        self.assertEqual(gate.feed(reader.feed(draft)) + gate.finish(reader.finish()), ())
        (held,) = gate.held_sentences
        final = gate.resolve({held.sentence.position: None})
        assert final is not None
        self.assertEqual((final.end, final.text), ("unverified", notice.NOTHING_SURVIVES_NOTICE))
        self.turn.outcome = final.end
        self.turn.support_level = "ok"
        self.turn.gate_report = final.report
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        report = json.loads(row["gate_report"])["hold"]
        self.assertEqual(report["heading_rule"], HEADING_RULE)
        self.assertEqual(report["headings"], {"shown": 0, "dropped": 1, "removed": 1})
        self.assertEqual(report["sentences_checked"], 6)
        self.assertEqual(report["sentences"], {"held": 1, "repaired": 0, "removed": 2})
        self.assertEqual(
            [(entry["position"], entry["check"], entry["reason"]) for entry in report["entries"]],
            [({"paragraph": 2, "sentence": 1}, "analysis_rule", "figure"),
             ({"paragraph": 3, "sentence": 2}, "tag_resolution", "outside_final_set")],
        )
        self.assertEqual([miss["position"] for miss in json.loads(row["misses"])], [entry["position"] for entry in report["entries"]])

    def test_gate_report_keeps_only_admitted_paraphrase_pincite_arms(self) -> None:
        report = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        for value, expected in (("off", "off"), ("on", "on"), (SENTINEL, None), (True, None), (None, None)):
            with self.subTest(value=value):
                self.turn.gate_report = replace(report, paraphrase_pincite=cast(ParaphrasePinciteArm, value))
                kept = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                projected = cast(dict[str, dict[str, object]], kept["gate_report"])
                self.assertEqual(projected["hold"][PARAPHRASE_PINCITE], expected)
                self.assertNotIn(SENTINEL, repr(projected))

    def test_gate_report_keeps_only_admitted_analysis_repair_arms(self) -> None:
        """Keep E57's arm as a vocabulary word in the turn's row."""
        report = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        self.turn.outcome = "complete"
        self.turn.support_level = "ok"
        for value, expected in (("off", "off"), ("on", "on"), (SENTINEL, None), (True, None), (None, None)):
            with self.subTest(value=value):
                self.turn.gate_report = replace(report, analysis_repair=cast(AnalysisRepairArm, value))
                kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                assert kept is not None
                projected = cast(dict[str, dict[str, object]], kept["gate_report"])
                self.assertEqual(projected["hold"][ANALYSIS_REPAIR], expected)
                self.assertNotIn(SENTINEL, repr(projected))

    def test_gate_report_keeps_only_admitted_release_units(self) -> None:
        report = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report
        self.turn.outcome = "complete"
        self.turn.support_level = "ok"
        for value, expected in (("paragraph", "paragraph"), ("sentence", "sentence"), (SENTINEL, None), (True, None), (None, None)):
            with self.subTest(value=value):
                self.turn.gate_report = replace(report, release_unit=cast(ReleaseUnit, value))
                kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                assert kept is not None
                projected = cast(dict[str, dict[str, object]], kept["gate_report"])
                self.assertEqual(projected["hold"][RELEASE_UNIT], expected)
                self.assertNotIn(SENTINEL, repr(projected))

    def test_removal_misses_and_hold_entries_share_the_row_bound(self) -> None:
        limit = hold.HOLD_ENTRY_LIMIT
        check = "tag_resolution"
        self.turn.outcome = "unverified"
        self.turn.support_level = "ok"
        entries = tuple(
            hold.HoldEntry(hold.Position(1, sentence), check, "malformed", (), (), "removed")
            for sentence in range(1, limit + 2)
        )
        self.turn.gate_report = replace(
            hold.ParagraphHold((), PARAGRAPH_CONFIG, **citation_inputs()).report, entries=entries, entries_truncated=False,
            checks={check: hold.CheckCounts(len(entries), 0, len(entries))},
        )
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        report = json.loads(row["gate_report"])["hold"]
        misses = json.loads(row["misses"])
        self.assertTrue(report["entries_truncated"])
        self.assertEqual(report["checks"][check]["removed"], len(entries))
        self.assertEqual(len(report["entries"]), limit)
        self.assertEqual([miss["position"] for miss in misses], [entry["position"] for entry in report["entries"]])

    def test_evidence_validates_seat_score_and_token_count(self) -> None:
        hit = FinalHit(1, "fixture-chunk", 2, 1, 1.0, "state_home", "controlling", None, "fixture-opinion", 3)
        cases = (
            ("controlling", 1, 3, "controlling", 1, 3),
            ("amendment", 0.9, 3, "amendment", 0.9, 3),
            ("score", None, 1, "score", None, 1),
            ("matter", None, 1, "matter", None, 1),
            ("fixture-seat", 1.1, -1, None, None, None),
            (True, True, True, None, None, None),
            ("pin", -0.1, 2.0, "pin", None, None),
            ("score", "0.5", "3", "score", None, None),
        )
        self.turn.evidence = [SimpleNamespace(**{
            **hit.to_wire(), "seat": seat, "stage2_score": score, "tokens": tokens,
        }) for seat, score, tokens, *_ in cases]
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        evidence = json.loads(dict(zip(columns, values, strict=True))["evidence"])
        self.assertEqual([(item["seat"], item["stage2_score"], item["tokens"]) for item in evidence], [
            (seat, score, tokens) for _, _, _, seat, score, tokens in cases
        ])

    def test_matter_pool_word_rank_timing_and_counts_survive_the_row_projection(self) -> None:
        entry = PoolEntry("fixture-upload", 4, 0.0, (), "fixture-cluster", False, "matter", rank=4, matter_rank=2)
        self.turn.pool = [entry.to_wire(), {**entry.to_wire(), "matter_rank": True, "reserved": SENTINEL}]
        self.turn.timings_ms = {"matters": 187.5}
        group = readycount.Group(readycount.Counts(2, 1, 1), (readycount.FailedEntry(SENTINEL, False, {"empty": 1}),), {})
        documents = readycount.Facts({"fixture-kb": group}, group).provenance()["fixture-kb"]
        self.turn.provenance = {
            "filters": {"floor": {"collections": sorted([MATTERS_COLLECTION, TURN_COLLECTION]), "kb_ids": ["fixture-kb"]}},
            "matters": {
                "gen_id": "fixture-upload-generation", "reservation": 7,
                "by_kb": {"fixture-kb": {"dense": 3, "lexical": 2, "pool_seats": 1, "final_hits": 1,
                                         "documents": documents}},
            },
        }
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        kept, invalid = json.loads(row["pool"])
        self.assertEqual((kept["reserved"], kept["matter_rank"]), ("matter", entry.matter_rank))
        self.assertEqual(invalid, {**entry.to_wire(), "matter_rank": None, "reserved": None})
        self.assertEqual(json.loads(row["provenance"]), self.turn.provenance)
        self.assertEqual(json.loads(row["timings_ms"])["matters"], self.turn.timings_ms["matters"])
        figures = json.loads(row["provenance"])["matters"]["by_kb"]["fixture-kb"]["documents"]
        self.assertEqual(figures, {"ready": 2, "processing": 1, "failed": 1, "total": 4})
        self.assertTrue(all(type(value) is int for value in figures.values()))
        self.assertNotIn(SENTINEL, repr(row))

    def test_attachment_counts_and_elapsed_milliseconds_survive_row_projection(self) -> None:
        counts = {
            "named": 9, "searched": 2, "preparing": 3, "unconfirmed": 1, "failed": 1, "unmapped": 1, "no_room": 1,
        }
        self.turn.timings_ms = {"attachments": 625.0}
        self.turn.provenance = {"attachments": counts}
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 750.0)
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        self.assertEqual(json.loads(row["provenance"]), {"attachments": counts})
        self.assertEqual(json.loads(row["timings_ms"])["attachments"], 625.0)

    def test_controlling_rank_requires_a_positive_integer(self) -> None:
        values = (None, 0, -1, True, 2.0, "2", 2)
        self.turn.pool = [{"controlling_rank": value} for value in values]
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values_written = self.dispatch.call_args.args
        row = dict(zip(columns, values_written, strict=True))
        self.assertEqual([entry["controlling_rank"] for entry in json.loads(row["pool"])], [None] * (len(values) - 1) + [2])

    def test_citation_prior_keeps_the_whole_order_and_timing_on_the_row(self) -> None:
        order = [*range(2, 71), 1]
        self.turn.timings_ms = {"citation_prior": 12.5}
        self.turn.provenance = {"citation_prior": {
            "read": 12, "counted": 3, "shared": 1, "moved": len(order), "unfactored": order,
        }}
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        self.assertEqual(json.loads(row["provenance"]), self.turn.provenance)
        self.assertEqual(json.loads(row["timings_ms"])["citation_prior"], 12.5)

    def test_amendment_pool_word_and_content_free_run_are_kept(self) -> None:
        self.turn.pool = [{"reserved": value} for value in ("controlling", "amendment", None, SENTINEL)]
        self.turn.timings_ms = {"amendment_search": 125.0}
        self.turn.provenance = {"amendment_search": {"ran": True, "triggering_objects": [0], "appended": 1}}
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values = self.dispatch.call_args.args
        row = dict(zip(columns, values, strict=True))
        self.assertEqual([entry["reserved"] for entry in json.loads(row["pool"])], ["controlling", "amendment", None, None])
        self.assertEqual(json.loads(row["provenance"]), self.turn.provenance)
        self.assertEqual(json.loads(row["timings_ms"])["amendment_search"], 125.0)

    def test_support_level_is_held_to_the_vocabulary(self) -> None:
        for level in (*SUPPORT_LEVELS, None, SENTINEL):
            with self.subTest(level=level):
                self.dispatch.reset_mock()
                self.turn.support_level = cast(SupportLevel | None, level)
                turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                row = dict(zip(columns, values, strict=True))
                self.assertEqual(row["support_level"], None if level == SENTINEL else level)
                self.assertIsNone(row["misses"])

    def test_abstention_miss_writes_only_unit_interval_scores_and_bounded_ids(self) -> None:
        chunks = ("fixture-chunk-z", "fixture-chunk-a")
        courts = ("fixture-court-z", "fixture-court-a")
        too_long = "x" * 129
        cases = (
            (turnlog.AbstentionMiss(0.75, 0.25, chunks), 0.75, 0.25, chunks, ()),
            (turnlog.AbstentionMiss(1.1, -0.1, (*chunks, SENTINEL), (*courts, SENTINEL, too_long)), None, None, chunks, courts),
            (turnlog.AbstentionMiss(0.0, None, (), courts), 0.0, None, (), courts),
        )
        for miss, floor, best_score, chunk_ids, scope_courts in cases:
            with self.subTest(miss=miss):
                self.dispatch.reset_mock()
                self.turn.miss = miss
                turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                row = dict(zip(columns, values, strict=True))
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "abstention", "floor": floor, "best_score": best_score, "chunk_ids": list(chunk_ids),
                    "scope_courts": list(scope_courts),
                }])
                self.assertNotIn(SENTINEL, repr(self.dispatch.call_args.args))

    def test_outcome_vocabulary_and_unset_outcome(self) -> None:
        self.assertEqual(set(get_args(turnlog.Outcome)), {
            "reply", "complete", "truncated", "tripped", "abstained", "unverified", "failed", "disconnected",
        })
        cases: tuple[tuple[turnlog.Outcome | None, turnlog.Outcome], ...] = (
            (None, "disconnected"), ("failed", "failed"), ("reply", "reply"),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                self.turn.outcome = outcome
                self.turn.timings_ms = {"total": 12.0}
                elapsed_ms = Mock(return_value=17.0)
                self.dispatch.reset_mock()
                kept = turnlog.record_turn(self.turn, elapsed_ms=elapsed_ms)
                assert kept is not None
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                row = dict(zip(columns, values, strict=True))
                self.assertEqual(row["outcome"], expected)
                timings = {"total": 12.0 if outcome == "reply" else 17.0}
                self.assertEqual(kept["timings_ms"], timings)
                self.assertEqual(json.loads(row["timings_ms"]), timings)
                self.assertEqual(self.turn.timings_ms, {"total": 12.0})
                if outcome == "reply":
                    elapsed_ms.assert_not_called()
                else:
                    elapsed_ms.assert_called_once_with()

    def test_builder_failure_is_silent_and_dispatches_nothing(self) -> None:
        with patch.object(turnlog, "product_version", side_effect=RuntimeError(SENTINEL)):
            self.assertIsNone(turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0))
        self.dispatch.assert_not_called()

    def test_dispatch_failure_is_silent(self) -> None:
        self.dispatch.side_effect = RuntimeError(SENTINEL)
        kept = turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        assert kept is not None
        self.assertEqual(tuple(kept), turnlog.TURN_LOG_COLUMNS)


class Versions(unittest.TestCase):
    def test_product_version_is_read_from_the_initializer_each_time(self) -> None:
        self.assertEqual(turnlog.product_version(), __version__)
        initializer = Path(self.enterContext(tempfile.TemporaryDirectory())) / "__init__.py"
        with patch.object(turnlog, "_PRODUCT_INITIALIZER", initializer):
            for version in ("9000.0.1", "9000.0.2"):
                with self.subTest(version=version):
                    initializer.write_text(f'"""Fictitious product initializer."""\n__version__ = {version!r}\n', encoding="utf-8")
                    self.assertEqual(turnlog.product_version(), version)

    def test_product_version_is_unknown_for_unreadable_or_misshapen_initializers(self) -> None:
        initializer = Path(self.enterContext(tempfile.TemporaryDirectory())) / "__init__.py"
        with patch.object(turnlog, "_PRODUCT_INITIALIZER", initializer):
            self.assertEqual(turnlog.product_version(), "unknown")
            for body in (b"\xff", b"__version__ =", b"__version__ = 42", b"# __version__ = '9000.0.1'"):
                with self.subTest(body=body):
                    initializer.write_bytes(body)
                    self.assertEqual(turnlog.product_version(), "unknown")

    def test_eval_set_version_matches_its_owner(self) -> None:
        self.assertEqual(turnlog.EVAL_SET_VERSION, evalset.EVAL_SET_VERSION)


class Imports(unittest.TestCase):
    def test_module_imports_only_standard_library_guardrail_and_turn_vocabularies(self) -> None:
        path = ROOT / "gideon/turn/turnlog.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        type_imports = {
            node for statement in tree.body
            if isinstance(statement, ast.If) and isinstance(statement.test, ast.Name) and statement.test.id == "TYPE_CHECKING"
            for child in statement.body for node in ast.walk(child) if isinstance(node, ast.ImportFrom)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                assert node.module is not None
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                with self.subTest(name=name):
                    self.assertTrue(
                        name.split(".")[0] in sys.stdlib_module_names
                        or name == "gideon.guardrail" or name.startswith("gideon.guardrail.")
                        or (name == "gideon.turn.carry.Thread" and node in type_imports)
                        or name in {
                            "gideon.turn.citation.BADGE_KEYS", "gideon.turn.citation.SECTION_LABELS",
                            "gideon.turn.citation.UPLOAD_SECTION_TYPES",
                            "gideon.turn.citation.TAG_ENTRY_LIMIT", "gideon.turn.citation.TagFailureReason",
                            "gideon.turn.citation.GateReport", "gideon.turn.citation.RiskState",
                            "gideon.turn.citation.PinciteBasis", "gideon.turn.citation.PinciteCause",
                            "gideon.turn.citation.PinciteState",
                            "gideon.turn.citation.SeparatorRunCounts", "gideon.turn.citation.SeparatorRunKind",
                            "gideon.turn.finalset.SUPPORT_LEVELS", "gideon.turn.finalset.SupportLevel",
                            "gideon.turn.hold.CHECKS", "gideon.turn.hold.HOLD_ENTRY_LIMIT",
                            "gideon.turn.hold.CheckCounts", "gideon.turn.hold.HeadingCounts", "gideon.turn.hold.HeldEnd",
                            "gideon.turn.hold.HoldEntry", "gideon.turn.hold.HoldReport",
                            "gideon.turn.kinds.SentenceKind",
                            "gideon.turn.lean.LEAN_SHAPES",
                            "gideon.turn.pincite.PINCITE_RULE",
                            "gideon.turn.quotes.QUOTE_RULE",
                            "gideon.turn.repair.RepairOutcome", "gideon.turn.repair.RepairWord",
                            "gideon.turn.repair.RewriteTagCounts", "gideon.turn.research.valid_thinking_budget",
                            "gideon.turn.research.ANALYSIS_REPAIR_ARMS", "gideon.turn.research.PARAPHRASE_PINCITE_ARMS",
                            "gideon.turn.research.RELEASE_UNITS",
                            "gideon.turn.snapshot.SNAPSHOT_VERDICTS", "gideon.turn.tier.AUTHORITY_TIERS",
                        },
                    )
