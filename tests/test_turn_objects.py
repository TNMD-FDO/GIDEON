"""The turn's exact-object extraction and lexical leg table."""

import asyncio
import io
import logging
import sys
import traceback
import unittest
import warnings
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from functools import partial
from threading import Event, Lock, get_ident
from types import ModuleType
from typing import cast
from unittest.mock import DEFAULT, Mock, call, patch

from test_extraction_set import _available_case_files
from test_turn_freeform import fictitious_hit
from test_turn_history import (
    EYECITE_AVAILABLE,
    finding_at,
    fixture_findings,
    history_fixture,
)

from gideon.casecite.found import CaseCiteExtraction, CaseCiteFacts, FoundCitation
from gideon.extraction import OBJECT_TYPES, ExactObject, contract, extract
from gideon.extraction.grammar import registry_types
from gideon.extraction.scoring import active_cases
from gideon.turn import casenames, details, freeform, history, objects
from gideon.turn.citation import CanonicalSpan
from gideon.turn.kinds import read_user_details
from gideon.turn.states import State, TurnFailure
from gideon.worker.logs import _DROPPED_LOGGERS


def _active_labels(test_case: unittest.TestCase) -> Iterator[tuple[str, str, ExactObject]]:
    files = tuple(tuple(line.record for line in lines) for _, _, lines in _available_case_files(test_case))
    for case in active_cases(files):
        message = cast(str, case["question"])
        expected = cast(dict[str, list[dict[str, object]]], case["expected"])
        for label in expected["objects"]:
            yield cast(str, case["id"]), message, contract.object_from_wire({
                "key": None, "pattern_id": None, "subsections": [], **label,
            })


