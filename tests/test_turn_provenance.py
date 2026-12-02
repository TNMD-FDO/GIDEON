"""The retrieval reply, Legal prompt, and status line share out-of-corpus facts."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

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
    RequestSpan,
    StatusLineFacts,
    TurnTimings,
    prompt_provenance,
    reply_body,
    retrieval_provenance,
    status_line_facts,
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
                    every_instance=False,
                )
                searched = self.court_file.searched_corpus(self.lockfiles, scope)
                prompt = prompt_provenance(
                    lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
                    stated_scope=scope, final_set=self.final_set, court_file=self.court_file, searched_corpus=searched,
                )
                resolved = "unresolved" if scope is None else "unresolved_in_scope"
                entries = [
                    {"index": 2, "type": "case_cite", "resolved": resolved, "citing_hits": 1},
                    {"index": 3, "type": "case_cite", "resolved": resolved, "citing_hits": 1},
                    {"index": 4, "type": "case_cite", "resolved": resolved, "citing_hits": 0},
                    {"index": 6, "type": "docket", "resolved": resolved, "citing_hits": 0},
                ]
                expected_courts: tuple[OutOfCorpusCourt, ...] = ()
                filter_lines: tuple[str, ...] = ()
                if scope is not None:
                    entries.append({"type": "court", "resolved": outside})
                    expected_courts = (OutOfCorpusCourt(outside, courts[outside]["name"]),)
                    named_names = ", ".join(courts[court]["name"] for court in (outside, inside))
                    searched_names = ", ".join(courts[court]["name"] for court in ("scotus", inside, "alnd"))
                    filter_lines = (
                        f"The courts named in the question were {named_names}. "
                        f"The courts searched within that scope were {searched_names}.",
                    )
                self.assertEqual(json.dumps(reply["out_of_corpus_objects"]), json.dumps(entries))
                reply_objects = reply["objects"]
                assert isinstance(reply_objects, list)
                self.assertEqual(
                    [entry["out_of_corpus"] for entry in reply_objects],
                    [False, True, True, True, False, True],
                )
                self.assertEqual(prompt, PromptProvenance(
                    self.lockfiles, "off", filter_lines=filter_lines, out_of_corpus_objects=(
                        OutOfCorpusObject(2, "case_cite", resolved, True),
                        OutOfCorpusObject(3, "case_cite", resolved, False),
                        OutOfCorpusObject(4, "case_cite", resolved, False),
                        OutOfCorpusObject(6, "docket", resolved, False),
                    ), out_of_corpus_courts=expected_courts,
                ))

    def test_status_line_facts_agree_with_the_recorded_turns_prompt_provenance(self) -> None:
        fixture = turn_fixture("legal-prompt.json")
        recorded = fixture["provenance"]
        lockfiles = tuple(recorded["lockfiles"])
        outside, = recorded["out_of_corpus_courts"]
        inside_name = fixture["hits"][-1]["court"]
        inside_id = "fixture-circuit"
        named_courts = (outside["name"], inside_name)
        court_document = {
            "format": self.fixture["format"],
            "courts": {
                **self.fixture["courts"],
                inside_id: {"level": "circuit", "circuit": inside_id, "state": None, "name": inside_name},
            },
            "lockfiles": {
                label: {**self.fixture["lockfiles"][label], "courts": [inside_id, "scotus"]} for label in lockfiles
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "courts.json"
            path.write_text(json.dumps(court_document), encoding="utf-8")
            court_file = read_court_file(path)
        scope = court_file.resolve(court_file.match(" or ".join(named_courts), ()), lockfiles)
        assert scope is not None

        misses = recorded["out_of_corpus_objects"]
        spelling = "Fictitious object text"
        matched_spelling, = _MATCHED.values
        matched_index = max(entry["index"] for entry in misses) + 1
        objects = (
            *(TurnObject(entry["index"], ExactObject(entry["object_type"], 0, len(spelling), spelling), None)
              for entry in misses),
            TurnObject(matched_index, ExactObject("bare_section", 0, len(matched_spelling), matched_spelling), None),
        )
        matched = SearchResult(_MATCHED, (replace(_SELECTED, court=inside_id),))
        object_leg = ObjectLegResult(
            {matched_index: (matched,)}, None, 1, 1, 1, {matched_index: matched_index},
        )
        hits = tuple(
            replace(
                self.final_set.hits[0], number=hit["number"], chunk_id=f"fixture-prompt-chunk-{hit['number']}",
                pool_rank=hit["number"], rank=hit["number"], authority_tier=hit["authority_tier"],
            )
            for hit in fixture["hits"]
        )
        final_set = FinalSet(hits, {"budget_dropped": 0}, "ok", ())
        prompt = prompt_provenance(
            lockfiles=lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=scope, final_set=final_set, court_file=court_file,
            searched_corpus=court_file.searched_corpus(lockfiles, scope),
        )
        self.assertEqual(prompt.lockfiles, lockfiles)
        self.assertEqual(prompt.plan_mode, recorded["plan_mode"])
        _, provenance_block, _ = fixture["stated_scope"]["last_message"]["content"].rsplit("\n\n", 2)
        self.assertEqual(prompt.filter_lines, (provenance_block.splitlines()[3],))
        self.assertEqual(prompt.out_of_corpus_courts, (OutOfCorpusCourt(**outside),))
        self.assertEqual(
            [(obj.index, obj.object_type, obj.resolved) for obj in prompt.out_of_corpus_objects],
            [(entry["index"], entry["object_type"], entry["resolved"]) for entry in misses],
        )

        facts = status_line_facts(
            lockfiles=lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=scope, final_set=final_set, court_file=court_file,
        )
        self.assertEqual(facts, StatusLineFacts(
            lockfiles=tuple(prompt.lockfiles),
            named_courts=named_courts,
            out_of_corpus_courts=tuple(court.name for court in prompt.out_of_corpus_courts),
            out_of_corpus_object_count=len(prompt.out_of_corpus_objects),
            fallback=prompt.plan_mode == "fallback",
            passage_count=len(fixture["hits"]),
            budget_emptied=False,
        ))
        for value in (*named_courts, *lockfiles):
            self.assertNotIn(value, repr(facts))

    def test_reply_serializes_history_counts_timing_and_every_instance(self) -> None:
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
        for counts, stages, removed, milliseconds, every_instance in (
            (HistoryCounts(2, 1), timings, None, 0.0, False),
            (HistoryCounts(2, 1, 3), replace(timings, history=0.25), 3, 250.0, True),
        ):
            with self.subTest(removed=removed):
                reply = reply_body(
                    generation, FusionResult((), {}), self.final_set, config=config,
                    legs={}, objects=(), object_leg=ObjectLegResult({}, None, 3, 0, 0, {}), stated_scope=None,
                    retrieval_config_hash="fixture-config-hash", timings=stages, plan_outcome=None, route=None,
                    sub_queries=(), exemption=None, history_counts=counts,
                    every_instance=every_instance,
                )
                provenance, timing_ms = reply["provenance"], reply["timings_ms"]
                assert isinstance(provenance, dict) and isinstance(timing_ms, dict)
                self.assertEqual(provenance["history"], {"entries": 2, "assistant_entries": 1, "citations_removed": removed})
                self.assertEqual(timing_ms["history"], milliseconds)
                self.assertEqual(provenance["support"]["question"], {
                    "kind": "law", "decided_by": "default", "every_instance": every_instance,
                })

    def test_servable_spans_change_only_retrieval_and_count_overlap_once(self) -> None:
        stages = TurnTimings(
            record=0.5, extraction=0.25, history=0.125, plan=1, embedding=1.5,
            dense=(RequestSpan(1, 3),), controlling=RequestSpan(0, 1), lexical=(RequestSpan(2, 4),),
            objects=RequestSpan(5, 6), fusion=0.25, rerank_passages=0.5, rerank_queue=0.125,
            rerank=0.75, passages=0.25, total=12,
        )
        expected = {
            "record": 500, "extraction": 250, "history": 125, "plan": 1000, "embedding": 1500,
            "dense": 2000, "controlling": 1000, "lexical": 2000, "objects": 1000, "fusion": 250,
            "rerank_passages": 500, "rerank_queue": 125, "rerank": 750, "passages": 250, "total": 12000,
            "retrieval": 5250,  # [0, 4] and [5, 6] plus fusion
        }
        self.assertEqual(stages.to_milliseconds(), expected)
        guarded = replace(stages, servable=(RequestSpan(3, 7), RequestSpan(6, 8)))
        self.assertEqual(guarded.to_milliseconds(), {**expected, "retrieval": 8250})  # [0, 8] plus fusion

    def test_prompt_uses_the_plan_outcomes_mode(self) -> None:
        plan = QueryPlan("lookup", ("Fictitious moonbell question",), (), 0, 0, None)
        for outcome, mode in ((None, "off"), (plan, "on"), (PlanFallback("timeout", 0), "fallback")):
            with self.subTest(mode=mode):
                self.assertEqual(prompt_provenance(
                    lockfiles=self.lockfiles, plan_outcome=outcome, objects=(),
                    object_leg=ObjectLegResult({}, None, 3, 0, 0, {}),
                    stated_scope=None, final_set=self.final_set, court_file=self.court_file,
                    searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
                ), PromptProvenance(self.lockfiles, mode))
