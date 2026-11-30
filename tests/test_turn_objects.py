"""The turn's exact-object extraction and lexical leg table."""

import asyncio
import io
import logging
import sys
import traceback
import unittest
import warnings
from collections.abc import Iterator
from threading import Event, Lock
from types import ModuleType
from typing import cast
from unittest.mock import Mock, call, patch

from test_extraction_set import _available_case_files
from test_turn_history import EYECITE_AVAILABLE, fixture_findings, history_fixture

from gideon.casecite.found import CaseCiteExtraction
from gideon.extraction import OBJECT_TYPES, ExactObject, contract, extract
from gideon.extraction.grammar import registry_types
from gideon.extraction.scoring import active_cases
from gideon.turn import history, objects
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

    def test_each_occurrence_is_added_and_case_cite_spellings_survive_renumbering(self) -> None:
        names = ("Moonbell v. Paperwharf", "MOONBELL v.\tPAPERWHARF")
        cites = ("444 U. S. 987", "555 F. 3d 987")  # Fictitious reporter cites.
        indexed = ("444 U.S. 987", "555 F.3d 987")
        message = f"[FICTIONAL TEST ONLY] {names[0]}, {cites[0]}; {names[1]}, {cites[1]}"
        extracted = tuple(
            objects.TurnObject(index, ExactObject("case_cite", start, start + len(typed), typed), spelling)
            for index, (typed, spelling) in enumerate(zip(cites, indexed, strict=True))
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
        self.assertEqual((cite_one, cite_two), (
            objects.TurnObject(1, extracted[0].exact, indexed[0]),
            objects.TurnObject(3, extracted[1].exact, indexed[1]),
        ))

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
        cite = objects.TurnObject(0, ExactObject("case_cite", 0, len(typed), typed), indexed)
        extraction = objects.TurnExtraction((cite,), ((0, len(typed)),))

        self.assertFalse(typed in repr(extraction), "The extraction repr exposed the typed citation.")
        self.assertFalse(indexed in repr(extraction), "The extraction repr exposed the indexed citation.")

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


class Extraction(unittest.TestCase):
    def test_grammar_wins_the_overlap_and_objects_keep_message_order(self) -> None:
        typed = "444 U. S. 987"
        message = f"[FICTIONAL TEST ONLY] {typed}; 18 U.S.C. § 9999"
        (statute,) = extract(message)
        overlap = ExactObject("case_cite", statute.start, statute.end, statute.text)
        start = message.index(typed)
        cite = ExactObject("case_cite", start, start + len(typed), typed)
        indexed = "444 U.S. 987"

        extracted = asyncio.run(objects.extract_objects(
            message, lambda _: CaseCiteExtraction(((overlap, None), (cite, indexed)), ()),
        ))

        self.assertEqual(extracted.objects, (
            objects.TurnObject(0, cite, indexed),
            objects.TurnObject(1, statute, None),
        ))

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