class LegTable(unittest.TestCase):
    def test_case_cite_sends_typed_then_indexed_spelling_to_both_searches(self) -> None:
        typed = "444 U. S. 987"
        message = f"[FICTIONAL TEST ONLY] {typed}"
        obj = ExactObject("case_cite", message.index(typed), len(message), typed)
        indexed = "444 U.S. 987"
        for spelling, values in (
            (indexed, (typed, indexed)), (typed, (typed,)), (None, (typed,)),
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual(objects.object_leg(obj, spelling, message), (
                    objects.ObjectSearch("held", "caption", "phrase", values),
                    objects.ObjectSearch("citing", "cites", "term", values),
                ))

    def test_case_cite_typed_with_a_no_break_space_sends_it_as_typed_then_indexed(self) -> None:
        typed = "912 F.3d 455"
        indexed = "912 F.3d 455"
        message = f"[FICTIONAL TEST ONLY] {typed}"
        start = message.index(typed)
        cite = ExactObject("case_cite", start, start + len(typed), typed)

        extracted = asyncio.run(objects.extract_objects(
            message, lambda _: CaseCiteExtraction(((cite, indexed),), ()),
        ))

        self.assertEqual(contract.span_violations(message, (cite,)), ())
        self.assertEqual(extracted.objects, (objects.TurnObject(0, cite, indexed),))
        self.assertEqual(objects.object_leg(cite, indexed, message), (
            objects.ObjectSearch("held", "caption", "phrase", (typed, indexed)),
            objects.ObjectSearch("citing", "cites", "term", (typed, indexed)),
        ))

    def test_every_declared_extractor_type_has_a_leg(self) -> None:
        message = "[FICTIONAL TEST ONLY]"
        leg_types = set()
        for object_type in OBJECT_TYPES:
            key = "fixture/fictional-key" if object_type in contract.KEYED_TYPES else None
            obj = ExactObject(object_type, 0, len(message), message, key)
            if objects.object_leg(obj, None, message):
                leg_types.add(object_type)
        self.assertEqual(leg_types, set(registry_types()) | set(contract.EYECITE_TYPES) | {"caption"})

    def test_leg_table_over_the_active_extraction_set(self) -> None:
        for case_id, message, obj in _active_labels(self):
            with self.subTest(case=case_id, type=obj.type, start=obj.start):
                typed = (message[obj.start:obj.end],)
                leg: tuple[objects.ObjectSearch, ...]
                match obj.type:
                    case "case_cite":
                        leg = (
                            objects.ObjectSearch("held", "caption", "phrase", typed),
                            objects.ObjectSearch("citing", "cites", "term", typed),
                        )
                    case "statute" | "guideline" | "court_rule" | "regulation" | "appendix_statute" | "habeas_rule" | "scotus_rule":
                        assert obj.key is not None
                        leg = (objects.ObjectSearch("matched", "cites", "term", (obj.key,)),)
                    case "bare_section" | "bare_rule":
                        leg = (objects.ObjectSearch("matched", "text", "phrase", typed),)
                    case "docket" | "caption":
                        leg = (objects.ObjectSearch("matched", "caption", "phrase", typed),)
                    case "state_code":
                        leg = ()
                    case _:
                        self.fail("Missing expected leg for labelled object type.")
                self.assertEqual(objects.object_leg(obj, None, message), leg)

    def test_each_active_caption_label_maps_to_its_typed_name_phrase(self) -> None:
        """Every active caption label maps to its typed name as a caption phrase."""

        captions = [(case_id, message, obj) for case_id, message, obj in _active_labels(self) if obj.type == "caption"]
        self.assertGreater(len(captions), 0)
        for case_id, message, obj in captions:
            with self.subTest(case=case_id, start=obj.start, end=obj.end, pattern_id=obj.pattern_id):
                self.assertEqual(objects.object_leg(obj, None, message), (
                    objects.ObjectSearch("matched", "caption", "phrase", (obj.text,)),
                ))


class CaptionObjects(unittest.TestCase):
    """Verbatim plan names become exact objects in message order."""

    def test_each_occurrence_is_added_and_case_cite_details_survive_renumbering(self) -> None:
        names = ("Moonbell v. Paperwharf", "MOONBELL v.\tPAPERWHARF")
        cites = ("444 U. S. 987", "555 F. 3d 987")  # Fictitious reporter cites.
        indexed = ("444 U.S. 987", "555 F.3d 987")
        message = f"[FICTIONAL TEST ONLY] {names[0]}, {cites[0]} (Nov. 2, 2026); {names[1]}, {cites[1]} (6th Cir. 2025)"
        facts = (
            CaseCiteFacts("scotus", 2026, date(2026, 11, 2), "444", "U.S."),
            CaseCiteFacts("ca6", 2025, None, "555", "F.3d"),
        )
        extracted = tuple(
            objects.TurnObject(index, ExactObject("case_cite", start, start + len(typed), typed), spelling, record)
            for index, (typed, spelling, record) in enumerate(zip(cites, indexed, facts, strict=True))
            for start in (message.index(typed),)
        )
        captions = tuple(
            objects.TurnObject(index, ExactObject(
                "caption", start, start + len(name), name, pattern_id=objects.CAPTION_PATTERN_ID,
            ), None)
            for index, name in zip((0, 2), names, strict=True)
            for start in (message.index(name),)
        )

        first, cite_one, second, cite_two = objects.add_captions(message, names[:1], objects.TurnExtraction(extracted, ()))

        self.assertEqual((first, second), captions)
        self.assertEqual((cite_one, cite_two), (replace(extracted[0], index=1), replace(extracted[1], index=3)))
        self.assertIs(cite_one.case_cite_facts, facts[0])
        self.assertIs(cite_two.case_cite_facts, facts[1])

    def test_absent_name_and_name_overlapping_an_extracted_object_add_nothing(self) -> None:
        typed = "444 U. S. 987"  # Fictitious reporter cite.
        message = f"[FICTIONAL TEST ONLY] {typed}"
        start = message.index(typed)
        extracted = (objects.TurnObject(0, ExactObject("case_cite", start, len(message), typed), None),)
        for name in ("Moonbell", "U. S. 987"):
            with self.subTest(name=name):
                self.assertEqual(objects.add_captions(message, (name,), objects.TurnExtraction(extracted, ())), extracted)

    def test_only_the_occurrence_outside_full_and_short_cite_name_spans_becomes_a_caption(self) -> None:
        name = "Moonbell"
        reporter = "444 U.S. 987"
        full = f"{name} v. Paperwharf, {reporter} (2034)"
        short = f"{name}, 444 U.S. at 990"
        message = f"[FICTIONAL TEST ONLY] {full}. {short}. Compare {name}."
        full_start, short_start = message.index(full), message.index(short)
        cite_start = message.index(reporter)
        cite = objects.TurnObject(0, ExactObject("case_cite", cite_start, cite_start + len(reporter), reporter), None)
        extraction = objects.TurnExtraction(
            (cite,), ((full_start, full_start + len(full)), (short_start, short_start + len(short))),
        )
        free_start = message.rindex(name)
        caption = ExactObject("caption", free_start, free_start + len(name), name, pattern_id=objects.CAPTION_PATTERN_ID)

        self.assertEqual(objects.add_captions(message, (name,), extraction), (cite, objects.TurnObject(1, caption, None)))

    def test_turn_extraction_repr_hides_citation_text_and_indexed_spelling(self) -> None:
        typed = "Fictitious typed citation sentinel"
        indexed = "Fictitious indexed citation sentinel"
        facts = CaseCiteFacts(reporter="Fictitious reporter sentinel")
        cite = objects.TurnObject(0, ExactObject("case_cite", 0, len(typed), typed), indexed, facts)
        extraction = objects.TurnExtraction((cite,), ((0, len(typed)),))

        self.assertFalse(typed in repr(extraction), "The extraction repr exposed the typed citation.")
        self.assertFalse(indexed in repr(extraction), "The extraction repr exposed the indexed citation.")
        self.assertNotIn("case_cite_facts", repr(cite))

    def test_overlapping_names_choose_the_earliest_start_then_the_longest(self) -> None:
        winner = "Copper Bell"
        message = f"[FICTIONAL TEST ONLY] {winner} Foundry"
        start = message.index(winner)
        completed = objects.add_captions(message, ("Bell Foundry", "Copper", winner), objects.TurnExtraction((), ()))
        self.assertEqual(completed, (objects.TurnObject(0, ExactObject(
            "caption", start, start + len(winner), winner, pattern_id=objects.CAPTION_PATTERN_ID,
        ), None),))

    def test_caption_and_leg_reprs_hide_the_typed_name(self) -> None:
        name = "Fictitious Kestrel v. Paperwharf"
        message = f"What about {name}?"
        completed = objects.add_captions(message, (name,), objects.TurnExtraction((), ()))
        obj, = completed
        leg = objects.object_leg(obj.exact, obj.indexed_spelling, message)
        self.assertFalse(name in repr(completed))
        self.assertFalse(name in repr(leg))


class CaseNameObjects(unittest.TestCase):
    """The typed names are guarded by extraction and become matched captions."""

    def test_full_and_short_cite_name_spans_drop_only_their_occurrences(self) -> None:
        name = "Velquill v. Dusklark"
        reporter = "999 Fict. 101"
        full = f"{name}, {reporter} (2034)"
        short = f"{name}, 999 Fict. at 104"
        message = f"review {full}; compare {short}; about {name}."
        full_start, short_start = message.index(full), message.index(short)
        cite_start = message.index(reporter)
        cite = objects.TurnObject(
            0, ExactObject("case_cite", cite_start, cite_start + len(reporter), reporter), None,
        )
        extraction = objects.TurnExtraction(
            (cite,), ((full_start, full_start + len(full)), (short_start, short_start + len(short))),
        )

        kept, = objects.case_names_for_search(message, extraction)
        occurrence, = kept.occurrences
        form, = occurrence.forms
        start = message.rindex(name)
        self.assertEqual((form.start, form.end), (start, start + len(name)))
        self.assertEqual(message[form.start:form.end], name)
        self.assertEqual(objects.case_names_for_search(
            message, replace(extraction, name_spans=(*extraction.name_spans, (start, form.end))),
        ), ())

    def test_a_cite_name_span_overlapping_only_the_longer_form_drops_both_forms(self) -> None:
        opening = "In"
        message = f"{opening} Cloudthistle v. Frostplume held."
        name, = objects.case_names_for_search(message, objects.TurnExtraction((), ()))
        occurrence, = name.occurrences
        longer, shorter = occurrence.forms
        self.assertEqual(longer.start, 0)
        self.assertEqual(shorter.start, len(opening) + 1)
        extraction = objects.TurnExtraction((), ((0, len(opening)),))
        self.assertEqual(objects.case_names_for_search(message, extraction), ())

    def test_an_extracted_object_blocks_the_name_but_a_plan_caption_does_not(self) -> None:
        rule = "Rule 999"
        name = f"Velquill {rule} Board v. Dusklark"
        message = f"review {name}."
        start = message.index(rule)
        extracted = objects.TurnObject(0, ExactObject("bare_rule", start, start + len(rule), rule), None)
        self.assertEqual(objects.case_names_for_search(message, objects.TurnExtraction((extracted,), ())), ())

        captions = objects.add_captions(message, ("Velquill",), objects.TurnExtraction((), ()))
        self.assertEqual(len(captions), 1)
        self.assertEqual(
            objects.case_names_for_search(message, objects.TurnExtraction(captions, ())),
            casenames.read_names(message),
        )
        other = replace(captions[0], exact=replace(captions[0].exact, pattern_id=casenames.CASE_NAME_PATTERN_ID))
        self.assertEqual(objects.case_names_for_search(message, objects.TurnExtraction((other,), ())), ())

    def test_each_standing_form_replaces_overlapping_plan_captions_and_preserves_other_objects(self) -> None:
        name = "Velquill v. Dusklark"
        reporter = "999 Fict. 101"
        lone_name = "Frostplume"
        message = f"In {name} held; see {reporter}. In {name} held; also {lone_name}."
        cite_start = message.index(reporter)
        facts = CaseCiteFacts(reporter="Fict.")
        cite = objects.TurnObject(
            0, ExactObject("case_cite", cite_start, cite_start + len(reporter), reporter), reporter, facts,
        )
        extraction = objects.TurnExtraction((cite,), ())
        planned = objects.add_captions(message, ("Velquill", lone_name), extraction)
        name_read, = objects.case_names_for_search(message, replace(extraction, objects=planned))
        first, second = name_read.occurrences
        _, shorter = first.forms
        _, second_form = second.forms
        case_ids = (101002, 101001)
        completed = objects.add_case_names(message, ((shorter, case_ids), (second_form, case_ids)), planned)

        first_start, second_start = message.index(name), message.rindex(name)
        expected_captions = tuple(
            objects.TurnObject(index, ExactObject(
                "caption", start, start + len(name), name, pattern_id=casenames.CASE_NAME_PATTERN_ID,
            ), None, case_ids=case_ids)
            for index, start in ((0, first_start), (2, second_start))
        )
        self.assertEqual(completed, (expected_captions[0], replace(cite, index=1), expected_captions[1], planned[-1]))
        self.assertIs(completed[1].case_cite_facts, facts)
        for obj in completed:
            self.assertNotIn("case_ids", repr(obj))
            self.assertNotIn(name, repr(obj))

    def test_invalid_standing_span_refuses(self) -> None:
        message = "review Velquill v. Dusklark."
        name, = casenames.read_names(message)
        form, = name.occurrences[0].forms
        with self.assertRaises(TurnFailure) as caught:
            objects.add_case_names(message, ((replace(form, end=len(message) + 1), (101001,)),), ())
        self.assertEqual((caught.exception.state, caught.exception.word), (State.EXTRACTION_FAILED, "extraction"))

    def test_matched_case_leg_has_one_term_per_case_in_ascending_order(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"review {name}."
        start = message.index(name)
        caption = ExactObject("caption", start, start + len(name), name, pattern_id=casenames.CASE_NAME_PATTERN_ID)
        case_ids = (101002, 99999)
        obj = objects.TurnObject(0, caption, None, case_ids=case_ids)
        self.assertEqual(objects.object_leg(obj.exact, obj.indexed_spelling, message, case_ids=obj.case_ids), tuple(
            objects.ObjectSearch("matched", "cluster_id", "term", (str(case_id),)) for case_id in sorted(case_ids)
        ))
        plan_caption = replace(caption, pattern_id=objects.CAPTION_PATTERN_ID)
        planned = objects.TurnObject(0, plan_caption, None)
        self.assertEqual(planned.case_ids, ())
        self.assertEqual(objects.object_leg(planned.exact, planned.indexed_spelling, message, case_ids=planned.case_ids), (
            objects.ObjectSearch("matched", "caption", "phrase", (name,)),
        ))


class Loader(unittest.TestCase):
    def setUp(self) -> None:
        self.caught_warnings = self.enterContext(warnings.catch_warnings(record=True))
        warnings.simplefilter("always")
        for name in objects.CITATION_LOGGERS:
            logger = logging.getLogger(name)
            self.enterContext(patch.object(logger, "handlers", logger.handlers.copy()))
            self.enterContext(patch.object(logger, "propagate", logger.propagate))

    def test_import_error_returns_no_adapter(self) -> None:
        with patch.dict(sys.modules, {"gideon.casecite.adapter": None}):
            self.assertIsNone(objects.load_case_adapter())

    def test_loads_both_entries_and_drops_diagnostics_before_import(self) -> None:
        self.assertEqual(objects.CITATION_LOGGERS, _DROPPED_LOGGERS - {"httpx", "httpcore"})
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        extractor = Mock(return_value=CaseCiteExtraction((), ()))
        finder = Mock(return_value=())
        entries = {"extract_turn_case_cites": extractor, "find_citations": finder}
        fake_module = ModuleType("gideon.casecite.adapter")

        def emit_diagnostics() -> None:
            for name in objects.CITATION_LOGGERS:
                for module in (name, f"{name}.fictional.child"):
                    logging.getLogger(module).error("[FICTIONAL TEST ONLY] citation log")
                    warnings.warn_explicit(
                        "[FICTIONAL TEST ONLY] citation warning", UserWarning,
                        "fictional.py", 1, module=module,
                    )

        def import_entry(name: str) -> Mock:
            if name not in entries:
                raise AttributeError(name)
            emit_diagnostics()
            return entries[name]

        fake_module.__dict__["__getattr__"] = import_entry
        with (
            patch.dict(sys.modules, {"gideon.casecite.adapter": fake_module}),
            patch.object(logging.getLogger(), "handlers", [handler]),
            patch.object(logging, "lastResort", handler),
        ):
            adapter = objects.load_case_adapter()
            assert adapter is not None
            self.assertIs(adapter.extractor, extractor)
            self.assertIs(adapter.finder, finder)
            with patch.object(logging.getLogger(), "handlers", []):
                emit_diagnostics()
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(self.caught_warnings, [])

    @unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
    def test_prepares_the_recorded_answer_with_the_real_finder(self) -> None:
        adapter = objects.load_case_adapter()
        assert adapter is not None
        entries, expected = history_fixture()
        result = asyncio.run(objects.strip_history(entries, adapter.finder))
        self.assertEqual(result.messages[1]["content"], expected)


class FoldingFinder(unittest.TestCase):
    def test_reads_folded_whitespace_and_returns_typed_spans_and_citation_values(self) -> None:
        reporter_cite = "2097 WL 123456"
        folded_id = "Id. at *6"
        folded = f"[FICTIONAL TEST ANSWER] {reporter_cite}, at *5; {folded_id}."
        full = replace(finding_at(folded, reporter_cite, "full", "at *5"), reporter_cite=reporter_cite)
        id_cite = replace(finding_at(folded, folded_id, "id", "at *6"), reporter_cite=reporter_cite)
        typed_id = "Id.\u00a0 at\t*6"

        for typed_reporter in ("2097\u00a0WL 123456", "2097  WL\t123456", "2097\nWL 123456"):
            with self.subTest(typed_reporter=typed_reporter):
                text = f"[FICTIONAL  TEST ANSWER]\t{typed_reporter}, at *5; {typed_id}."
                finder = Mock(return_value=(full, id_cite))
                full_start, id_start = text.index(typed_reporter), text.index(typed_id)

                self.assertEqual(objects.folding_finder(finder)(text), (
                    objects.CitationReading(
                        full_start, full_start + len(typed_reporter),
                        full.form, full.kind, reporter_cite, full.pincite,
                    ),
                    objects.CitationReading(
                        id_start, id_start + len(typed_id),
                        id_cite.form, id_cite.kind, reporter_cite, id_cite.pincite,
                    ),
                ))
                finder.assert_called_once_with(folded)

    def test_drops_findings_outside_the_folded_copy(self) -> None:
        folded = "[FICTIONAL TEST ANSWER] 999 F.3d 246"
        typed = folded.replace(" ", "   ")
        found = finding_at(folded, "999 F.3d 246", "full")
        invalid = (
            replace(found, start=-1),
            replace(found, start=found.end),
            replace(found, end=found.start - 1),
            replace(found, end=len(folded) + 1),
        )
        finder = Mock(return_value=(invalid[0], found, *invalid[1:]))

        self.assertEqual(objects.folding_finder(finder)(typed), (
            objects.CitationReading(typed.index("999"), len(typed), found.form, found.kind, None, None),
        ))
        finder.assert_called_once_with(folded)


class CitationEvidenceRead(unittest.TestCase):
    @staticmethod
    def empty_extractor(_: str) -> CaseCiteExtraction:
        return CaseCiteExtraction((), ())

    def assert_citation_failure(self, failure: TurnFailure, state: State, status: int) -> None:
        self.assertEqual(failure.state, state)
        self.assertEqual(failure.word, "citations")
        self.assertEqual(failure.status, status)
        self.assertEqual(failure.to_body()["error"]["param"], "citations")

    def test_reads_user_messages_and_final_passages_under_the_lock(self) -> None:
        reporter = "999 F.3d 246"
        pin = ", 250–52"
        question = f"Fictitious question about {reporter.replace(' ', '  ')}{pin}."
        folded = f"Fictitious question about {reporter}{pin}."
        history_text = "See Fictitious Lantern at 250. I know River. The wait lasted fourteen days."
        entries = (
            history.HistoryEntry("assistant", "Fictitious assistant reply about Beacon at 250."),
            history.HistoryEntry("user", history_text),
        )
        user_details = read_user_details(question, entries)
        raw_finding = replace(finding_at(folded, reporter, "full"), reporter_cite=reporter)
        lock = Lock()
        base = replace(fictitious_hit(), case_name="Beacon v. Lantern")
        cases = (
            ("United States v. Quay", "999 F.3d 401"),
            ("Beacon v. Gull", "999 F.3d 402"),
            ("River v. Kestrel", "999 F.3d 403"),
            ("In re Osprey", "999 F.3d 404"),
            (base.case_name, "999 F.3d 405"),
            ("Lark v. Glass", base.reporter_cites[0]),
        )
        statute = "18 U.S.C. § 9999(b)"
        docket = "9:98-cv-01234-QZ"
        passage = f"The fictitious register lists {statute} and docket {docket}. " + "; ".join(
            f"{caption},  {cite}" for caption, cite in cases
        ) + "; Id. at 601. The lamp stayed lit for 27 hours."
        folded_passage = " ".join(passage.split())
        hit = replace(base, span=CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        without_span = replace(base, number=hit.number + 1)
        caller = get_ident()

        def find(text: str) -> tuple[FoundCitation, ...]:
            self.assertTrue(lock.locked())
            if text == folded:
                return (raw_finding,)
            if text == folded_passage:
                return (
                    *(finding_at(text, cite, "full") for _, cite in cases),
                    finding_at(text, "Id. at 601", "id"),
                )
            return ()

        def extract_cases(text: str) -> CaseCiteExtraction:
            self.assertTrue(lock.locked())
            indexed = []
            name_spans = []
            for caption, cite in cases:
                assert caption is not None
                name_start = text.index(f"{caption},  {cite}")
                start = name_start + len(caption) + len(",  ")
                end = start + len(cite)
                indexed.append((ExactObject("case_cite", start, end, text[start:end]), cite))
                name_spans.append((name_start, end))
            return CaseCiteExtraction(tuple(indexed), tuple(name_spans))

        raw = Mock(side_effect=find)
        extractor = Mock(side_effect=extract_cases)
        read_source = details.read_source

        def read_values(text: str, excluded: tuple[details.Span, ...] = ()) -> frozenset[details.DetailValue]:
            self.assertTrue(lock.locked())
            self.assertNotEqual(get_ident(), caller)
            return read_source(text, excluded)

        self.assertIsNone(user_details.values)
        with (
            patch.object(objects, "_EXTRACTION_LOCK", lock),
            patch.object(details, "read_source", side_effect=read_values) as sources,
        ):
            evidence = asyncio.run(objects.read_citation_evidence(
                question, entries, user_details, objects.folding_finder(raw), hits=(hit, without_span), extractor=extractor,
            ))

        self.assertEqual(raw.call_args_list, [call(folded), call(history_text), call(folded_passage)])
        extractor.assert_called_once_with(passage)
        source_texts = (passage, question, history_text)
        self.assertCountEqual((read.args[0] for read in sources.call_args_list if read.args[0] in source_texts), source_texts)
        self.assertEqual(evidence.user_forms, frozenset({(reporter.casefold(), pin), "fictitious lantern at 250"}))
        self.assertEqual(evidence.user_details, replace(user_details, values=evidence.detail_evidence.user_values))
        self.assertIs(evidence.user_details.values, evidence.detail_evidence.user_values)
        self.assertEqual(evidence.detail_evidence.passages, {
            hit.number: frozenset({details.NumberValue(Decimal(27), "hour")}),
        })
        self.assertEqual(evidence.detail_evidence.user_values, frozenset({details.NumberValue(Decimal(14), "day")}))
        self.assertEqual(evidence.passages[hit.number].objects, {("statute", "/us/usc/t18/s9999"), ("docket", docket.casefold())})
        self.assertEqual(evidence.passages[hit.number].text, " ".join(passage.casefold().split()))
        self.assertEqual(evidence.nested_cases, (
            freeform.NestedCase("united states v. quay", "quay"),
            freeform.NestedCase("beacon v. gull", None),
            freeform.NestedCase("river v. kestrel", None),
            freeform.NestedCase("in re osprey", None),
        ))
        for value in (evidence, evidence.passages, evidence.nested_cases):
            for private in (statute.casefold(), docket.casefold(), "united states v. quay", "kestrel"):
                self.assertNotIn(private, repr(value))
        self.assertFalse(lock.locked())

    def test_missing_finder_or_extractor_refuses_at_citations(self) -> None:
        question = "Fictitious citation evidence question."
        for finder, extractor in ((None, self.empty_extractor), (Mock(return_value=()), None)):
            with self.assertRaises(TurnFailure) as raised:
                asyncio.run(objects.read_citation_evidence(question, (), read_user_details(question), finder,
                                                           hits=(), extractor=extractor))
            self.assert_citation_failure(raised.exception, State.EXTRACTION_UNAVAILABLE, 503)

    def test_lock_wait_counts_toward_the_citation_deadline(self) -> None:
        lock = Lock()
        question = "Fictitious lock-wait question."
        finder = Mock(return_value=())
        with (
            lock,
            patch.object(objects, "_EXTRACTION_LOCK", lock),
            patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0.05),
            self.assertRaises(TurnFailure) as raised,
        ):
            asyncio.run(objects.read_citation_evidence(question, (), read_user_details(question), finder,
                                                       hits=(), extractor=self.empty_extractor))

        self.assert_citation_failure(raised.exception, State.RETRIEVAL_TIMEOUT, 504)
        finder.assert_not_called()

    def test_expiry_between_items_stops_before_the_next_read_or_build(self) -> None:
        texts = ("Fictitious current question.", "Fictitious earlier user message.", "Fictitious last user message.")
        passages = ("Fictitious first passage.", "Fictitious second passage.")
        base = fictitious_hit()
        hits = tuple(replace(
            base, number=index, span=CanonicalSpan(base.chunk_id, base.doc_id, 0, len(text), text),
        ) for index, text in enumerate(passages, 1))
        entries = tuple(history.HistoryEntry("user", text) for text in texts[1:])
        details = read_user_details(texts[0], entries)
        lock = Lock()
        steps = (
            *(("finder", text) for text in texts),
            *((stage, text) for text in passages for stage in ("extractor", "finder")),
        )
        for last, expiry in enumerate(steps):
            with self.subTest(expiry=expiry):
                clock = Mock(return_value=0.0)
                reads = Mock()

                def mark_read(
                    stage: str, text: str, *, record: Mock = reads, expires_at: tuple[str, str] = expiry,
                    worker_clock: Mock = clock,
                ) -> object:
                    self.assertTrue(lock.locked())
                    record(stage, text)
                    if (stage, text) == expires_at:
                        worker_clock.return_value = objects.EXTRACTION_TIMEOUT_SECONDS
                    return DEFAULT

                finder = Mock(side_effect=partial(mark_read, "finder"), return_value=())
                extractor = Mock(side_effect=partial(mark_read, "extractor"), return_value=CaseCiteExtraction((), ()))
                with (
                    patch.object(objects, "monotonic", clock),
                    patch.object(objects, "_EXTRACTION_LOCK", lock),
                    patch.object(freeform, "build_citation_evidence") as build,
                    self.assertRaises(TurnFailure) as raised,
                ):
                    asyncio.run(objects.read_citation_evidence(
                        texts[0], entries, details, finder, hits=hits, extractor=extractor,
                    ))

                self.assert_citation_failure(raised.exception, State.RETRIEVAL_TIMEOUT, 504)
                self.assertEqual(reads.call_args_list, [call(stage, text) for stage, text in steps[:last + 1]])
                build.assert_not_called()
                self.assertFalse(lock.locked())

    def test_citation_read_errors_refuse_without_retaining_citation_text(self) -> None:
        question = "Fictitious citation sentinel 999 F.3d 246."
        passage = "Fictitious passage citation sentinel Id. at 601."
        base = fictitious_hit()
        hit = replace(base, span=CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        details = read_user_details(question)
        for failing in ("question finder", "passage finder", "extractor", "detail builder"):
            with self.subTest(failing=failing):
                failing_step = Mock(side_effect=ValueError(passage))
                finder = Mock(side_effect=(
                    ValueError(question) if failing == "question finder" else (),
                    ValueError(passage) if failing == "passage finder" else (),
                ))
                extractor = failing_step if failing == "extractor" else self.empty_extractor
                builder = failing_step if failing == "detail builder" else freeform.build_detail_evidence
                with (
                    patch.object(freeform, "build_detail_evidence", builder),
                    self.assertRaises(TurnFailure) as raised,
                ):
                    asyncio.run(objects.read_citation_evidence(question, (), details, finder,
                                                               hits=(hit,), extractor=extractor))

                failure = raised.exception
                self.assert_citation_failure(failure, State.EXTRACTION_FAILED, 500)
                self.assertIsNone(failure.__context__)
                self.assertIsNone(failure.__cause__)
                for private in (question, passage):
                    self.assertNotIn(private, repr(failure.to_body()))
                    self.assertNotIn(private, "".join(traceback.format_exception(failure)))


class Extraction(unittest.TestCase):
    def test_grammar_wins_the_overlap_and_objects_keep_message_order(self) -> None:
        typed = "444 U. S. 987"
        message = f"[FICTIONAL TEST ONLY] {typed} (Nov. 2, 2026); 18 U.S.C. § 9999"
        (statute,) = extract(message)
        overlap = ExactObject("case_cite", statute.start, statute.end, statute.text)
        start = message.index(typed)
        cite = ExactObject("case_cite", start, start + len(typed), typed)
        indexed = "444 U.S. 987"
        facts = CaseCiteFacts("scotus", 2026, date(2026, 11, 2), "444", "U.S.")

        extracted = asyncio.run(objects.extract_objects(
            message, lambda _: CaseCiteExtraction(
                ((overlap, None), (cite, indexed)), (), {overlap: CaseCiteFacts(), cite: facts},
            ),
        ))

        self.assertEqual(extracted.objects, (
            objects.TurnObject(0, cite, indexed, facts),
            objects.TurnObject(1, statute, None),
        ))
        self.assertIs(extracted.objects[0].case_cite_facts, facts)

    def test_contract_violation_is_refused(self) -> None:
        message = "[FICTIONAL TEST ONLY]"
        invalid = ExactObject("case_cite", 0, len(message), "fictional wrong span")
        with self.assertRaises(TurnFailure) as raised:
            asyncio.run(objects.extract_objects(message, lambda _: CaseCiteExtraction(((invalid, None),), ())))
        self.assertEqual(raised.exception.state, State.EXTRACTION_FAILED)
        self.assertEqual(raised.exception.word, "extraction")
        self.assertEqual(raised.exception.status, 500)

    def test_timeout_during_adapter_call(self) -> None:
        started = Event()
        finish = Event()

        def adapter(_: str) -> CaseCiteExtraction:
            started.set()
            finish.wait(3)
            return CaseCiteExtraction((), ())

        async def run() -> None:
            try:
                with self.assertRaises(TurnFailure) as raised:
                    await objects.extract_objects("[FICTIONAL TEST ONLY]", adapter)
                self.assertEqual(raised.exception.state, State.RETRIEVAL_TIMEOUT)
                self.assertEqual(raised.exception.word, "extraction")
            finally:
                finish.set()

        with patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0.25):
            asyncio.run(run())
        self.assertTrue(started.is_set())

    def test_expired_lock_waiter_never_invokes_adapter(self) -> None:
        lock = Lock()
        waiting = Event()
        adapter = Mock(return_value=CaseCiteExtraction((), ()))
        observed_lock = Mock(wraps=lock)

        def acquire(*, timeout: float) -> bool:
            waiting.set()
            return lock.acquire(timeout=timeout)

        observed_lock.acquire.side_effect = acquire

        async def run() -> None:
            with lock, self.assertRaises(TurnFailure) as raised:
                await objects.extract_objects("[FICTIONAL TEST ONLY]", adapter)
            self.assertEqual(raised.exception.state, State.RETRIEVAL_TIMEOUT)
            self.assertEqual(raised.exception.word, "extraction")

        with (
            patch.object(objects, "_EXTRACTION_LOCK", observed_lock),
            patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0.25),
        ):
            asyncio.run(run())
        self.assertTrue(waiting.is_set())
        adapter.assert_not_called()
        self.assertFalse(lock.locked())


class HistoryStrip(unittest.TestCase):
    def assert_history_failure(self, failure: TurnFailure, state: State, status: int) -> None:
        self.assertEqual((failure.state, failure.word, failure.status), (state, "history", status))

    def test_prepares_each_assistant_answer_once_in_entry_order(self) -> None:
        entries, expected = history_fixture()
        user, assistant, follow_up = entries
        last = history.HistoryEntry("assistant", "The fictitious opinion cites Tern, No. 99-100 [1].")
        findings = fixture_findings(assistant.text)
        finder = Mock(side_effect=(findings, ()))
        with patch.object(history, "counted_name_only", wraps=history.counted_name_only) as strip:
            result = asyncio.run(objects.strip_history((*entries, last), finder))

        self.assertEqual(finder.call_args_list, [call(assistant.text), call(last.text)])
        self.assertEqual(strip.call_args_list, [call(assistant.text, findings), call(last.text, ())])
        self.assertEqual(result.messages, [
            {"role": "user", "content": user.text},
            {"role": "assistant", "content": expected},
            {"role": "user", "content": follow_up.text},
            {"role": "assistant", "content": "The fictitious opinion cites Tern."},
        ])
        self.assertEqual(result.citations_removed, sum(finding.kind == "case" for finding in findings) + 1)
        for message in result.messages:
            self.assertNotIn(message["content"], repr(result))

    def test_user_only_history_uses_no_finder_or_lock(self) -> None:
        entries = (history.HistoryEntry("user", "Fictitious first user text."), history.HistoryEntry("user", ""))
        finder = Mock()
        with patch.object(objects, "_EXTRACTION_LOCK") as lock:
            result = asyncio.run(objects.strip_history(entries, finder))
            self.assertEqual(result.messages, [{"role": entry.role, "content": entry.text} for entry in entries])
            self.assertEqual(result.citations_removed, 0)
            self.assertEqual(asyncio.run(objects.strip_history((), None)), objects.StrippedHistory([], 0))
        self.assertEqual(lock.mock_calls, [])
        finder.assert_not_called()

    def test_missing_finder_refuses_assistant_history(self) -> None:
        entries = (history.HistoryEntry("assistant", "Fictitious earlier answer."),)
        with self.assertRaises(TurnFailure) as raised:
            asyncio.run(objects.strip_history(entries, None))
        self.assert_history_failure(raised.exception, State.EXTRACTION_UNAVAILABLE, 503)

    def test_finder_strip_and_assembly_failures_hide_answer_text(self) -> None:
        text = "Fictitious private earlier answer."
        entries = (history.HistoryEntry("assistant", text),)
        for stage in ("finder", "strip", "assembly"):
            with (
                self.subTest(stage=stage),
                patch.object(history, "counted_name_only", wraps=history.counted_name_only) as strip,
                patch.object(history, "assemble_prior_turn_messages", wraps=history.assemble_prior_turn_messages) as assemble,
            ):
                finder = Mock(return_value=())
                {"finder": finder, "strip": strip, "assembly": assemble}[stage].side_effect = ValueError(text)
                with self.assertRaises(TurnFailure) as raised:
                    asyncio.run(objects.strip_history(entries, finder))
                failure = raised.exception
                self.assert_history_failure(failure, State.EXTRACTION_FAILED, 500)
                self.assertIsNone(failure.__cause__)
                self.assertIsNone(failure.__context__)
                self.assertNotIn(text, repr(failure))
                self.assertNotIn(text, repr(failure.to_body()))
                self.assertNotIn(text, "".join(traceback.format_exception(failure)))

    def test_user_only_history_applies_the_assembly_form_check(self) -> None:
        entries = (history.HistoryEntry("user", "Fictitious earlier question."),)
        with (
            patch.object(history, "RESEARCH_CONFIG", {**history.RESEARCH_CONFIG, "history_form": "fixture form"}),
            self.assertRaises(TurnFailure) as raised,
        ):
            asyncio.run(objects.strip_history(entries, None))
        self.assert_history_failure(raised.exception, State.EXTRACTION_FAILED, 500)

    def test_lock_wait_counts_toward_history_deadline_while_extract_objects_holds_lock(self) -> None:
        entries = (history.HistoryEntry("assistant", "Fictitious earlier answer."),)
        finder = Mock(return_value=())
        lock = Lock()
        extracting = Event()
        release_extractor = Event()

        def extractor(_: str) -> CaseCiteExtraction:
            extracting.set()
            release_extractor.wait(3)
            return CaseCiteExtraction((), ())

        async def run() -> None:
            extraction = asyncio.create_task(objects.extract_objects("Fictitious current question.", extractor))
            try:
                self.assertTrue(await asyncio.to_thread(extracting.wait, 2))
                with patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0.25), self.assertRaises(TurnFailure) as raised:
                    await objects.strip_history(entries, finder)
                self.assert_history_failure(raised.exception, State.RETRIEVAL_TIMEOUT, 504)
                self.assertTrue(lock.locked())
                finder.assert_not_called()
            finally:
                release_extractor.set()
                await extraction

        with patch.object(objects, "_EXTRACTION_LOCK", lock):
            asyncio.run(run())
        self.assertFalse(lock.locked())
        finder.assert_not_called()

    def test_expiry_during_a_finder_call_leaves_that_answer_unstripped_and_holds_the_lock(self) -> None:
        texts = ("Fictitious first answer.", "Fictitious last answer.")
        entries = tuple(history.HistoryEntry("assistant", text) for text in texts)

        def check_expiry(blocked_index: int) -> None:
            lock = Lock()
            finding = Event()
            release_finder = Event()

            def find(text: str) -> tuple[history.CitationFinding, ...]:
                if text == texts[blocked_index]:
                    finding.set()
                    release_finder.wait(3)
                return ()

            finder = Mock(side_effect=find)

            async def run() -> None:
                try:
                    with self.assertRaises(TurnFailure) as raised:
                        await objects.strip_history(entries, finder)
                    self.assert_history_failure(raised.exception, State.RETRIEVAL_TIMEOUT, 504)
                    self.assertTrue(finding.is_set())
                    self.assertTrue(lock.locked())
                finally:
                    release_finder.set()

            with (
                patch.object(objects, "_EXTRACTION_LOCK", lock),
                patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0.25),
                patch.object(history, "counted_name_only", wraps=history.counted_name_only) as strip,
                patch.object(history, "assemble_prior_turn_messages", wraps=history.assemble_prior_turn_messages) as assemble,
            ):
                asyncio.run(run())
                self.assertFalse(lock.locked())
                self.assertEqual(finder.call_args_list, [call(text) for text in texts[:blocked_index + 1]])
                self.assertEqual(strip.call_args_list, [call(text, ()) for text in texts[:blocked_index]])
                assemble.assert_not_called()

        for blocked_index in range(len(entries)):
            with self.subTest(blocked_index=blocked_index):
                check_expiry(blocked_index)
