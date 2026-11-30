"""The turn row's projections hold ids, words, and numbers alone, and its writer stays silent."""

import ast
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast, get_args
from unittest.mock import Mock, patch

from gideon import __version__, guardrail
from gideon.evaluation import evalset
from gideon.turn import citation, plan, turnlog
from gideon.turn.finalset import SUPPORT_LEVELS, FinalHit, SupportLevel
from gideon.turn.provenance import plan_provenance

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

    def test_dispatched_columns_follow_the_migration_in_order(self) -> None:
        sql = MIGRATION.read_text(encoding="utf-8")
        ddl = re.search(r"CREATE TABLE IF NOT EXISTS (\w+) \(\n(.*?)\n\) PARTITION", sql, re.DOTALL)
        partition = re.search(r"CREATE OR REPLACE FUNCTION (\w+)\(", sql)
        assert ddl is not None and partition is not None
        id_column, at_column, *columns = re.findall(r"^    ([a-z_]+) [a-z]+", ddl[2], re.MULTILINE)
        self.assertEqual((id_column, at_column), ("id", "at"))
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
            "reserved": "controlling", "controlling_rank": 2,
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
            turnlog.AttemptCounters(True, "length", 12, 7, 3, thinking_budget=budget),
            turnlog.AttemptCounters(False, SENTINEL, -1, 4),
        ]
        self.turn.gate_report = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=True, resolved=-1, outside_final_set=2, malformed=1,
            full=1, short=0, sections={"majority": 1, "dissent": -1, SENTINEL: 1},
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
            {"thinking": True, "thinking_budget": budget, "finish_reason": "length",
             "prompt_tokens": 12, "completion_tokens": 7, "reasoning_tokens": 3},
            {"thinking": False, "thinking_budget": None, "finish_reason": None,
             "prompt_tokens": None, "completion_tokens": 4, "reasoning_tokens": None},
        ])
        self.assertEqual(json.loads(row["gate_report"]), {
            "citation_format": citation.CITATION_FORMAT,
            "tag_resolution": {"tags": None, "resolved": None, "unresolved": 2, "malformed": 1},
            "citations": {
                "full": 1, "short": 0, "sections": {"majority": 1}, "badges": {"persuasive": 1},
                "risk": {"negative": 1, "caution": 2},
                "footnotes_unnumbered": 0, "docket_form": 0,
            },
            "entries": [
                {"ordinal": 1, "number": 7, "chunk_id": "fixture-chunk", "reason": None, "risk": "negative"},
                {"ordinal": 2, "number": 8, "chunk_id": None, "reason": "outside_final_set", "risk": None},
                {"ordinal": 3, "number": None, "chunk_id": None, "reason": "malformed", "risk": None},
                {"ordinal": 4, "number": None, "chunk_id": None, "reason": None, "risk": None},
            ],
            "entries_truncated": False,
        })
        self.assertEqual((row["support_level"], row["misses"]), (None, None))

    def test_gate_report_is_kept_only_for_turns_that_can_send_generator_text(self) -> None:
        stream = citation.CitationStream(())
        stream.feed("A fictitious passage. [SRC:1]")
        self.turn.gate_report = stream.report
        cases: tuple[tuple[turnlog.Outcome, SupportLevel, bool], ...] = (
            ("complete", "ok", True), ("truncated", "thin", True), ("tripped", "ok", True),
            ("failed", "ok", True), ("disconnected", "ok", True),
            ("reply", "ok", False), ("abstained", "none", False), ("complete", "none", False),
        )
        for outcome, level, kept in cases:
            with self.subTest(outcome=outcome, level=level):
                self.turn.outcome = outcome
                self.turn.support_level = level
                report = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)["gate_report"]
                self.assertEqual(report is not None, kept)

    def test_evidence_validates_seat_score_and_token_count(self) -> None:
        hit = FinalHit(1, "fixture-chunk", 2, 1, 1.0, "state_home", "controlling", None, "fixture-opinion", 3)
        cases = (
            ("controlling", 1, 3, "controlling", 1, 3),
            ("score", None, 1, "score", None, 1),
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

    def test_controlling_rank_requires_a_positive_integer(self) -> None:
        values = (None, 0, -1, True, 2.0, "2", 2)
        self.turn.pool = [{"controlling_rank": value} for value in values]
        turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
        self.dispatch.assert_called_once()
        _, _, columns, values_written = self.dispatch.call_args.args
        row = dict(zip(columns, values_written, strict=True))
        self.assertEqual([entry["controlling_rank"] for entry in json.loads(row["pool"])], [None] * (len(values) - 1) + [2])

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
        ids = ("fixture-chunk-z", "fixture-chunk-a")
        cases = (
            (turnlog.AbstentionMiss(0.75, 0.25, ids), 0.75, 0.25, ids),
            (turnlog.AbstentionMiss(1.1, -0.1, (ids[0], SENTINEL, ids[1])), None, None, ids),
            (turnlog.AbstentionMiss(0.0, None, ()), 0.0, None, ()),
        )
        for miss, floor, best_score, chunk_ids in cases:
            with self.subTest(miss=miss):
                self.dispatch.reset_mock()
                self.turn.miss = miss
                turnlog.record_turn(self.turn, elapsed_ms=lambda: 17.0)
                self.dispatch.assert_called_once()
                _, _, columns, values = self.dispatch.call_args.args
                row = dict(zip(columns, values, strict=True))
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "abstention", "floor": floor, "best_score": best_score, "chunk_ids": list(chunk_ids),
                }])
                self.assertNotIn(SENTINEL, repr(self.dispatch.call_args.args))

    def test_outcome_vocabulary_and_unset_outcome(self) -> None:
        self.assertEqual(set(get_args(turnlog.Outcome)), {
            "reply", "complete", "truncated", "tripped", "abstained", "failed", "disconnected",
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
                        or name in {
                            "gideon.turn.citation.BADGE_KEYS", "gideon.turn.citation.SECTION_LABELS",
                            "gideon.turn.citation.GateReport", "gideon.turn.citation.RiskState",
                            "gideon.turn.citation.TagFailureReason",
                            "gideon.turn.finalset.SUPPORT_LEVELS", "gideon.turn.finalset.SupportLevel",
                            "gideon.turn.tier.AUTHORITY_TIERS",
                        },
                    )
