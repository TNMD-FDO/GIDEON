"""Research audit rows from the turn's kept values and the admitted caller's identifiers."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch
from uuid import UUID

from test_api_completions import FixtureStream
from test_turn_endpoint import (
    FULL_TURN,
    TurnEndpointFixture,
    completion,
    dropped_repair,
    expected_hold_checks,
    with_finishing_delta,
)
from test_turn_hold import PARAGRAPH_CONFIG, citation_inputs
from test_turn_legs import FIXTURES

from gideon.turn import hold, notice, objects, turnaudit, turnlog
from gideon.turn.answer import LEGAL_BRANCH
from gideon.turn.citation import CITATION_FORMAT, TagReader
from gideon.turn.config import RETRIEVAL_CONFIG
from gideon.turn.finalset import FinalHit
from gideon.turn.pincite import PINCITE_RULE
from gideon.turn.research import PARAPHRASE_PINCITE
from gideon.turn.scope import read_court_file
from gideon.turn.states import State


class TurnAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.turn = turnlog.TurnLog(
            source="user", chat_id="fixture-chat", message_id="fixture-message",
            stop_after=None, retrieval_config_hash="fixture-config-hash", overrides=None,
            plan_mode="off", corpus_lockfiles=("fixture-corpus",),
            outcome="complete", timings_ms={"total": 12.5},
        )

    def test_detail_contains_the_kept_values_and_sorted_grants(self) -> None:
        paragraph_hold = hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs())
        paragraph_hold.feed(TagReader(()).feed("Fictitious answer. [SRC:7] [SRC:?]"))
        paragraph_hold.finish()
        result = paragraph_hold.resolve()
        assert result is not None
        self.turn.gate_report = result.report
        values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        values["support_level"] = "thin"
        row = turnaudit.build_row(
            values, sent_count=0, claim="user", branch=LEGAL_BRANCH,
            user_id="fixture-user", kb_ids={"fixture-z", "fixture-a"},
        )
        self.assertEqual(row.run_id.version, 4)
        self.assertEqual(row.kind, turnaudit.TURN_KIND)
        self.assertEqual(row.release, turnlog.product_version())
        self.assertEqual((row.user_id, row.chat_id, row.kb_ids), ("fixture-user", self.turn.chat_id, ("fixture-a", "fixture-z")))
        self.assertEqual(row.detail, {
            "result": "allowed",
            "claim": "user",
            "branch": LEGAL_BRANCH,
            "route": "answer",
            "outcome": self.turn.outcome,
            "failure_state": None,
            "message_id": self.turn.message_id,
            "plan_mode": self.turn.plan_mode,
            "corpus_lockfiles": list(self.turn.corpus_lockfiles or ()),
            "returned": [],
            "support_level": values["support_level"],
            "gate_counts": {
                "citation_format": CITATION_FORMAT, "tags": 2, "resolved": 0, "unresolved": 1, "malformed": 1,
                "held": 1, "repaired": 0, "removed": 1,
            },
            "latency_ms": self.turn.timings_ms["total"],
        })

    def test_each_outcome_keeps_one_row_for_the_eval_claim(self) -> None:
        self.turn.source = "eval"
        self.turn.failure_state = State.STORE_UNAVAILABLE
        run_ids: set[UUID] = set()
        for outcome in (*get_args(turnlog.Outcome), None):
            with self.subTest(outcome=outcome):
                self.turn.outcome = outcome
                self.turn.stop_after = "retrieve" if outcome == "reply" else None
                values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
                row = turnaudit.build_row(
                    values, sent_count=0, claim="eval", branch=LEGAL_BRANCH,
                    user_id=None, kb_ids=(),
                )
                expected = outcome or "disconnected"
                self.assertEqual(row.detail["outcome"], expected)
                self.assertEqual(row.log_reason, expected)
                self.assertEqual(row.detail["route"], "retrieve" if outcome == "reply" else "answer")
                self.assertEqual(row.detail["failure_state"], State.STORE_UNAVAILABLE.value if outcome == "failed" else None)
                self.assertEqual(row.detail["claim"], self.turn.source)
                self.assertIsNone(row.detail["gate_counts"])
                self.assertIsNone(row.user_id)
                self.assertNotIn(row.run_id, run_ids)
                run_ids.add(row.run_id)

    def test_gate_counts_use_distinct_sentence_totals_with_the_same_keys(self) -> None:
        # Each check held the same sentences.
        totals = hold.CheckCounts(2, 1, 1)
        self.turn.gate_report = replace(
            hold.ParagraphHold[object]((), PARAGRAPH_CONFIG, **citation_inputs()).report,
            checks={check.id: totals for check in hold.CHECKS},
            sentences=totals,
        )
        values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        row = turnaudit.build_row(
            values, sent_count=0, claim="user", branch=LEGAL_BRANCH, user_id=None, kb_ids=(),
        )
        self.assertEqual(row.detail["gate_counts"], {
            "citation_format": CITATION_FORMAT, "tags": 0, "resolved": 0, "unresolved": 0, "malformed": 0,
            "held": totals.held, "repaired": totals.repaired, "removed": totals.removed,
        })

    def test_only_the_sent_prefix_of_evidence_is_returned(self) -> None:
        hits = [
            FinalHit(number, f"fixture-chunk-{number}", number, number, None, "state_home",
                     "score", None, f"fixture-doc-{number % 2}", 3)
            for number in range(1, 4)
        ]
        for evidence in (hits, [hits[0], *(replace(hit, seat="carried") for hit in hits[1:])]):
            self.turn.evidence = evidence
            values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
            expected = [{"chunk_id": hit.chunk_id, "doc_id": hit.doc_id} for hit in evidence]
            for sent_count in (0, 1, 2, len(expected)):
                with self.subTest(sent_count=sent_count):
                    row = turnaudit.build_row(
                        values, sent_count=sent_count, claim="user", branch=LEGAL_BRANCH,
                        user_id="fixture-user", kb_ids=(),
                    )
                    self.assertEqual(row.detail["returned"], expected[:sent_count])

    def test_audit_row_has_no_message_passage_or_token_text(self) -> None:
        message = "Fictitious question about a violet harbor"
        passage = "Fictitious passage about a yellow ship"
        token = "Fictitious session token"
        self.turn.message_id = message
        hit = FinalHit(1, "fixture-chunk", 1, 1, None, "state_home", "score", None, "fixture-doc", 3)
        self.turn.evidence = [SimpleNamespace(**hit.to_wire(), text=passage)]
        self.turn.engine_counters = [turnlog.AttemptCounters(True, finish_reason=token)]
        values = turnlog.kept_values(self.turn, elapsed_ms=lambda: 17.0)
        row = turnaudit.build_row(
            values, sent_count=1, claim="user", branch=LEGAL_BRANCH,
            user_id="fixture-user", kb_ids=(),
        )
        for private in (message, passage, token):
            with self.subTest(private=private):
                self.assertNotIn(private, repr(row))
        self.assertEqual(row.detail["returned"], [{"chunk_id": hit.chunk_id, "doc_id": hit.doc_id}])


class GateCounts(TurnEndpointFixture):
    def test_a_full_turn_audits_only_the_kept_gate_counts_and_format(self) -> None:
        with patch.object(objects, "extract_objects", return_value=objects.TurnExtraction((), ())):
            response = self.request(payload=FULL_TURN)
        self.assertEqual(response.status_code, 200, response.text)
        row = self.turn_row()
        self.assertEqual(row["outcome"], "complete")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["citation_format"], CITATION_FORMAT)
        self.assertEqual(report["pincite_rule"], PINCITE_RULE)
        self.assertEqual(report["hold"][PARAPHRASE_PINCITE], "off")
        self.assertEqual(report["tag_resolution"], {"tags": 0, "resolved": 0, "unresolved": 0, "malformed": 0})
        self.assertEqual(self.audit_row()["detail"]["gate_counts"], {
            "citation_format": report["citation_format"], **report["tag_resolution"],
            **report["hold"]["sentences"],
        })

    def test_tag_outside_the_final_set_is_withheld_and_counted_in_both_rows(self) -> None:
        limit = RETRIEVAL_CONFIG["final_k"]
        assert isinstance(limit, int)
        number = limit + 1
        tag = f"[SRC:{number}]"
        self.completions = [completion(FixtureStream(with_finishing_delta(self.capture, suffix=f" {tag}"))), dropped_repair(1)]
        with patch.object(objects, "extract_objects", return_value=objects.TurnExtraction((), ())):
            emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assertNotIn(number, [body["number"] for kind, body in emitted if kind == "passage"])
        self.assertNotIn("text", [kind for kind, _ in emitted])
        kind, answer = emitted[-1]
        corpus = read_court_file(FIXTURES / "courts.json").searched_corpus((self.lockfile,), None)
        searched = notice.searched_sentence(corpus.court_names, corpus.case_law_date)
        self.assertEqual(
            (kind, answer["text"], answer["end"], answer["parts"]),
            ("answer", notice.NOTHING_SURVIVES_NOTICE, "unverified", [{"kind": "reach", "text": searched}]),
        )
        self.assertIsNone(answer["timings_ms"]["first_text"])
        row = self.turn_row()
        self.assertEqual(row["outcome"], "unverified")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["citation_format"], CITATION_FORMAT)
        self.assertEqual(report["tag_resolution"], {"tags": 1, "resolved": 0, "unresolved": 1, "malformed": 0})
        self.assertEqual(report["entries"], [{
            "ordinal": 1, "number": number, "chunk_id": None, "reason": "outside_final_set", "risk": None,
        }])
        self.assertEqual((report["citations"]["full"], report["citations"]["short"]), (0, 0))
        self.assertEqual(report["citations"]["pincite_hits"], [])
        self.assertEqual(report["hold"]["paragraphs_released"], 0)
        self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1, removed=1))
        self.assertEqual(self.audit_row()["detail"]["gate_counts"], {
            "citation_format": report["citation_format"], **report["tag_resolution"],
            "held": 1, "repaired": 0, "removed": 1,
        })
