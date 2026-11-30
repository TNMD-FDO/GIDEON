"""The retrieval reply and Legal prompt use the same out-of-corpus rule."""

import json
import unittest
from dataclasses import replace

from test_turn_legs import FIXTURES, turn_fixture

from gideon.extraction.contract import ExactObject, ObjectType
from gideon.host.index.serving import StoreNames
from gideon.turn.config import effective_config
from gideon.turn.finalset import FinalHit, FinalSet
from gideon.turn.fusion import FusionResult, LegHit
from gideon.turn.generation import PinnedGeneration
from gideon.turn.history import HistoryCounts
from gideon.turn.objectleg import ObjectLegResult, SearchResult
from gideon.turn.objects import ObjectSearch, TurnObject
from gideon.turn.plan import PlanFallback, QueryPlan
from gideon.turn.prompt import OutOfCorpusCourt, OutOfCorpusObject, PromptProvenance
from gideon.turn.provenance import (
    TurnTimings,
    prompt_provenance,
    reply_body,
    retrieval_provenance,
)
from gideon.turn.scope import read_court_file

_HELD = ObjectSearch("held", "caption", "phrase", ("Fictitious held cite",))
_CITING = ObjectSearch("citing", "cites", "term", ("Fictitious cited object",))
_MATCHED = ObjectSearch("matched", "text", "phrase", ("Fictitious bare section",))
_SELECTED = LegHit("fixture-evidence-chunk", 1, "fixture-opinion", False, "ca11", "published")
_CUT = LegHit("fixture-cut-chunk", 1, _SELECTED.dupe_cluster, False, _SELECTED.court, "published")


class TurnProvenance(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = turn_fixture("courts.json")
        self.court_file = read_court_file(FIXTURES / "courts.json")
        self.lockfiles = tuple(self.fixture["lockfiles"])
        self.final_set = FinalSet(
            (FinalHit(1, _SELECTED.chunk_id, 1, 1, None, "persuasive", "score", None, _SELECTED.dupe_cluster, 10),),
            {"floor": 0, "floor_dropped": 0, "best_under_floor": None}, "thin", (),
        )

    def test_out_of_corpus_membership_is_shared_and_only_final_citing_chunks_count_in_the_prompt(self) -> None:
        kinds: tuple[ObjectType, ...] = ("case_cite", "case_cite", "case_cite", "case_cite", "bare_section", "docket")
        objects = tuple(
            TurnObject(index, ExactObject(kind, 0, 1, "Fictitious object text"), None)
            for index, kind in enumerate(kinds, 1)
        )
        no_held = SearchResult(_HELD, ())
        citing_selected = SearchResult(_CITING, (_SELECTED,))
        by_object = {
            1: (SearchResult(_HELD, (_CUT,)), citing_selected),
            2: (no_held, citing_selected),
            3: (no_held, SearchResult(_CITING, (_CUT,))),
            4: (no_held, SearchResult(_CITING, ())),
            5: (SearchResult(_MATCHED, (_CUT,)),),
        }
        object_leg = ObjectLegResult(by_object, None, 3, 5, 9, {index: index for index in by_object})
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        outside, inside = "ca1", "ca11"
        courts = self.fixture["courts"]
        message = f"{courts[outside]['name']} or {courts[inside]['name']}?"
        named = self.court_file.match(message, ())
        stated_scope = self.court_file.resolve(named, self.lockfiles)
        assert stated_scope is not None

        for scope in (None, stated_scope):
            with self.subTest(scoped=scope is not None):
                reply = retrieval_provenance(
                    config=config, collection="fixture-caselaw", legs={}, fusion=FusionResult((), {}),
                    objects=objects, object_leg=object_leg, stated_scope=scope, final_set=self.final_set,
                    plan_outcome=None, route=None, sub_queries=(), exemption=None, history_counts=HistoryCounts(0, 0),
                )
                prompt = prompt_provenance(
                    lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
                    stated_scope=scope, final_set=self.final_set, court_file=self.court_file,
                )
                resolved = "unresolved" if scope is None else "unresolved_in_scope"
                entries = [
                    {"index": 2, "type": "case_cite", "resolved": resolved, "citing_hits": 1},
                    {"index": 3, "type": "case_cite", "resolved": resolved, "citing_hits": 1},
                    {"index": 4, "type": "case_cite", "resolved": resolved, "citing_hits": 0},
                    {"index": 6, "type": "docket", "resolved": resolved, "citing_hits": 0},
                ]
                expected_courts: tuple[OutOfCorpusCourt, ...] = ()
                if scope is not None:
                    entries.append({"type": "court", "resolved": outside})
                    expected_courts = (OutOfCorpusCourt(outside, courts[outside]["name"]),)
                self.assertEqual(json.dumps(reply["out_of_corpus_objects"]), json.dumps(entries))
                reply_objects = reply["objects"]
                assert isinstance(reply_objects, list)
                self.assertEqual(
                    [entry["out_of_corpus"] for entry in reply_objects],
                    [False, True, True, True, False, True],
                )
                self.assertEqual(prompt, PromptProvenance(
                    self.lockfiles, "off", out_of_corpus_objects=(
                        OutOfCorpusObject(2, "case_cite", resolved, True),
                        OutOfCorpusObject(3, "case_cite", resolved, False),
                        OutOfCorpusObject(4, "case_cite", resolved, False),
                        OutOfCorpusObject(6, "docket", resolved, False),
                    ), out_of_corpus_courts=expected_courts,
                ))

    def test_reply_serializes_history_counts_and_elapsed_milliseconds(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        generation = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", self.lockfiles,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        timings = TurnTimings(
            record=0, extraction=0, plan=0, embedding=0, dense=(), controlling=None, lexical=(), objects=None,
            fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0, total=1,
        )
        for counts, stages, removed, milliseconds in (
            (HistoryCounts(2, 1), timings, None, 0.0),
            (HistoryCounts(2, 1, 3), replace(timings, history=0.25), 3, 250.0),
        ):
            with self.subTest(removed=removed):
                reply = reply_body(
                    generation, FusionResult((), {}), self.final_set, config=config,
                    legs={}, objects=(), object_leg=ObjectLegResult({}, None, 3, 0, 0, {}), stated_scope=None,
                    retrieval_config_hash="fixture-config-hash", timings=stages, plan_outcome=None, route=None,
                    sub_queries=(), exemption=None, history_counts=counts,
                )
                provenance, timing_ms = reply["provenance"], reply["timings_ms"]
                assert isinstance(provenance, dict) and isinstance(timing_ms, dict)
                self.assertEqual(provenance["history"], {"entries": 2, "assistant_entries": 1, "citations_removed": removed})
                self.assertEqual(timing_ms["history"], milliseconds)

    def test_prompt_uses_the_plan_outcomes_mode(self) -> None:
        plan = QueryPlan("lookup", ("Fictitious moonbell question",), (), 0, 0, None)
        for outcome, mode in ((None, "off"), (plan, "on"), (PlanFallback("timeout", 0), "fallback")):
            with self.subTest(mode=mode):
                self.assertEqual(prompt_provenance(
                    lockfiles=self.lockfiles, plan_outcome=outcome, objects=(),
                    object_leg=ObjectLegResult({}, None, 3, 0, 0, {}),
                    stated_scope=None, final_set=self.final_set, court_file=self.court_file,
                ), PromptProvenance(self.lockfiles, mode))
