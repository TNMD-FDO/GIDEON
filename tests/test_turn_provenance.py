"""The retrieval reply, Legal prompt, and status line share out-of-corpus facts."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import httpx
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_legs import FIXTURES, turn_fixture
from test_turn_prompt import fictitious_instruction

from gideon.extraction.contract import ExactObject, ObjectType
from gideon.host.index.serving import StoreNames
from gideon.turn import attachments, citedcases, notice, objectleg
from gideon.turn.carry import Thread, provenance_entry
from gideon.turn.casenames import CASE_NAME_MAX_CASES, CASE_NAME_PATTERN_ID
from gideon.turn.config import effective_config
from gideon.turn.finalset import FinalHit, FinalSet, emptied_by_scope
from gideon.turn.fusion import FusionResult, LegHit, PoolEntry
from gideon.turn.generation import MATTERS_COLLECTION, TURN_COLLECTION, PinnedGeneration
from gideon.turn.history import HistoryCounts
from gideon.turn.notice import OverflowCounts
from gideon.turn.objectleg import (
    CASE_NAME_MAX_CANDIDATES,
    ObjectLegResult,
    SearchResult,
)
from gideon.turn.objects import CAPTION_PATTERN_ID, ObjectSearch, TurnObject
from gideon.turn.plan import PlanFallback, QueryPlan
from gideon.turn.prompt import (
    LEGAL_INSTRUCTION_3,
    ObjectReference,
    OutOfCorpusCourt,
    OutOfCorpusObject,
    PromptProvenance,
)
from gideon.turn.provenance import (
    AmendmentRun,
    CaseCiteOutcome,
    CaseNameOccurrenceRecord,
    CaseNameRow,
    CaseNameRun,
    LegRun,
    MatterCopies,
    MatterRun,
    RequestSpan,
    StatusLineFacts,
    TurnTimings,
    frozen_reply_body,
    looked_for_facts,
    out_of_corpus_case_cites,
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
        self.carry = provenance_entry(Thread("no_parent"), seated=0)
        self.attachments = attachments.provenance_entry(attachments.Counts())
        self.cited_cases = citedcases.provenance_entry("off")

    def test_cited_case_entry_timing_support_and_status_counts(self) -> None:
        own = self.final_set.hits[0]
        own_hits = (own, replace(own, number=2, chunk_id="fixture-second", pool_rank=2, rank=2))
        new_hits = tuple(replace(
            own, number=i, chunk_id=f"fixture-case-{i}", pool_rank=i, rank=i, seat="cited_case",
        ) for i in range(3, 3 + citedcases.CITED_CASE_SEATS))
        carried = replace(own, number=len(own_hits) + len(new_hits) + 1, chunk_id="fixture-carried", seat="carried")
        final_set = replace(self.final_set, hits=(*own_hits, *new_hits, carried), carried_count=1,
                            cited_case_count=len(new_hits), counts={**self.final_set.counts, "budget_dropped": 0})
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        generation = PinnedGeneration("fixture-gen", "fixture-caselaw", "fixture-space", self.lockfiles,
                                      FICTITIOUS_PIPELINE, StoreNames("fixture-lexical", "fixture-dense"))
        object_leg = ObjectLegResult({}, None, 0, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0)
        timings = TurnTimings(record=0, extraction=0, plan=0, embedding=0, dense=(RequestSpan(0, 1),), controlling=None,
                              lexical=(), objects=None, fusion=0, rerank_passages=0, rerank_queue=0, rerank=0,
                              passages=0, total=2, cited_cases=0.25)
        search = citedcases.provenance_entry("searched", seated=len(new_hits))
        reply = reply_body(
            generation, FusionResult((), {}), final_set, config=config, legs={}, objects=(), object_leg=object_leg,
            stated_scope=None, retrieval_config_hash="fixture-hash", timings=timings, plan_outcome=None, route=None,
            sub_queries=(), exemption=None, out_of_corpus_scope=False, history_counts=HistoryCounts(0, 0),
            every_instance=False, carry=self.carry, attachments=self.attachments, cited_cases=search,
        )
        provenance, timing = reply["provenance"], reply["timings_ms"]
        assert isinstance(provenance, dict) and isinstance(timing, dict)
        self.assertEqual(provenance["cited_cases"], search)
        self.assertEqual((provenance["support"]["count"], provenance["support"]["level"]), (2, "thin"))
        self.assertEqual(timing, replace(timings, cited_cases=0).to_milliseconds() | {"cited_cases": 250.0})
        facts = status_line_facts(
            lockfiles=self.lockfiles, plan_outcome=None, objects=(), object_leg=object_leg, stated_scope=None,
            final_set=final_set, court_file=self.court_file, out_of_corpus_scope=False,
        )
        self.assertEqual((facts.passage_count, facts.cited_case_count, facts.carried_count), (2, len(new_hits), 1))
        prompt = prompt_provenance(
            version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=None, objects=(), object_leg=object_leg,
            stated_scope=None, final_set=final_set, court_file=self.court_file,
            searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
        )
        self.assertEqual(prompt.cited_case_numbers, tuple(hit.number for hit in new_hits))

    def _case_name_reply(
        self, run: CaseNameRun, objects: tuple[TurnObject, ...], object_leg: ObjectLegResult,
    ) -> dict[str, object]:
        config = effective_config({"case_name_search": "on" if run.state != "off" else "off"}, reranker=False)
        assert isinstance(config, dict)
        generation = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", self.lockfiles, FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        timings = TurnTimings(
            record=0, extraction=0, plan=0, embedding=0, dense=(), controlling=None, lexical=(), objects=None,
            fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0, total=1,
        )
        reply = reply_body(
            generation, FusionResult((), {}), self.final_set, config=config, legs={}, objects=objects,
            object_leg=object_leg, stated_scope=None, retrieval_config_hash="fixture-config-hash", timings=timings,
            plan_outcome=None, route=None, sub_queries=(), exemption=None, out_of_corpus_scope=False,
            history_counts=HistoryCounts(0, 0), every_instance=False, carry=self.carry, attachments=self.attachments,
            case_name_run=run, cited_cases=self.cited_cases,
        )
        provenance = reply["provenance"]
        assert isinstance(provenance, dict)
        return provenance

    def test_name_rows_for_too_many_and_no_case_hold_their_own_offsets_and_counts(self) -> None:
        too_many, no_case = "Velquill v. Dusklark", "Fernquartz v. Frostplume"
        message = f"review {too_many} and {no_case}"
        excess = CASE_NAME_MAX_CASES + 1
        first = CaseNameOccurrenceRecord(message.index(too_many), message.index(too_many) + len(too_many))
        second = CaseNameOccurrenceRecord(message.index(no_case), message.index(no_case) + len(no_case))
        run = CaseNameRun(
            state="ran", names_read=2, forms_sent=2, candidates_read=excess + 2, no_case=1, too_many=1,
            candidates_span=RequestSpan(0, 0.25), record_span=RequestSpan(0.25, 0.5),
            rows=(CaseNameRow((first,), "too_many", excess, excess), CaseNameRow((second,), "no_case", 2, 0)),
        )
        leg = ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0)

        reply = self._case_name_reply(run, (), leg)

        self.assertEqual(reply["case_names"], {
            "state": "ran", "names_read": 2, "forms_sent": 2, "candidates_read": excess + 2, "names_searched": 0,
            "no_case": 1, "too_many": 1, "past_bound": 0, "scope_moved": False,
            "rows": [
                {"occurrences": [{"start": message.index(too_many), "end": message.index(too_many) + len(too_many),
                                  "object_index": None}], "outcome": "too_many", "candidates": excess,
                 "matched": excess, "form": None, "case_ids": []},
                {"occurrences": [{"start": message.index(no_case), "end": message.index(no_case) + len(no_case),
                                  "object_index": None}], "outcome": "no_case", "candidates": 2,
                 "matched": 0, "form": None, "case_ids": []},
            ],
        })
        self.assertEqual(reply["objects"], [])
        self.assertEqual(reply["out_of_corpus_objects"], [])
        for text in (too_many, no_case, message, *too_many.split(" v. "), *no_case.split(" v. ")):
            self.assertNotIn(text, json.dumps(reply["case_names"]))
            self.assertNotIn(text, repr(run))

    def test_name_rows_retain_each_occurrence_and_sum_the_matched_searches(self) -> None:
        name = "Velquill v. Dusklark"
        case_ids = (101001, 101002)
        for repetitions in (1, 2):
            sentence = f"In {name} held."
            message = " ".join([sentence] * repetitions)
            starts = tuple(index * (len(sentence) + 1) + sentence.index(name) for index in range(repetitions))
            occurrences = tuple(CaseNameOccurrenceRecord(start, start + len(name), index) for index, start in enumerate(starts))
            objects = tuple(
                TurnObject(index, ExactObject(
                    "caption", start, start + len(name), message[start:start + len(name)], pattern_id=CASE_NAME_PATTERN_ID,
                ), None, case_ids=case_ids)
                for index, start in enumerate(starts)
            )
            run = CaseNameRun(
                state="ran", names_read=1, forms_sent=2, candidates_read=len(case_ids), names_searched=1,
                rows=(CaseNameRow(occurrences, "searched", len(case_ids), len(case_ids), "shorter", case_ids),),
            )
            for hits in ((_SELECTED, replace(_CUT, rank=2)), ()):
                with self.subTest(repetitions=repetitions, hits=len(hits)):
                    results = tuple(
                        SearchResult(ObjectSearch("matched", "cluster_id", "term", (str(case_id),)), found)
                        for case_id, found in zip(case_ids, (hits, ()), strict=True)
                    )
                    owners = dict.fromkeys(range(repetitions), 0)
                    leg = ObjectLegResult(
                        dict.fromkeys(owners, results), None, 3, len(hits), len(results), owners,
                        cap=1, past_cap=(), past_cap_legs=0,
                    )
                    reply = self._case_name_reply(run, objects, leg)
                    detail = reply["case_names"]
                    assert isinstance(detail, dict)
                    self.assertEqual(detail["names_searched"], 1)
                    self.assertEqual(detail["rows"], [{
                        "occurrences": [
                            {"start": start, "end": start + len(name), "object_index": index}
                            for index, start in enumerate(starts)
                        ],
                        "outcome": "searched", "candidates": len(case_ids), "matched": len(case_ids),
                        "form": "shorter", "case_ids": list(case_ids),
                    }])
                    entries = reply["objects"]
                    assert isinstance(entries, list)
                    self.assertEqual([entry["hits"] for entry in entries], [{"matched": len(hits)}] * repetitions)
                    self.assertEqual([entry["fields"] for entry in entries], [["cluster_id"] * len(case_ids)] * repetitions)
                    self.assertEqual([entry["out_of_corpus"] for entry in entries], [not hits] * repetitions)
                    self.assertEqual(reply["out_of_corpus_objects"], [] if hits else [
                        {"index": index, "type": "caption", "resolved": "unresolved", "citing_hits": 0}
                        for index in range(repetitions)
                    ])
                    for text in (name, *name.split(" v. ")):
                        self.assertNotIn(text, json.dumps(detail))
                        self.assertNotIn(text, repr(run))

    def test_name_row_past_cap_retains_its_cases_and_agrees_with_the_object(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        cap = config["exact_object_cap"]
        dockets = tuple(f"Fictitious docket {index}" for index in range(cap))
        name = "Velquill v. Dusklark"
        case_ids = (101001, 101002, 101003)
        message = "; ".join((*dockets, name))
        earlier = tuple(
            TurnObject(index, ExactObject("docket", message.index(docket), message.index(docket) + len(docket), docket), None)
            for index, docket in enumerate(dockets)
        )
        start = message.index(name)
        occurrence = CaseNameOccurrenceRecord(start, start + len(name), cap)
        matched = TurnObject(cap, ExactObject("caption", start, start + len(name), name, pattern_id=CASE_NAME_PATTERN_ID),
                             None, case_ids=case_ids)
        by_object: dict[int, tuple[SearchResult, ...]] = {
            index: (SearchResult(ObjectSearch("matched", "caption", "phrase", (docket,)), (_SELECTED,)),)
            for index, docket in enumerate(dockets)
        }
        leg = ObjectLegResult(by_object, None, 3, cap, cap, {index: index for index in by_object},
                              cap=cap, past_cap=(cap,), past_cap_legs=1)
        run = CaseNameRun(state="ran", names_read=1, forms_sent=1, candidates_read=len(case_ids), names_searched=1,
                          rows=(CaseNameRow((occurrence,), "searched", len(case_ids), len(case_ids), case_ids=case_ids),))

        reply = self._case_name_reply(run, (*earlier, matched), leg)

        detail, entries = reply["case_names"], reply["objects"]
        assert isinstance(detail, dict) and isinstance(entries, list)
        self.assertEqual(detail["names_searched"], 0)
        self.assertEqual(detail["rows"], [{
            "occurrences": [{"start": start, "end": start + len(name), "object_index": cap}],
            "outcome": "past_cap", "candidates": len(case_ids), "matched": len(case_ids),
            "form": None, "case_ids": list(case_ids),
        }])
        self.assertEqual(entries[-1]["index"], cap)
        self.assertEqual((entries[-1]["searched"], entries[-1]["hits"], entries[-1]["out_of_corpus"]), (False, {}, False))
        self.assertEqual(reply["out_of_corpus_objects"], [])
        self.assertEqual(run.rows[0].outcome, "searched")

    def test_none_read_and_scope_moved_and_bound_outcomes_have_no_objects(self) -> None:
        empty = ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0)
        none = self._case_name_reply(CaseNameRun(state="none_read"), (), empty)["case_names"]
        self.assertEqual(none, {"state": "none_read", "names_read": 0, "forms_sent": 0, "candidates_read": 0,
                                "names_searched": 0, "no_case": 0, "too_many": 0, "past_bound": 0,
                                "scope_moved": False, "rows": []})
        capped_name, moved_name = "Velquill v. Dusklark", "Fernquartz v. Frostplume"
        message = f"review {capped_name}; about {moved_name}"
        bound = CASE_NAME_MAX_CANDIDATES + 1
        rows = (
            CaseNameRow((CaseNameOccurrenceRecord(message.index(capped_name), message.index(capped_name) + len(capped_name)),),
                        "past_bound", bound, 0),
            CaseNameRow((CaseNameOccurrenceRecord(message.index(moved_name), len(message)),), "scope_moved", 1, 1),
        )
        run = CaseNameRun(state="ran", names_read=2, forms_sent=2, candidates_read=1, past_bound=1,
                          scope_moved=True, rows=rows)
        reply = self._case_name_reply(run, (), empty)
        detail = reply["case_names"]
        assert isinstance(detail, dict)
        self.assertEqual((detail["past_bound"], detail["scope_moved"], detail["names_searched"]), (1, True, 0))
        self.assertEqual([row["outcome"] for row in detail["rows"]], ["past_bound", "scope_moved"])
        self.assertEqual(reply["objects"], [])
        self.assertEqual(reply["out_of_corpus_objects"], [])

    def test_party_names_use_search_space_but_never_supply_the_questions_references(self) -> None:
        statute = ExactObject("statute", 0, 0, "18 U.S.C. § 9901", "/us/usc/t18/s9901")
        state = ExactObject("state_code", 0, 0, "Fictitious Code § 99")
        first = ExactObject("caption", 0, 0, "Fictitious Wren")
        second = ExactObject("caption", 0, 0, "Fictitious Falcon")
        unsearched = "Recognized and not searched by name: a state code section."
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        password = Path(self.enterContext(tempfile.TemporaryDirectory())) / "password"
        password.write_text("fixture-password", encoding="utf-8")

        async def search(message: str, objects: tuple[TurnObject, ...]) -> ObjectLegResult:
            transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"responses": [empty]}))
            async with httpx.AsyncClient(base_url="http://store.example.invalid", transport=transport) as client:
                return await objectleg.search(
                    client, "fixture", password, "fixture-index", message, objects, 1, cap=1, collapse=True,
                )

        for exact, recognized, paragraph, skipped in (
            ((state,), True, unsearched, 0),
            ((first, statute), True, "", 1),
            ((first, second), False, notice.looked_for_paragraph(notice.LookedForFacts(False)), 1),
            ((first, state, statute), True, unsearched, 1),
        ):
            with self.subTest(types=[obj.type for obj in exact]):
                message = "; ".join(obj.text for obj in exact)
                objects = tuple(
                    TurnObject(index, replace(obj, start=message.index(obj.text), end=message.index(obj.text) + len(obj.text)), None)
                    for index, obj in enumerate(exact)
                )
                leg = asyncio.run(search(message, objects))
                self.assertEqual(leg.past_cap_legs, skipped)
                facts = looked_for_facts(objects=objects, object_leg=leg, stated_scope=None)
                self.assertIs(facts.recognized, recognized)
                self.assertEqual(facts.items, ())
                self.assertEqual(facts.not_found, ())
                self.assertEqual(notice.looked_for_paragraph(facts), paragraph)

    def test_a_searched_case_name_alone_is_recognized_and_lists_nothing(self) -> None:
        name = "Velquill v. Dusklark"
        case_ids = (101001, 101002)
        named = ExactObject("caption", 0, len(name), name, pattern_id=CASE_NAME_PATTERN_ID)
        planned = replace(named, pattern_id=CAPTION_PATTERN_ID)
        none_recognized = notice.looked_for_paragraph(notice.LookedForFacts(False))
        for exact, searched, hits, recognized in (
            (named, True, (_SELECTED,), True),
            (named, True, (), True),
            (named, False, (), False),
            (planned, True, (_SELECTED,), False),
        ):
            with self.subTest(pattern=exact.pattern_id, searched=searched, found=bool(hits)):
                obj = TurnObject(0, exact, None, case_ids=case_ids if exact is named else ())
                results = (SearchResult(ObjectSearch("matched", "cluster_id", "term", (str(case_ids[0]),)), hits),)
                leg = ObjectLegResult(
                    {0: results} if searched else {}, None, 3, len(hits), int(searched), {0: 0} if searched else {},
                    cap=1 if searched else 0, past_cap=() if searched else (0,), past_cap_legs=int(not searched),
                )
                facts = looked_for_facts(objects=(obj,), object_leg=leg, stated_scope=None)
                self.assertIs(facts.recognized, recognized)
                items = (notice.LookedForItem("case_name"),) if recognized and searched else ()
                self.assertEqual(facts.items, items)
                self.assertEqual(facts.not_found, () if hits else items)
                self.assertEqual(facts.not_searched, ())
                paragraph = "" if recognized else none_recognized
                if items:
                    paragraph = "Looked for: a case named by its parties."
                    if not hits:
                        paragraph += " Not found in GIDEON's corpus: a case named by its parties."
                self.assertEqual(notice.looked_for_paragraph(facts), paragraph)

    def test_repeated_statute_has_one_search_and_one_display_even_beside_a_party_name(self) -> None:
        statute = "18 U.S.C. § 9901"
        section = ExactObject("statute", 0, len(statute), statute, "/us/usc/t18/s9901")
        party = "Fictitious Kestrel"
        objects = (
            TurnObject(0, ExactObject("caption", 0, len(party), party), None),
            TurnObject(1, section, None), TurnObject(2, section, None),
            TurnObject(3, ExactObject("docket", 0, 6, "99-987"), None),
        )
        item = notice.LookedForItem("statute", statute)
        for hits in ((), (_SELECTED,)):
            with self.subTest(found=bool(hits)):
                results = (SearchResult(ObjectSearch("matched", "cites", "term", (section.key or "",)), hits),)
                leg = ObjectLegResult(
                    {0: (SearchResult(_HELD, (_SELECTED,)),), 1: results, 2: results},
                    None, 1, 1 + len(hits), 2, {0: 0, 1: 1, 2: 1}, cap=2, past_cap=(3,), past_cap_legs=1,
                )
                facts = looked_for_facts(objects=objects, object_leg=leg, stated_scope=None)
                status = status_line_facts(
                    lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=leg, stated_scope=None,
                    final_set=self.final_set, court_file=self.court_file, out_of_corpus_scope=False,
                )
                self.assertEqual(facts.items, (item,))
                self.assertEqual(facts.not_found, () if hits else (item,))
                self.assertEqual(len(facts.not_found), status.out_of_corpus_object_count)

    def test_repeated_references_share_final_seats_and_each_affected_occurrence_is_named_in_the_prompt(self) -> None:
        config = effective_config({"exact_object_cap": 2, "final_reserved_exact_object": 1}, reranker=False)
        assert isinstance(config, dict)
        objects = tuple(
            TurnObject(index, ExactObject("bare_section", 0, 1, "Fictitious section reference"), None)
            for index in range(6)
        )
        matched = (SearchResult(_MATCHED, (_SELECTED,)),)
        cut = (SearchResult(_MATCHED, (_CUT,)),)
        object_leg = ObjectLegResult(
            {0: matched, 1: matched, 2: cut, 3: cut}, None, 1, 2, 2, {0: 0, 1: 0, 2: 2, 3: 2},
            cap=config["exact_object_cap"], past_cap=(4, 5), past_cap_legs=1,
        )
        final_set = replace(
            self.final_set, hits=(replace(self.final_set.hits[0], seat="pin", object=0),),
            counts={**self.final_set.counts, "object_seats": {0: 1, 2: 0}, "objects_unseated": [2], "budget_dropped": 1},
        )

        reply = retrieval_provenance(
            config=config, collection="fixture-caselaw", legs={}, fusion=FusionResult((), {}),
            objects=objects, object_leg=object_leg, stated_scope=None, final_set=final_set,
            plan_outcome=None, route=None, sub_queries=(), exemption=None, out_of_corpus_scope=False,
            history_counts=HistoryCounts(0, 0), every_instance=False, carry=self.carry, attachments=self.attachments,
            cited_cases=self.cited_cases,
        )

        entries, final_detail = reply["objects"], reply["final_set"]
        assert isinstance(entries, list) and isinstance(final_detail, dict)
        self.assertEqual([entry["final_seats"] for entry in entries], [1, 1, 0, 0, 0, 0])
        self.assertEqual(final_detail["reserved_exact_object"], config["final_reserved_exact_object"])
        self.assertEqual(final_detail["reserved_matter"], config["final_reserved_matter"])
        facts = status_line_facts(
            lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=None, final_set=final_set, court_file=self.court_file, out_of_corpus_scope=False,
        )
        self.assertIs(facts.scope_emptied, False)
        self.assertEqual(facts.overflow, OverflowCounts(searched=2, past_cap=1, unseated=1))
        prompt = prompt_provenance(
            version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=None, final_set=final_set, court_file=self.court_file,
            searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
        )
        self.assertEqual(prompt.unsearched_objects, (ObjectReference(4, "bare_section"), ObjectReference(5, "bare_section")))
        self.assertEqual(prompt.unseated_objects, (ObjectReference(2, "bare_section"), ObjectReference(3, "bare_section")))
        self.assertEqual(prompt.out_of_corpus_objects, ())

    def test_a_repeated_missing_reference_counts_once_on_the_status_line_and_is_named_at_each_occurrence(self) -> None:
        objects = tuple(
            TurnObject(index, ExactObject("bare_section", 0, 1, "Fictitious section reference"), None)
            for index in range(7)
        )
        missing = (SearchResult(_MATCHED, ()),)
        owners = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 6: 0}
        object_leg = ObjectLegResult(
            dict.fromkeys(owners, missing), None, 1, 0, 5, owners, cap=5, past_cap=(5,), past_cap_legs=1,
        )

        facts = status_line_facts(
            lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=None, final_set=self.final_set, court_file=self.court_file, out_of_corpus_scope=False,
        )
        self.assertIs(facts.scope_emptied, False)
        prompt = prompt_provenance(
            version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
            stated_scope=None, final_set=self.final_set, court_file=self.court_file,
            searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
        )

        self.assertEqual(facts.out_of_corpus_object_count, 5)
        references = looked_for_facts(objects=objects, object_leg=object_leg, stated_scope=None)
        self.assertEqual(references.items, (notice.LookedForItem("bare_section", count=facts.out_of_corpus_object_count),))
        self.assertEqual(references.not_found, references.items)
        self.assertEqual(facts.overflow, OverflowCounts(searched=5, past_cap=1))
        self.assertEqual([obj.index for obj in prompt.out_of_corpus_objects], [0, 1, 2, 3, 4, 6])

    def test_out_of_corpus_membership_is_shared_and_only_final_citing_chunks_count_in_the_prompt(self) -> None:
        kinds: tuple[ObjectType, ...] = (
            "case_cite", "case_cite", "case_cite", "case_cite", "bare_section", "docket", "case_cite", "docket",
        )
        objects = tuple(
            TurnObject(index, ExactObject(kind, 0, 1, "[FICTIONAL TEST ONLY] object text"), None)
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
            6: (SearchResult(ObjectSearch("matched", "caption", "phrase", ("Fictitious missing docket",)), ()),),
        }
        cap = len(by_object)
        object_leg = ObjectLegResult(
            by_object, None, 3, 5, sum(map(len, by_object.values())), {index: index for index in by_object},
            cap=cap, past_cap=(7, 8), past_cap_legs=1,
        )
        config = effective_config({"exact_object_cap": cap}, reranker=False)
        assert isinstance(config, dict)
        outside, inside = "ca1", "ca11"
        courts = self.fixture["courts"]
        message = f"{courts[outside]['name']} or {courts[inside]['name']}?"
        named = self.court_file.match(message, ())
        stated_scope = self.court_file.resolve(named, self.lockfiles)
        assert stated_scope is not None

        for scope in (None, stated_scope):
            with self.subTest(scoped=scope is not None):
                outcomes = {
                    1: CaseCiteOutcome("after", inside),
                    2: CaseCiteOutcome("after", inside),
                    3: CaseCiteOutcome("before", None),
                    4: CaseCiteOutcome("undecided", None) if scope is None else CaseCiteOutcome(None, inside),
                    6: CaseCiteOutcome("after", inside),
                    7: CaseCiteOutcome("after", inside),
                }
                reply = retrieval_provenance(
                    config=config, collection="fixture-caselaw", legs={}, fusion=FusionResult((), {}),
                    objects=objects, object_leg=object_leg, stated_scope=scope, final_set=self.final_set,
                    plan_outcome=None, route=None, sub_queries=(), exemption=None, out_of_corpus_scope=False,
                    history_counts=HistoryCounts(0, 0), every_instance=False, case_cite_outcomes=outcomes, carry=self.carry,
                    attachments=self.attachments, cited_cases=self.cited_cases,
                )
                self.assertEqual(out_of_corpus_case_cites(objects, object_leg, scope), objects[1:4])
                references = looked_for_facts(objects=objects, object_leg=object_leg, stated_scope=scope)
                status = status_line_facts(
                    lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
                    stated_scope=scope, final_set=self.final_set, court_file=self.court_file, out_of_corpus_scope=False,
                )
                self.assertEqual(sum(item.count for item in references.not_found), status.out_of_corpus_object_count)
                self.assertEqual(references.not_found, (
                    notice.LookedForItem("case_cite", count=3), notice.LookedForItem("docket"),
                ))
                self.assertIs(references.scoped, scope is not None)
                searched = self.court_file.searched_corpus(self.lockfiles, scope)
                prompt = prompt_provenance(
                    version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
                    stated_scope=scope, final_set=self.final_set, court_file=self.court_file, searched_corpus=searched,
                )
                resolved = "unresolved" if scope is None else "unresolved_in_scope"
                entries = [
                    {"index": 2, "type": "case_cite", "resolved": resolved, "citing_hits": 1,
                     "snapshot": "after", "court": inside},
                    {"index": 3, "type": "case_cite", "resolved": resolved, "citing_hits": 1, "snapshot": "before"},
                    {"index": 4, "type": "case_cite", "resolved": resolved, "citing_hits": 0,
                     **({"snapshot": "undecided"} if scope is None else {"court": inside})},
                    {"index": 6, "type": "docket", "resolved": resolved, "citing_hits": 0},
                ]
                expected_courts: tuple[OutOfCorpusCourt, ...] = ()
                filter_lines: tuple[str, ...] = ()
                if scope is not None:
                    entries.append({"type": "court", "resolved": outside})
                    expected_courts = (OutOfCorpusCourt(outside, courts[outside]["name"]),)
                    filters = reply["filters"]
                    assert isinstance(filters, dict)
                    self.assertIs(filters["user_stated_scope"]["names_installed"], True)
                    named_names = ", ".join(courts[court]["name"] for court in (outside, inside))
                    searched_names = ", ".join(courts[court]["name"] for court in ("scotus", inside, "alnd"))
                    filter_lines = (
                        f"The courts named in the question were {named_names}. "
                        f"The courts searched within that scope were {searched_names}.",
                    )
                self.assertEqual(json.dumps(reply["out_of_corpus_objects"]), json.dumps(entries))
                reply_objects = reply["objects"]
                assert isinstance(reply_objects, list)
                self.assertEqual([entry["searched"] for entry in reply_objects], [True] * cap + [False, False])
                self.assertEqual(
                    [entry["out_of_corpus"] for entry in reply_objects],
                    [False, True, True, True, False, True, False, False],
                )
                for entry in reply_objects[cap:]:
                    self.assertEqual((entry["leg"], entry["fields"], entry["hits"], entry["seats"]), (None, [], {}, 0))
                legs = reply["legs"]
                assert isinstance(legs, dict)
                self.assertEqual(legs["objects"], {
                    "store": "opensearch", "limit": object_leg.limit, "returned": object_leg.returned,
                    "searches": object_leg.searches, "cap": cap, "past_cap": 1,
                })
                self.assertEqual(prompt, PromptProvenance(
                    self.lockfiles, "off", filter_lines=filter_lines, out_of_corpus_objects=(
                        OutOfCorpusObject(2, "case_cite", resolved, True),
                        OutOfCorpusObject(3, "case_cite", resolved, False),
                        OutOfCorpusObject(4, "case_cite", resolved, False),
                        OutOfCorpusObject(6, "docket", resolved, False),
                    ), out_of_corpus_courts=expected_courts,
                    unsearched_objects=(ObjectReference(7, "case_cite"), ObjectReference(8, "docket")),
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
            cap=1, past_cap=(), past_cap_legs=0,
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
            version=LEGAL_INSTRUCTION_3, lockfiles=lockfiles, plan_outcome=None, objects=objects, object_leg=object_leg,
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
            stated_scope=scope, final_set=final_set, court_file=court_file, out_of_corpus_scope=False,
        )
        self.assertEqual(facts, StatusLineFacts(
            lockfiles=tuple(prompt.lockfiles),
            named_courts=named_courts,
            out_of_corpus_courts=tuple(court.name for court in prompt.out_of_corpus_courts),
            out_of_corpus_object_count=len(prompt.out_of_corpus_objects),
            fallback=prompt.plan_mode == "fallback",
            passage_count=len(fixture["hits"]),
            budget_emptied=False,
            scope_emptied=False,
            overflow=OverflowCounts(searched=1),
        ))
        for value in (*named_courts, *lockfiles):
            self.assertNotIn(value, repr(facts))

    def test_one_grant_with_empty_stores_keeps_its_generation_and_zero_counts(self) -> None:
        config = effective_config({"reservations.matter": 7}, reranker=False)
        assert isinstance(config, dict)
        kb = "fixture-empty"
        run = MatterRun("fixture-upload-generation", config["reservations.matter"], {kb: {"dense": 0, "lexical": 0}}, {})
        provenance = retrieval_provenance(
            config=config, collection=TURN_COLLECTION, legs={}, fusion=FusionResult((), {}),
            objects=(), object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
            stated_scope=None, final_set=self.final_set, plan_outcome=None, route=None, sub_queries=(),
            exemption=None, out_of_corpus_scope=False, history_counts=HistoryCounts(0, 0), every_instance=False,
            carry=self.carry, cited_cases=self.cited_cases,
            attachments=self.attachments, floor_collections={TURN_COLLECTION, MATTERS_COLLECTION}, granted={kb}, matter_run=run,
        )
        self.assertEqual(provenance["filters"], {
            "floor": {"collections": sorted([TURN_COLLECTION, MATTERS_COLLECTION]), "kb_ids": [kb]},
            "user_stated_scope": None, "narrowing": None,
        })
        self.assertEqual(provenance["matters"], {
            "gen_id": run.gen_id, "reservation": config["reservations.matter"],
            "by_kb": {kb: {"dense": 0, "lexical": 0, "pool_seats": 0, "final_hits": 0, "copies": {}}},
        })

    def test_reply_credits_shared_chunks_to_both_grants_only_after_the_pool_cut(self) -> None:
        """Each seat counts for every grant that returned it and leaves corpus legs separate."""
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        generation = PinnedGeneration(
            "fixture-corpus", TURN_COLLECTION, "fixture-space", self.lockfiles, FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        first, second = "fixture-a", "fixture-z"
        shared = PoolEntry("shared", 2, 0.0, (), "fixture-hash", False, "matter", rank=2, matter_rank=1)
        other = replace(shared, chunk_id="pool-only", pool_rank=3, rank=3, matter_rank=2, dupe_cluster="other-hash")
        corpus = PoolEntry(_SELECTED.chunk_id, 1, 1.0, (("dense", 1),), _SELECTED.dupe_cluster, False, "persuasive", rank=1)
        fusion = FusionResult((corpus, shared, other), {"matter_kept": 2, "matter_cut": 1, "matter_apart": 1})
        run = MatterRun(
            "fixture-upload-generation", 4,
            {second: {"dense": 1, "lexical": 3}, first: {"dense": 2, "lexical": 0}},
            {shared.chunk_id: (first, second), other.chunk_id: (second,), _CUT.chunk_id: (first,), corpus.chunk_id: (second,)},
            {
                shared.chunk_id: {
                    first: MatterCopies(0, ()),
                    second: MatterCopies(4, (("other-chunk", "other-doc"),), unchecked=3),
                },
                other.chunk_id: {second: MatterCopies(2, (("third-chunk", "third-doc"), ("fourth-chunk", "fourth-doc")))},
                _CUT.chunk_id: {first: MatterCopies(1, (("cut-chunk", "cut-doc"),))},
                corpus.chunk_id: {second: MatterCopies(1, (("corpus-chunk", "corpus-doc"),))},
            },
            documents={first: {"ready": 2, "processing": 3, "failed": 1, "total": 6}},
        )
        selected = replace(
            self.final_set.hits[0], number=2, chunk_id=shared.chunk_id, pool_rank=2, rank=2, authority_tier="matter",
        )
        carried = replace(selected, number=3, chunk_id=other.chunk_id, pool_rank=other.pool_rank, rank=other.rank, seat="carried")
        final = replace(self.final_set, hits=(*self.final_set.hits, selected, carried), carried_count=1)
        timings = TurnTimings(
            record=0, extraction=0, plan=0, embedding=0, dense=(), controlling=None, lexical=(), objects=None,
            fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0, total=1, matters=0.375, attachments=0.125,
        )
        entry = attachments.provenance_entry(attachments.Counts(named=4, searched=2, preparing=1, unconfirmed=1))
        reply = reply_body(
            generation, fusion, final, config=config, legs={"dense": LegRun("qdrant", config["leg_limit"], 1)},
            objects=(), stated_scope=None,
            object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
            retrieval_config_hash="fixture-hash", timings=timings, plan_outcome=None, route=None, sub_queries=(),
            exemption=None, out_of_corpus_scope=False, history_counts=HistoryCounts(0, 0), every_instance=False,
            carry=self.carry, cited_cases=self.cited_cases,
            attachments=entry, floor_collections=(MATTERS_COLLECTION, TURN_COLLECTION), granted=(second, first), matter_run=run,
        )
        provenance = reply["provenance"]
        assert isinstance(provenance, dict)
        self.assertEqual(provenance["attachments"], entry)
        self.assertEqual(provenance["filters"]["floor"], {
            "collections": [TURN_COLLECTION, MATTERS_COLLECTION], "kb_ids": [first, second],
        })
        self.assertEqual(provenance["matters"], {
            "gen_id": run.gen_id, "reservation": run.reservation,
            "by_kb": {
                first: {"dense": 2, "lexical": 0, "pool_seats": 1, "final_hits": 1, "copies": {},
                        "documents": {"ready": 2, "processing": 3, "failed": 1, "total": 6}},
                second: {"dense": 1, "lexical": 3, "pool_seats": 2, "final_hits": 1, "copies": {
                    shared.chunk_id: {"count": 4, "unchecked": 3, "members": [{"chunk_id": "other-chunk", "doc_id": "other-doc"}]},
                    other.chunk_id: {"count": 2, "unchecked": 0, "members": [
                        {"chunk_id": "third-chunk", "doc_id": "third-doc"},
                        {"chunk_id": "fourth-chunk", "doc_id": "fourth-doc"},
                    ]},
                }},
            },
        })
        self.assertEqual(set(provenance["legs"]), {"dense", "objects"})
        self.assertEqual(provenance["final_set"]["reserved_matter"], config["final_reserved_matter"])
        self.assertEqual(reply["timings_ms"], {**replace(timings, matters=None).to_milliseconds(), "matters": 375.0})
        self.assertEqual(timings.to_milliseconds()["attachments"], 125.0)

    def test_reply_serializes_history_counts_timing_and_every_instance(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        generation = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", self.lockfiles, FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        timings = TurnTimings(
            record=0, extraction=0, plan=0, embedding=0, dense=(), controlling=None, lexical=(), objects=None,
            fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0, total=1,
        )
        capped = {
            "read": 2,
            "substituted": 3,
            "substitutions": [{"leg": "lexical", "rank": 1, "from": "fixture-earlier", "to": "fixture-later"}],
        }
        for counts, stages, removed, milliseconds, every_instance, later_copies in (
            (HistoryCounts(2, 1), timings, None, 0.0, False, None),
            (HistoryCounts(2, 1, 3), replace(timings, history=0.25), 3, 250.0, True, capped),
        ):
            with self.subTest(removed=removed):
                reply = reply_body(
                    generation, FusionResult((), {}), self.final_set, config=config,
                    legs={}, objects=(), stated_scope=None,
                    object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=config["exact_object_cap"], past_cap=(), past_cap_legs=0),
                    retrieval_config_hash="fixture-config-hash", timings=stages, plan_outcome=None, route=None,
                    sub_queries=(), exemption=None, out_of_corpus_scope=False, history_counts=counts,
                    every_instance=every_instance, later_copies=later_copies, carry=self.carry,
                    attachments=self.attachments, cited_cases=self.cited_cases,
                )
                provenance, timing_ms = reply["provenance"], reply["timings_ms"]
                assert isinstance(provenance, dict) and isinstance(timing_ms, dict)
                self.assertEqual(provenance["attachments"], self.attachments)
                self.assertEqual(timing_ms["attachments"], 0.0)
                self.assertEqual(provenance["history"], {"entries": 2, "assistant_entries": 1, "citations_removed": removed})
                self.assertEqual(timing_ms["history"], milliseconds)
                self.assertEqual(provenance["filters"]["floor"], {"collections": [generation.collection], "kb_ids": []})
                self.assertEqual(provenance["matters"], {
                    "gen_id": None, "reservation": config["reservations.matter"], "by_kb": {},
                })
                self.assertNotIn("matters", timing_ms)
                self.assertEqual(
                    provenance["later_copies"],
                    later_copies if later_copies is not None else {"read": 0, "substituted": 0, "substitutions": []},
                )
                self.assertEqual(provenance["support"]["question"], {
                    "kind": "law", "decided_by": "default", "every_instance": every_instance,
                })
                self.assertEqual(provenance["amendment_search"], {
                    "ran": False, "triggering_objects": [], "dense_returned": 0, "lexical_returned": 0,
                    "controlling_returned": 0, "later_copies_substituted": 0, "candidates_read": 0,
                    "amendment_candidates": 0, "amendment_seated": 0, "amendment_under_floor": 0,
                    "amendment_repeats": 0, "appended": 0,
                })
                self.assertEqual(provenance["case_names"], {
                    "state": "off", "names_read": 0, "forms_sent": 0, "candidates_read": 0, "names_searched": 0,
                    "no_case": 0, "too_many": 0, "past_bound": 0, "scope_moved": False, "rows": [],
                })
                self.assertEqual(timing_ms["amendment_search"], 0.0)
                self.assertEqual(timing_ms["citation_prior"], 0.0)
                self.assertEqual(provenance["citation_prior"], {
                    "read": 0, "counted": 0, "shared": 0, "moved": 0, "unfactored": [],
                })

    def test_citation_prior_reports_the_final_order_with_the_documents_read_before_scope(self) -> None:
        config = effective_config({"citation_prior": "on"}, reranker=True)
        assert isinstance(config, dict)
        own = replace(self.final_set, counts={
            **self.final_set.counts, "object_seats": {}, "prior_moved": 0, "prior_unfactored": [1],
        })
        for selected, order in ((own, [1]), (emptied_by_scope(own), [])):
            with self.subTest(order=order):
                entry = retrieval_provenance(
                    config=config, collection=TURN_COLLECTION, legs={}, fusion=FusionResult((), {}),
                    objects=(), object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
                    stated_scope=None, final_set=selected, plan_outcome=None, route=None, sub_queries=(),
                    exemption=None, out_of_corpus_scope=not order, history_counts=HistoryCounts(0, 0), every_instance=False,
                    carry=self.carry, attachments=self.attachments, prior_counts={"read": 3, "counted": 1, "shared": 1},
                    cited_cases=self.cited_cases,
                )
                self.assertEqual(entry["citation_prior"], {
                    "read": 3, "counted": 1, "shared": 1, "moved": 0, "unfactored": order,
                })
                detail = entry["final_set"]
                assert isinstance(detail, dict)
                self.assertNotIn("prior_unfactored", detail)
                self.assertNotIn("prior_moved", detail)
                self.assertEqual(selected.counts["prior_unfactored"], order)

    def test_reply_appends_amendment_entries_and_counts_only_own_hits_for_support(self) -> None:
        config = effective_config({"amendment_search": "on", "abstention.thin_below": 2}, reranker=True)
        assert isinstance(config, dict)
        generation = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", self.lockfiles, FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        own = PoolEntry(_SELECTED.chunk_id, 1, 0.5, (("dense", 1),), _SELECTED.dupe_cluster, False, "persuasive", rank=1)
        appended = PoolEntry("fixture-change", 2, 0.4, (), "fixture-change-cluster", False, "persuasive", rank=2,
                             stage2_score=0.9, appended=True)
        hit = FinalHit(2, appended.chunk_id, 2, 2, 0.9, "persuasive", "amendment", None, "fixture-change-doc", 10)
        counts = {"amendment_candidates": 4, "amendment_seated": 1, "amendment_under_floor": 2,
                  "amendment_repeats": 1, "own_hits": 1}
        final_set = replace(self.final_set, hits=(*self.final_set.hits, hit), appended_entries=(appended,),
                            counts={**self.final_set.counts, **counts, "size": 2})
        run = AmendmentRun(True, (0, 6), 3, 4, 1, 2, 4)
        timings = TurnTimings(record=0, extraction=0, plan=0, embedding=0, dense=(), controlling=None, lexical=(),
                              objects=None, fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0,
                              total=1, amendment_search=0.25)
        reply = reply_body(
            generation, FusionResult((own,), {}), final_set, config=config, legs={}, objects=(), stated_scope=None,
            object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
            retrieval_config_hash="fixture-config-hash", timings=timings, plan_outcome=None, route=None,
            sub_queries=(), exemption=None, out_of_corpus_scope=False, history_counts=HistoryCounts(0, 0),
            every_instance=False, amendment_run=run, carry=self.carry, attachments=self.attachments,
            cited_cases=self.cited_cases,
        )
        self.assertEqual(reply["pool"], [own.to_wire(), appended.to_wire()])
        self.assertEqual(reply["final_set"], [item.to_wire() for item in final_set.hits])
        provenance = reply["provenance"]
        assert isinstance(provenance, dict)
        self.assertEqual(provenance["amendment_search"], {
            "ran": True, "triggering_objects": [0, 6], "dense_returned": 3, "lexical_returned": 4,
            "controlling_returned": 1, "later_copies_substituted": 2, "candidates_read": 4,
            **{key: value for key, value in counts.items() if key != "own_hits"}, "appended": 1,
        })
        self.assertEqual((provenance["support"]["count"], provenance["support"]["level"]), (1, "thin"))
        self.assertEqual(reply["timings_ms"], timings.to_milliseconds())

    def test_scope_input_and_rule_fact_are_recorded_even_without_dropped_hits(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        outside = "ca1"
        message = self.fixture["courts"][outside]["name"]
        named = self.court_file.match(message, ())
        stated_scope = self.court_file.resolve(named, self.lockfiles)
        self.assertIsNotNone(stated_scope)
        object_leg = ObjectLegResult({}, None, 3, 0, 0, {}, cap=config["exact_object_cap"], past_cap=(), past_cap_legs=0)
        selected = replace(self.final_set, counts={
            **self.final_set.counts, "object_seats": {}, "scope_dropped": 0, "budget_dropped": 0,
        })
        unsupported = replace(selected, hits=(), support_level="none")
        for final_set, rule_applied, dropped in (
            (selected, False, 0),
            (unsupported, False, 0),
            (emptied_by_scope(selected), True, len(selected.hits)),
            (emptied_by_scope(unsupported), True, 0),
        ):
            with self.subTest(rule_applied=rule_applied, dropped=dropped, support_level=final_set.support_level):
                reply = retrieval_provenance(
                    config=config, collection="fixture-caselaw", legs={}, fusion=FusionResult((), {}),
                    objects=(), object_leg=object_leg, stated_scope=stated_scope, final_set=final_set,
                    plan_outcome=None, route=None, sub_queries=(), exemption=None, out_of_corpus_scope=rule_applied,
                    history_counts=HistoryCounts(0, 0), every_instance=False, carry=self.carry,
                    attachments=self.attachments, cited_cases=self.cited_cases,
                )
                filters, support, final_detail = reply["filters"], reply["support"], reply["final_set"]
                assert isinstance(filters, dict) and isinstance(support, dict) and isinstance(final_detail, dict)
                self.assertIs(filters["user_stated_scope"]["names_installed"], False)
                self.assertIs(support["out_of_corpus_scope"], rule_applied)
                self.assertEqual(final_detail["scope_dropped"], dropped)
                facts = status_line_facts(
                    lockfiles=self.lockfiles, plan_outcome=None, objects=(), object_leg=object_leg,
                    stated_scope=stated_scope, final_set=final_set, court_file=self.court_file,
                    out_of_corpus_scope=rule_applied,
                )
                self.assertIs(facts.scope_emptied, rule_applied)
                self.assertEqual(facts.passage_count, len(final_set.hits))
                self.assertFalse(facts.budget_emptied)

    def test_frozen_reply_records_the_scope_but_never_applies_the_rule(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        message = self.fixture["courts"]["ca1"]["name"]
        named = self.court_file.match(message, ())
        stated_scope = self.court_file.resolve(named, self.lockfiles)
        self.assertIsNotNone(stated_scope)
        reply = frozen_reply_body(
            self.final_set, lockfiles=self.lockfiles, config=config, stated_scope=stated_scope, timings_ms={},
            history_counts=HistoryCounts(0, 0), every_instance=False,
        )
        provenance = reply["provenance"]
        assert isinstance(provenance, dict)
        self.assertIs(provenance["filters"]["user_stated_scope"]["names_installed"], False)
        self.assertIs(provenance["support"]["out_of_corpus_scope"], False)
        self.assertEqual(reply["final_set"], [hit.to_wire() for hit in self.final_set.hits])
        self.assertNotIn("carry", provenance)
        self.assertNotIn("attachments", provenance)
        self.assertNotIn("case_names", provenance)

    def test_servable_spans_change_only_retrieval_and_count_overlap_once(self) -> None:
        stages = TurnTimings(
            record=0.5, extraction=0.25, history=0.125, plan=1, embedding=1.5,
            dense=(RequestSpan(1, 3),), controlling=RequestSpan(0, 1), lexical=(RequestSpan(2, 4),),
            objects=RequestSpan(5, 6), fusion=0.25, rerank_passages=0.5, rerank_queue=0.125,
            rerank=0.75, passages=0.25, total=12,
        )
        expected = {
            "record": 500, "extraction": 250, "history": 125, "plan": 1000, "embedding": 1500,
            "dense": 2000, "controlling": 1000, "lexical": 2000, "objects": 1000, "later_copies": 0, "carry": 0,
            "attachments": 0, "fusion": 250,
            "rerank_passages": 500, "rerank_queue": 125, "rerank": 750, "passages": 250, "total": 12000,
            "amendment_search": 0, "citation_prior": 0, "cited_cases": 0,
            "retrieval": 5250,  # [0, 4] and [5, 6] plus fusion
        }
        self.assertEqual(stages.to_milliseconds(), expected)
        self.assertEqual(replace(stages, attachments=0.625).to_milliseconds(), {**expected, "attachments": 625})
        scored = replace(stages, citation_prior=RequestSpan(8, 8.5))
        self.assertEqual(scored.to_milliseconds(), {**expected, "citation_prior": 500})
        guarded = replace(stages, servable=(RequestSpan(3, 7), RequestSpan(6, 8)))
        self.assertEqual(guarded.to_milliseconds(), {**expected, "retrieval": 8250})  # [0, 8] plus fusion
        self.assertEqual(replace(stages, amendment_search=0.75).to_milliseconds(), {**expected, "amendment_search": 750})
        self.assertEqual(replace(stages, matters=0.0).to_milliseconds(), {**expected, "matters": 0.0})
        matter = replace(stages, matters=3.0, matter_spans=(RequestSpan(4, 7),))
        self.assertEqual(matter.to_milliseconds(), {**expected, "matters": 3000, "retrieval": 7250})  # [0, 7] plus fusion

    def test_stated_scope_uses_the_turns_instruction_for_named_and_searched_courts(self) -> None:
        court = self.fixture["courts"]["ca11"]["name"]
        scope = self.court_file.resolve(self.court_file.match(court, ()), self.lockfiles)
        assert scope is not None
        searched = self.court_file.searched_corpus(self.lockfiles, scope)
        self.assertTrue(searched.court_names)
        with fictitious_instruction() as version:
            built = prompt_provenance(
                version=version, lockfiles=self.lockfiles, plan_outcome=None, objects=(),
                object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
                stated_scope=scope, final_set=self.final_set, court_file=self.court_file, searched_corpus=searched,
            )
        search = version.searched_courts_line.format(searched=", ".join(searched.court_names))
        self.assertEqual(built.filter_lines, (version.stated_scope_line.format(named=court, search=search),))

    def test_prompt_uses_the_plan_outcomes_mode(self) -> None:
        plan = QueryPlan("lookup", ("Fictitious moonbell question",), (), 0, 0, None)
        for outcome, mode in ((None, "off"), (plan, "on"), (PlanFallback("timeout", 0), "fallback")):
            with self.subTest(mode=mode):
                self.assertEqual(prompt_provenance(
                    version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=outcome, objects=(),
                    object_leg=ObjectLegResult({}, None, 3, 0, 0, {}, cap=0, past_cap=(), past_cap_legs=0),
                    stated_scope=None, final_set=self.final_set, court_file=self.court_file,
                    searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
                ), PromptProvenance(self.lockfiles, mode))

    def test_carried_hits_extend_pool_and_prompt_without_changing_support_or_retrieval_time(self) -> None:
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        own = self.final_set.hits[0]
        pool = PoolEntry(own.chunk_id, own.pool_rank, 0.5, (("dense", 1),), own.doc_id, False, own.authority_tier, rank=own.rank)
        tail = PoolEntry("fixture-carried-chunk", 2, 0.0, (), "fixture-carried-cluster", False, "persuasive", rank=2, carried=True)
        carried = FinalHit(2, tail.chunk_id, tail.pool_rank, tail.rank, None, tail.authority_tier,
                           "carried", None, "fixture-carried-doc", 5)
        final_set = replace(self.final_set, hits=(own, carried), carried_count=1, appended_entries=(tail,))
        entry = provenance_entry(Thread("cited", (tail.chunk_id,)), seated=1)
        generation = PinnedGeneration(
            "fixture-generation", "fixture-caselaw", "fixture-space", self.lockfiles, FICTITIOUS_PIPELINE,
            StoreNames("fixture-lexical", "fixture-dense"),
        )
        object_leg = ObjectLegResult({}, None, 0, 0, 0, {}, cap=config["exact_object_cap"], past_cap=(), past_cap_legs=0)
        timings = TurnTimings(
            record=0, extraction=0, plan=0, embedding=0, dense=(RequestSpan(0, 1),), controlling=None,
            lexical=(), objects=None, fusion=0, rerank_passages=0, rerank_queue=0, rerank=0, passages=0, total=2, carry=0.125,
        )
        fusion = FusionResult((pool,), {"union": 1})
        reply = reply_body(
            generation, fusion, final_set, config=config, legs={}, objects=(), object_leg=object_leg,
            stated_scope=None, retrieval_config_hash="fixture-hash", timings=timings, plan_outcome=None, route=None,
            sub_queries=(), exemption=None, out_of_corpus_scope=False, history_counts=HistoryCounts(0, 0),
            every_instance=False, carry=entry, attachments=self.attachments, cited_cases=self.cited_cases,
        )
        self.assertEqual(reply["pool"], [pool.to_wire(), tail.to_wire()])
        self.assertEqual(reply["final_set"], [own.to_wire(), carried.to_wire()])
        provenance = reply["provenance"]
        assert isinstance(provenance, dict)
        self.assertEqual(provenance["carry"], entry)
        self.assertEqual(provenance["support"]["count"], len(self.final_set.hits))
        self.assertEqual(provenance["support"]["level"], self.final_set.support_level)
        self.assertEqual(provenance["fusion"], fusion.counts)
        self.assertEqual(reply["timings_ms"], replace(timings, carry=0).to_milliseconds() | {"carry": 125.0})
        facts = status_line_facts(
            lockfiles=self.lockfiles, plan_outcome=None, objects=(), object_leg=object_leg, stated_scope=None,
            final_set=final_set, court_file=self.court_file, out_of_corpus_scope=False,
        )
        self.assertEqual((facts.passage_count, facts.carried_count, facts.budget_emptied), (1, 1, False))
        prompt = prompt_provenance(
            version=LEGAL_INSTRUCTION_3, lockfiles=self.lockfiles, plan_outcome=None, objects=(), object_leg=object_leg, stated_scope=None,
            final_set=final_set, court_file=self.court_file, searched_corpus=self.court_file.searched_corpus(self.lockfiles, None),
        )
        self.assertEqual(prompt.carried_numbers, (carried.number,))
