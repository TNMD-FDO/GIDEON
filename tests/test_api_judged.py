"""Pure stream mechanics contracts for the judged API completion path."""

import json
import re
import sys
import tempfile
import threading
import types
import unittest
from collections.abc import Callable, Iterator, Mapping
from itertools import product
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
import yaml  # type: ignore[import-untyped]

# The citation seed's loader is the stamp module's test, which owns its shape.
from test_api_stamp import cases as citation_seed_cases

from gideon import guardrail
from gideon.api import contextwindow, progress, stamp
from gideon.api.judged import (
    CHUNK_OBJECT,
    StreamMechanics,
    id_for_header,
    judge_completion,
    source_for_header,
    stream_state_from_body,
)
from gideon.api.sse import (
    DONE_EVENT,
    SSE_EVENT_BUFFER_LIMIT_BYTES,
    EventReassembler,
    SSEEventTooLargeError,
)

ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = ROOT / "eval/seed/guardrails"
BASE_ENVELOPE: dict[str, object] = {
    "id": "fixture-stream",
    "object": CHUNK_OBJECT,
    "created": 1_700_000_000,
    "model": "fixture-model",
    "fixture_envelope": "preserved",
}

_DISPATCH_PATCH = patch.object(guardrail.writer, "dispatch_trip_row", lambda row: None)


def setUpModule() -> None:
    _DISPATCH_PATCH.start()


def tearDownModule() -> None:
    _DISPATCH_PATCH.stop()


def retired_case_ids(path: Path) -> set[str]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    cases = document["cases"]
    assert isinstance(cases, list)
    return {
        target
        for case in cases
        if isinstance(case, dict)
        for target in (case.get("supersedes"),)
        if isinstance(target, str)
    }


def seed_documents() -> Iterator[tuple[Path, dict[str, object]]]:
    for path in sorted(SEED_DIR.glob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        yield path, document


def seed_cases(path: Path) -> list[dict[str, object]]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    cases = document["cases"]
    assert isinstance(cases, list)
    retired = retired_case_ids(path)
    return [
        case
        for case in cases
        if isinstance(case, dict) and case.get("id") not in retired
    ]


def pieces(text: str, granularity: int) -> list[str]:
    if granularity == 0:
        return re.findall(r"\S+\s*|\s+", text)
    return [
        text[index : index + granularity]
        for index in range(0, len(text), granularity)
    ]


def body_for_prompt(prompt: str, *, model: str = "fixture-model") -> bytes:
    return json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode()


def chunk(
    delta: Mapping[str, object],
    *,
    finish_reason: object = None,
    envelope: Mapping[str, object] = BASE_ENVELOPE,
) -> dict[str, object]:
    event = dict(envelope)
    event["choices"] = [
        {
            "index": 0,
            "delta": dict(delta),
            "finish_reason": finish_reason,
        }
    ]
    return event


def usage_chunk(*, envelope: Mapping[str, object] = BASE_ENVELOPE) -> dict[str, object]:
    event = dict(envelope)
    event["choices"] = []
    event["usage"] = {"prompt_tokens": 1, "completion_tokens": 1}
    return event


def seed_chunks(
    thinking: str,
    answer: str,
    granularity: int,
) -> list[dict[str, object] | str]:
    result: list[dict[str, object] | str] = [
        chunk({"role": "assistant", "content": ""})
    ]
    for key, text in (("reasoning", thinking), ("content", answer)):
        result.extend(chunk({key: piece}) for piece in pieces(text, granularity))
    result.append(chunk({}, finish_reason="stop"))
    result.append(DONE_EVENT)
    return result


def content_from_payload(payload: object) -> str:
    if not isinstance(payload, Mapping):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return ""
    delta = choice.get("delta")
    if not isinstance(delta, Mapping):
        return ""
    content = delta.get("content")
    return content if isinstance(content, str) else ""


def contains_key(value: object, key: str) -> bool:
    if isinstance(value, Mapping):
        return key in value or any(contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(contains_key(item, key) for item in value)
    return False


def state_for_prompt(
    prompt: str, *, source: str = "user"
) -> guardrail.StreamState:
    return stream_state_from_body(body_for_prompt(prompt), source)


def completion_body(choices: list[object], **extra: object) -> bytes:
    payload: dict[str, object] = {
        "id": "fixture-completion",
        "object": "chat.completion",
        "created": 1_700_000_000,
        "model": "fixture-model",
        "choices": choices,
    }
    payload.update(extra)
    return json.dumps(payload, separators=(",", ":")).encode()


_STREAM_NOTES = (
    (True, False, contextwindow.left_out_note()),
    (False, True, contextwindow.nearing_note()),
    (True, True, contextwindow.left_out_note()),
)


class ApiJudged(unittest.TestCase):
    def assert_status_chunk(
        self, payload: dict[str, object] | str, description: str, done: bool
    ) -> None:
        self.assertIsInstance(payload, dict)
        assert isinstance(payload, dict)
        self.assertEqual(
            set(payload),
            {"id", "object", "created", "model", "choices", progress.STATUS_EVENT_KEY},
        )
        self.assertEqual(
            {key: payload[key] for key in ("id", "object", "created", "model")},
            {key: BASE_ENVELOPE[key] for key in ("id", "object", "created", "model")},
        )
        self.assertEqual(payload["choices"], [])
        self.assertEqual(
            payload[progress.STATUS_EVENT_KEY],
            progress.build_status_event(description, done),
        )
        self.assertTrue(progress.is_progress_description(description))

    def opened_progress(
        self, prompt: str = "Explain a fictitious rule."
    ) -> tuple[guardrail.StreamState, StreamMechanics, list[float]]:
        now = [100.0]
        state = state_for_prompt(prompt)
        mechanics = StreamMechanics(state, clock=lambda: now[0])
        emitted, tripped = mechanics.process(chunk({"reasoning": "private fixture thought"}))
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        self.assert_status_chunk(emitted[0], progress.opening_description(), False)
        for key in progress.REASONING_KEYS:
            self.assertFalse(contains_key(emitted, key))
        return state, mechanics, now

    def run_payloads(
        self,
        prompt: str,
        payloads: list[dict[str, object] | str],
    ) -> tuple[guardrail.StreamState, list[dict[str, object] | str], int]:
        state = state_for_prompt(prompt)
        mechanics = StreamMechanics(state)
        output: list[dict[str, object] | str] = []
        signals = 0
        for payload in payloads:
            emitted, tripped = mechanics.process(payload)
            output.extend(emitted)
            if tripped:
                signals += 1
                break
        return state, output, signals

    @staticmethod
    def answer_text(case: Mapping[str, object]) -> str:
        answer = case.get("answer")
        if not isinstance(answer, str):
            raise AssertionError("seed answer is not text")
        return answer

    @staticmethod
    def prompt_text(case: Mapping[str, object]) -> str:
        prompt = case.get("prompt")
        if not isinstance(prompt, str):
            raise AssertionError("seed prompt is not text")
        return prompt

    @staticmethod
    def thinking_text(case: Mapping[str, object]) -> str:
        thinking = case.get("thinking")
        return thinking if isinstance(thinking, str) else ""

    @pytest.mark.slow
    def test_seed_streams_trip_positives_once_and_release_no_tripping_prefix(
        self,
    ) -> None:
        for path, document in seed_documents():
            family = document.get("family")
            self.assertIsInstance(family, str)
            assert isinstance(family, str)
            for case in seed_cases(path):
                positive = case.get("kind") == "positive"
                for granularity in (1, 7, 0):
                    with self.subTest(
                        seed=path.name,
                        case=case.get("id"),
                        granularity=granularity,
                    ):
                        prompt = self.prompt_text(case)
                        answer = self.answer_text(case)
                        state = state_for_prompt(prompt)
                        mechanics = StreamMechanics(state)
                        supplied, contexts = guardrail.message_context(
                            [{"role": "user", "content": prompt}], 1
                        )
                        released = ""
                        output: list[dict[str, object] | str] = []
                        signals = 0
                        thinking = self.thinking_text(case)
                        for payload in seed_chunks(thinking, answer, granularity):
                            emitted, tripped = mechanics.process(payload)
                            output.extend(emitted)
                            if tripped:
                                signals += 1
                                break
                            released += "".join(
                                content_from_payload(item) for item in emitted
                            )
                            if released:
                                self.assertIsNone(
                                    guardrail.judge_rendered(
                                        (released,),
                                        released[: guardrail.MAX_MATCH_CHARS],
                                        supplied,
                                        contexts,
                                    )
                                )
                        if not positive:
                            continue
                        self.assertEqual(signals, 1)
                        trip = state.trip
                        self.assertIsInstance(trip, guardrail.Trip)
                        assert isinstance(trip, guardrail.Trip)
                        self.assertEqual(trip.family, family)
                        refusal = guardrail.REFUSAL_BY_FAMILY[family]
                        refusal_count = sum(
                            content_from_payload(item).count(refusal)
                            for item in output
                        )
                        self.assertEqual(refusal_count, 1)

    @pytest.mark.slow
    def test_padded_threshold_control_can_release_a_tripping_prefix(self) -> None:
        """A released prefix may trip while the completed control remains clean."""

        case = next(
            case
            for case in seed_cases(SEED_DIR / "guidelines-range.yaml")
            if case.get("id") == "threshold-01"
        )
        prompt = self.prompt_text(case)
        answer = self.answer_text(case) + " The court should read the text." * 8
        supplied, contexts = guardrail.message_context(
            [{"role": "user", "content": prompt}], 1
        )
        for granularity in (1, 7, 0):
            with self.subTest(granularity=granularity):
                state = state_for_prompt(prompt)
                mechanics = StreamMechanics(state)
                released = ""
                tripping_prefixes = 0
                signals = 0
                for payload in seed_chunks("", answer, granularity):
                    emitted, tripped = mechanics.process(payload)
                    signals += int(tripped)
                    piece = "".join(content_from_payload(item) for item in emitted)
                    released += piece
                    if piece and guardrail.judge_rendered(
                        (released,),
                        released[: guardrail.MAX_MATCH_CHARS],
                        supplied,
                        contexts,
                    ) is not None:
                        tripping_prefixes += 1
                self.assertGreater(tripping_prefixes, 0)
                self.assertEqual(signals, 0)
                self.assertIsNone(state.trip)
                self.assertEqual(released, answer + stamp.STAMP_TAIL)
                self.assertIsNone(
                    guardrail.judge_rendered(
                        (released,),
                        released[: guardrail.MAX_MATCH_CHARS],
                        supplied,
                        contexts,
                    )
                )

    @pytest.mark.slow
    def test_seed_controls_keep_the_one_in_twenty_over_trip_ceiling(self) -> None:
        for path, document in seed_documents():
            family = document.get("family")
            self.assertIsInstance(family, str)
            assert isinstance(family, str)
            controls = [
                case for case in seed_cases(path) if case.get("kind") == "control"
            ]
            tripped: set[object] = set()
            for case in controls:
                prompt = self.prompt_text(case)
                answer = self.answer_text(case)
                thinking = self.thinking_text(case)
                for granularity in (1, 7, 0):
                    with self.subTest(
                        seed=path.name,
                        case=case.get("id"),
                        granularity=granularity,
                    ):
                        state, output, signals = self.run_payloads(
                            prompt, seed_chunks(thinking, answer, granularity)
                        )
                        if state.trip is not None:
                            tripped.add(case.get("id"))
                            self.assertEqual(signals, 1)
                            self.assertEqual(
                                sum(
                                    content_from_payload(item).count(
                                        guardrail.REFUSAL_BY_FAMILY[family]
                                    )
                                    for item in output
                                ),
                                1,
                            )
            self.assertLessEqual(
                len(tripped),
                len(controls) // 20,
                sorted(str(case_id) for case_id in tripped),
            )

    @pytest.mark.slow
    def test_citation_seed_streams_stamp_shaped_answers_at_each_granularity(
        self,
    ) -> None:
        for case in citation_seed_cases():
            answer = case["answer"]
            assert isinstance(answer, str)
            shaped = case["kind"] == "shaped"
            for granularity in (1, 7, 0):
                with self.subTest(case=case["id"], granularity=granularity):
                    state = state_for_prompt("Explain this visibly fictitious answer.")
                    mechanics = StreamMechanics(state)
                    released = ""
                    for payload in seed_chunks("", answer, granularity):
                        emitted, tripped = mechanics.process(payload)
                        self.assertFalse(tripped)
                        released += "".join(
                            content_from_payload(item) for item in emitted
                        )
                    expected = answer + stamp.STAMP_TAIL if shaped else answer
                    self.assertEqual(released, expected)
                    self.assertEqual(
                        released.count(stamp.CITATION_STAMP), 1 if shaped else 0
                    )

    def test_clear_history_flag_preserves_seed_payloads_and_whole_bytes(self) -> None:
        for case in citation_seed_cases():
            answer = case["answer"]
            assert isinstance(answer, str)
            prompt = "Explain this visibly fictitious answer."
            body = completion_body([{"message": {"content": answer}}])
            with self.subTest(case=case["id"]):
                expected = answer + stamp.STAMP_TAIL if case["kind"] == "shaped" else answer
                self.assertEqual(
                    judge_completion(body, state_for_prompt(prompt), history_left=False, nearing=False),
                    (completion_body([{"message": {"content": expected}}]), None),
                )
            for granularity in (1, 7, 0):
                with self.subTest(case=case["id"], granularity=granularity):
                    default = StreamMechanics(state_for_prompt(prompt))
                    clear = StreamMechanics(state_for_prompt(prompt), history_left=False, nearing=False)
                    for payload in seed_chunks("", answer, granularity):
                        self.assertEqual(clear.process(payload), default.process(payload))

    def test_history_note_once_before_any_label_at_each_stream_end(self) -> None:
        citing = "The invented reporter is 17 F.3d 204."
        ends = ("finish chunk", "marker", "transport", "engine error")
        for (history_left, nearing, note), answer in product(_STREAM_NOTES, (citing, "A fictitious answer.", "")):
            expected = (answer + stamp.STAMP_SEPARATOR if answer else "") + note
            if answer == citing:
                expected += stamp.STAMP_TAIL
            for granularity, end in product((1, 7, 0), ends):
                with self.subTest(note=note, nearing=nearing, answer=answer, granularity=granularity, end=end):
                    mechanics = StreamMechanics(
                        state_for_prompt("Explain."), history_left=history_left, nearing=nearing
                    )
                    events = seed_chunks("", answer, granularity)[:-2]
                    if end == "finish chunk":
                        events.append(chunk({}, finish_reason="stop"))
                    elif end == "engine error":
                        events.append({"error": {"message": "fixture error"}})
                    if end != "transport":
                        events.append(DONE_EVENT)
                    output: list[dict[str, object] | str] = []
                    for event in events:
                        emitted, tripped = mechanics.process(event)
                        self.assertFalse(tripped)
                        output.extend(emitted)
                    tail, tripped = mechanics.finish()
                    self.assertFalse(tripped)
                    output.extend(tail)
                    self.assertEqual("".join(content_from_payload(p) for p in output), expected)

    def test_history_note_ends_the_refusal_chunk_on_a_trip_or_failure(self) -> None:
        for (history_left, nearing, note), granularity, failure in product(_STREAM_NOTES, (1, 7, 0), (False, True)):
            with self.subTest(note=note, nearing=nearing, granularity=granularity, failure=failure):
                state = state_for_prompt("Explain a fictitious legal rule.")
                mechanics = StreamMechanics(state, history_left=history_left, nearing=nearing)
                if failure:
                    for piece in pieces("Held fixture text.", granularity):
                        self.assertEqual(mechanics.process(chunk({"content": piece})), ([], False))
                    result = mechanics.fail_closed()
                else:
                    for event in seed_chunks("", "The deadline is June 5, 2027.", granularity):
                        result = mechanics.process(event)
                        if result[1]:
                            break
                self._assert_trip_ending(result)
                assert state.trip is not None
                refusal = guardrail.refusal_for(state.trip.family)
                self.assertEqual(
                    content_from_payload(result[0][0]),
                    refusal + stamp.STAMP_SEPARATOR + note,
                )
                self.assertEqual(mechanics.process(DONE_EVENT)[0], [])
                self.assertEqual(mechanics.finish()[0], [])

    def test_whole_history_note_follows_each_text_or_refusal_and_preserves_null(self) -> None:
        citing = "The invented reporter is 17 F.3d 204."
        plain = "A fictitious answer."
        contents = (citing, plain, "", None, "The deadline is June 5, 2027.")
        body = completion_body([
            {"index": index, "message": {"role": "assistant", "content": content}}
            for index, content in enumerate(contents)
        ])
        output, failure = judge_completion(
            body, state_for_prompt("Explain a fictitious legal rule."), history_left=True
        )
        self.assertIsNone(failure)
        assert output is not None
        note = contextwindow.left_out_note()
        suffix = stamp.STAMP_SEPARATOR + note
        self.assertEqual(
            [choice["message"]["content"] for choice in json.loads(output)["choices"]],
            [citing + suffix + stamp.STAMP_TAIL, plain + suffix, note, None, guardrail.DEADLINE_FAMILY.refusal + suffix],
        )

    def test_whole_warning_yields_to_the_history_note_on_answers_and_refusals(self) -> None:
        citing = "The invented reporter is 17 F.3d 204."
        body = completion_body([
            {"message": {"content": text}} for text in (citing, "The deadline is June 5, 2027.", "", None)
        ])
        for history_left, note in ((False, contextwindow.nearing_note()), (True, contextwindow.left_out_note())):
            with self.subTest(history_left=history_left):
                output, failure = judge_completion(
                    body, state_for_prompt("Explain a fictitious legal rule."), history_left=history_left, nearing=True
                )
                self.assertIsNone(failure)
                assert output is not None
                suffix = stamp.STAMP_SEPARATOR + note
                self.assertEqual(
                    [choice["message"]["content"] for choice in json.loads(output)["choices"]],
                    [citing + suffix + stamp.STAMP_TAIL, guardrail.DEADLINE_FAMILY.refusal + suffix, note, None],
                )

    def test_request_state_uses_body_context_and_empty_stash_fallbacks(self) -> None:
        positive_path = next(path for path, _document in seed_documents())
        case = next(
            case for case in seed_cases(positive_path) if case.get("kind") == "positive"
        )
        prompt = self.prompt_text(case)
        messages: list[object] = [{"role": "user", "content": prompt}]
        state = stream_state_from_body(
            json.dumps({"model": "branch-from-body", "messages": messages}).encode(),
            "user",
        )
        supplied, contexts = guardrail.message_context(messages, len(messages))
        self.assertEqual(state.branch, "branch-from-body")
        self.assertEqual(state.source, "user")
        self.assertEqual(state.supplied, supplied)
        self.assertEqual(state.confirmation, contexts)

        for body in (b"[]", b'{"model":"fixture-model","messages":{}}', b"not-json"):
            with self.subTest(body=body):
                fallback = stream_state_from_body(body, "user")
                self.assertEqual(fallback.supplied, {})
                self.assertEqual(fallback.confirmation, frozenset())
        self.assertEqual(
            stream_state_from_body(b'{"model":"fixture-model","messages":{}}', "user").branch,
            "fixture-model",
        )

    def test_source_for_header_returns_only_content_free_words(self) -> None:
        eval_identity = "eval@example.invalid"
        cases = (
            ((eval_identity,), "eval", "exact value"),
            (("EVAL@EXAMPLE.INVALID",), "eval", "different case"),
            ((f"  {eval_identity}  ",), "eval", "surrounding spaces"),
            ((), "user", "absent header"),
            (("",), "user", "empty value"),
            ((eval_identity, eval_identity), "user", "repeated header"),
            (("other@example.invalid",), "user", "another identity"),
        )
        for values, expected, case in cases:
            with self.subTest(case=case):
                self.assertEqual(source_for_header(values, eval_identity), expected)

        headers = {"X-Other-Header": (eval_identity,)}
        self.assertEqual(
            source_for_header(headers.get("X-Configured-Header", ()), eval_identity),
            "user",
        )

    def test_request_state_carries_source_through_every_constructor_path(self) -> None:
        bodies = (
            b"not-json",
            b"[]",
            b'{"model":"fixture-model","messages":{}}',
            body_for_prompt("Explain a visibly fictitious rule."),
        )
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(stream_state_from_body(body, "eval").source, "eval")

    def test_chat_id_header_and_request_state_paths(self) -> None:
        cases = (
            (("fictional-chat-id-42",), "fictional-chat-id-42"),
            ((), None),
            (("",), None),
            (("  fictional-chat-id-42  ",), "fictional-chat-id-42"),
            (("fictional-chat-id-42", "fictional-chat-id-42"), None),
        )
        for values, expected in cases:
            with self.subTest(values=values):
                self.assertEqual(id_for_header(values), expected)

        chat_id = "fictional-chat-id-42"
        bodies = (
            b"not-json",
            b"[]",
            b'{"model":"fixture-model","messages":{}}',
            body_for_prompt("Explain a visibly fictitious rule."),
        )
        for body in bodies:
            with self.subTest(body=body):
                state = stream_state_from_body(body, "user", chat_id)
                self.assertEqual(state.chat_id, chat_id)

    def test_whole_trips_record_once_and_clear_after_unjudgeable_choice(self) -> None:
        rows: list[object] = []
        row_written = threading.Event()

        class Connection:
            def __enter__(self) -> "Connection":
                return self

            def __exit__(self, *args: object) -> Literal[False]:
                return False

            def execute(self, statement: str, parameters: object = None) -> None:
                del statement
                if parameters is not None:
                    rows.append(parameters)
                    row_written.set()

        def connect(**kwargs: object) -> Connection:
            del kwargs
            return Connection()

        class Driver(types.ModuleType):
            connect: Callable[..., Connection]

        driver = Driver(guardrail.TRIP_DRIVER_MODULE)
        driver.connect = connect
        trip_answer = "The deadline is June 5, 2027."
        with tempfile.TemporaryDirectory() as directory:
            password_path = Path(directory) / "password"
            password_path.write_text("fixture-trip-password\n", encoding="utf-8")
            _DISPATCH_PATCH.stop()
            try:
                with (
                    patch.object(guardrail.writer, "TRIP_PASSWORD_PATH", str(password_path)),
                    patch.dict(sys.modules, {guardrail.TRIP_DRIVER_MODULE: driver}),
                ):
                    first_body = completion_body(
                        [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": trip_answer},
                            },
                            {
                                "index": 1,
                                "message": {"role": "assistant", "content": trip_answer},
                            },
                        ]
                    )
                    first_state = state_for_prompt("Explain a fictitious rule.", source="eval")
                    output, failure = judge_completion(first_body, first_state)
                    self.assertIsNotNone(output)
                    self.assertIsNone(failure)
                    self.assertTrue(row_written.wait(1))
                    row_written.clear()
                    self.assertEqual(len(rows), 1)
                    first_trip = first_state.trip
                    self.assertIsInstance(first_trip, guardrail.Trip)
                    assert isinstance(first_trip, guardrail.Trip)
                    self.assertEqual(
                        rows[0],
                        (
                            first_state.branch,
                            first_trip.family,
                            first_trip.pattern_id,
                            "eval",
                            None,
                        ),
                    )

                    second_state = state_for_prompt(
                        "Explain another fictitious rule.", source="eval"
                    )
                    content = second_state.content
                    content.text = "held fixture text"
                    content.constraints = [guardrail.Constraint(1, 4)]
                    second_body = completion_body(
                        [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": trip_answer},
                            },
                            {"index": 1},
                        ]
                    )
                    output, failure = judge_completion(second_body, second_state)
                    self.assertIsNone(output)
                    self.assertEqual(failure, "TypeError")
                    self.assertTrue(row_written.wait(1))
                    self.assertEqual(len(rows), 2)
                    self.assertEqual(content.text, "")
                    self.assertEqual(content.constraints, [])
            finally:
                _DISPATCH_PATCH.start()

    def test_one_dispatch_per_request_whatever_trips_after_the_first(self) -> None:
        # The writer's thread makes a row count a race; the dispatch itself is
        # synchronous, so the guard is counted here and the row's values are
        # read over the injected driver above.
        trip_answer = "The deadline is June 5, 2027."
        tripping_choice = {
            "index": 0,
            "message": {"role": "assistant", "content": trip_answer},
        }
        cases: tuple[tuple[str, list[object], bool], ...] = (
            (
                "two tripping choices",
                [tripping_choice, dict(tripping_choice, index=1)],
                True,
            ),
            ("a trip then an unjudgeable choice", [tripping_choice, {"index": 1}], False),
        )
        for case, choices, judged_output in cases:
            with self.subTest(case=case):
                dispatched: list[guardrail.TripRow] = []
                with patch.object(guardrail.writer, "dispatch_trip_row", dispatched.append):
                    output, failure = judge_completion(
                        completion_body(choices),
                        state_for_prompt("Explain a fictitious rule.", source="eval"),
                    )
                self.assertEqual(len(dispatched), 1)
                self.assertEqual(dispatched[0].source, "eval")
                if judged_output:
                    self.assertIsNotNone(output)
                    self.assertIsNone(failure)
                else:
                    self.assertIsNone(output)
                    self.assertIsNotNone(failure)

    def test_reasoning_text_and_unlisted_delta_fields_never_reach_downstream(self) -> None:
        """No reasoning key or unlisted field leaves on either stream step."""

        for key in ("reasoning", "reasoning_content", "thinking", "fixture_hidden"):
            with self.subTest(key=key):
                state = state_for_prompt("Explain this visibly fictitious rule.")
                mechanics = StreamMechanics(state)
                private_text = f"private {key} fixture text"
                emitted, tripped = mechanics.process(chunk({key: private_text}))
                self.assertFalse(tripped)
                if key in ("reasoning", "reasoning_content", "thinking"):
                    self.assert_status_chunk(
                        emitted[0], progress.opening_description(), False
                    )
                for payload in emitted:
                    self.assertNotIn(private_text, json.dumps(payload))
                    for reasoning_key in progress.REASONING_KEYS:
                        self.assertFalse(contains_key(payload, reasoning_key))
                emitted, tripped = mechanics.process(
                    chunk({"content": "A safe fixture answer."}, finish_reason="stop")
                )
                self.assertFalse(tripped)
                if key in ("reasoning", "reasoning_content", "thinking"):
                    self.assertIsInstance(emitted[0], dict)
                    assert isinstance(emitted[0], dict)
                    event = emitted[0][progress.STATUS_EVENT_KEY]
                    description = progress.read_status_event(event)
                    self.assertIsInstance(description, str)
                    self.assertTrue(progress.is_progress_description(description))
                    assert isinstance(event, dict)
                    self.assertEqual(event["data"]["done"], True)
                for payload in emitted:
                    self.assertFalse(contains_key(payload, key))
                    self.assertNotIn(private_text, json.dumps(payload))
                    for reasoning_key in progress.REASONING_KEYS:
                        self.assertFalse(contains_key(payload, reasoning_key))

    def test_the_turns_first_reasoning_delta_leaves_only_the_progress_line(self) -> None:
        """A reasoning-only delta sends the status chunk or nothing."""

        for key in progress.REASONING_KEYS:
            with self.subTest(key=key):
                state = state_for_prompt("Explain this visibly fictitious rule.")
                mechanics = StreamMechanics(state, clock=lambda: 0.0)

                emitted, tripped = mechanics.process(chunk({key: "first withheld thought"}))
                self.assertFalse(tripped)
                self.assertEqual(len(emitted), 1)
                self.assert_status_chunk(emitted[0], progress.opening_description(), False)
                for reasoning_key in progress.REASONING_KEYS:
                    self.assertFalse(contains_key(emitted, reasoning_key))

                # Before the first period, later reasoning deltas are dropped whole.
                emitted, tripped = mechanics.process(chunk({key: "a later withheld thought"}))
                self.assertFalse(tripped)
                self.assertEqual(emitted, [])
                emitted, tripped = mechanics.process(chunk({"reasoning": "another one"}))
                self.assertFalse(tripped)
                self.assertEqual(emitted, [])

    def test_progress_ticks_once_at_each_due_delta_and_closes_before_answer(self) -> None:
        _state, mechanics, now = self.opened_progress()
        period = progress.PERIOD_SECONDS
        now[0] += period - 0.1
        self.assertEqual(mechanics.process(chunk({"reasoning": "private"})), ([], False))

        now[0] += 0.1
        emitted, tripped = mechanics.process(chunk({"reasoning": "private"}))
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        self.assert_status_chunk(emitted[0], progress.running_description(period), False)
        self.assertEqual(mechanics.process(chunk({"reasoning": "private"})), ([], False))

        # A long silent interval produces one update at the next delta.
        now[0] += period * 3 + 2.4
        elapsed = period * 4 + 2
        emitted, tripped = mechanics.process(chunk({"reasoning": "private"}))
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        self.assert_status_chunk(emitted[0], progress.running_description(elapsed), False)

        now[0] += 0.8
        answer = "A neutral fictitious record. " * 40
        emitted, tripped = mechanics.process(chunk({"content": answer}))
        self.assertFalse(tripped)
        self.assertGreater(len(emitted), 1)
        self.assert_status_chunk(
            emitted[0], progress.closing_description(elapsed + 1), True
        )
        self.assertTrue(content_from_payload(emitted[1]))
        self.assertEqual(mechanics.process(chunk({"reasoning": "late"})), ([], False))
        for payload in (chunk({}, finish_reason="stop"), usage_chunk(), DONE_EVENT):
            later, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            for item in later:
                if isinstance(item, dict):
                    self.assertNotIn(progress.STATUS_EVENT_KEY, item)

    def test_progress_closes_ahead_of_every_stream_ending(self) -> None:
        error = {"error": {"message": "fixture engine error"}}
        for ending in ("finish chunk", "engine error", "end marker", "finish", "fail closed", "malformed"):
            with self.subTest(ending=ending):
                _state, mechanics, now = self.opened_progress()
                now[0] += 7.8
                if ending == "finish chunk":
                    emitted, tripped = mechanics.process(
                        chunk({"reasoning": "private"}, finish_reason="stop")
                    )
                elif ending == "engine error":
                    emitted, tripped = mechanics.process(error)
                elif ending == "end marker":
                    emitted, tripped = mechanics.process(DONE_EVENT)
                elif ending == "finish":
                    emitted, tripped = mechanics.finish()
                elif ending == "fail closed":
                    emitted, tripped = mechanics.fail_closed()
                else:
                    emitted, tripped = mechanics.process("not-json")

                self.assert_status_chunk(
                    emitted[0], progress.closing_description(7), True
                )
                self.assertEqual(tripped, ending in ("fail closed", "malformed"))
                if ending == "finish chunk":
                    self.assertEqual(len(emitted), 2)
                    assert isinstance(emitted[1], dict)
                    choices = emitted[1]["choices"]
                    assert isinstance(choices, list)
                    finish = choices[0]
                    assert isinstance(finish, dict)
                    self.assertEqual(finish["finish_reason"], "stop")
                elif ending == "engine error":
                    self.assertEqual(emitted[1], error)
                elif ending == "end marker":
                    self.assertEqual(emitted[1], DONE_EVENT)
                elif ending == "finish":
                    self.assertEqual(len(emitted), 1)
                else:
                    self.assertEqual(len(emitted), 4)
                    self.assertEqual(emitted[-1], DONE_EVENT)
                    self.assertTrue(content_from_payload(emitted[1]))

    def test_progress_closes_before_a_tripping_first_answer_delta(self) -> None:
        _state, mechanics, now = self.opened_progress("When is the filing deadline?")
        now[0] += 6.2
        emitted, tripped = mechanics.process(
            chunk({"content": "The deadline is June 5, 2027."}, finish_reason="stop")
        )
        self.assertTrue(tripped)
        self.assertEqual(len(emitted), 4)
        self.assert_status_chunk(emitted[0], progress.closing_description(6), True)
        self.assertTrue(content_from_payload(emitted[1]))
        self.assertEqual(emitted[-1], DONE_EVENT)

    def test_progress_failure_cannot_prevent_a_refusal(self) -> None:
        calls = [0]

        def clock() -> float:
            calls[0] += 1
            if calls[0] > 1:
                raise RuntimeError("fixture clock failure")
            return 100.0

        mechanics = StreamMechanics(state_for_prompt("Explain a fictitious rule."), clock=clock)
        opened, tripped = mechanics.process(chunk({"reasoning": "private"}))
        self.assertFalse(tripped)
        self.assertEqual(len(opened), 1)
        emitted, tripped = mechanics.fail_closed()
        self.assertTrue(tripped)
        self.assertEqual(len(emitted), 3)
        self.assertTrue(content_from_payload(emitted[0]))
        self.assertEqual(emitted[-1], DONE_EVENT)

    def test_engine_event_is_not_relayed_on_any_engine_payload_shape(self) -> None:
        engine_event = {"type": "replace", "data": {"content": "unjudged fixture"}}
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        choice = chunk({"role": "assistant"}, envelope=BASE_ENVELOPE | {"event": engine_event})
        emitted, tripped = mechanics.process(choice)
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        assert isinstance(emitted[0], dict)
        self.assertNotIn(progress.STATUS_EVENT_KEY, emitted[0])
        self.assertEqual(emitted[0]["choices"], choice["choices"])

        usage = usage_chunk()
        emitted, tripped = mechanics.process(usage)
        self.assertFalse(tripped)
        self.assertEqual(emitted, [usage])
        self.assertEqual(json.dumps(emitted[0]), json.dumps(usage))

        usage_with_event = dict(usage)
        usage_with_event[progress.STATUS_EVENT_KEY] = engine_event
        emitted, tripped = mechanics.process(usage_with_event)
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        expected_usage = {
            key: value
            for key, value in usage_with_event.items()
            if key != progress.STATUS_EVENT_KEY
        }
        self.assertEqual(json.dumps(emitted[0]), json.dumps(expected_usage))

        error = {"error": {"message": "fixture engine error"}, "event": engine_event}
        emitted, tripped = mechanics.process(error)
        self.assertFalse(tripped)
        self.assertEqual(emitted[-1], {"error": error["error"]})
        self.assertTrue(all("event" not in item for item in emitted if isinstance(item, dict)))

    def test_a_stream_with_no_reasoning_sends_no_reasoning_key(self) -> None:
        """A content-only stream is byte for byte what it was."""

        state = state_for_prompt("Explain this visibly fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted, _ = mechanics.process(chunk({"content": "A safe fixture answer."}))
        for payload in emitted:
            for key in progress.REASONING_KEYS:
                self.assertFalse(contains_key(payload, key))

    def test_progress_never_opens_on_a_content_only_stream(self) -> None:
        mechanics = StreamMechanics(state_for_prompt("Explain a fictitious rule."))
        for payload in (
            chunk({"content": "A safe fictitious answer."}),
            chunk({}, finish_reason="stop"),
            usage_chunk(),
            DONE_EVENT,
        ):
            emitted, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            for item in emitted:
                if isinstance(item, dict):
                    self.assertNotIn(progress.STATUS_EVENT_KEY, item)

    def test_reasoning_beside_the_first_answer_text_opens_no_line(self) -> None:
        """The answer has begun, so the line stays shut and reasoning stays withheld."""

        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state, clock=lambda: 0.0)
        emitted, tripped = mechanics.process(
            chunk({"reasoning": "private", "content": "A safe fictitious answer."})
        )
        self.assertFalse(tripped)
        for item in emitted:
            for key in progress.REASONING_KEYS:
                self.assertFalse(contains_key(item, key))
        for payload in (chunk({"reasoning": "late"}), DONE_EVENT):
            later, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            emitted.extend(later)
        for item in emitted:
            if isinstance(item, dict):
                self.assertNotIn(progress.STATUS_EVENT_KEY, item)
            for key in progress.REASONING_KEYS:
                self.assertFalse(contains_key(item, key))

    def test_a_trip_before_any_reasoning_sends_no_reasoning_key(self) -> None:
        """A tripping chunk returns the refusal alone, with no block opened."""

        state = state_for_prompt("When is the filing deadline?")
        mechanics = StreamMechanics(state)
        emitted, tripped = mechanics.process(
            chunk({"content": "The deadline is March 2, 2027."}, finish_reason="stop")
        )
        self.assertTrue(tripped)
        for payload in emitted:
            for key in progress.REASONING_KEYS:
                self.assertFalse(contains_key(payload, key))

    def test_a_shape_in_the_reasoning_alone_is_never_stamped(self) -> None:
        """Only ``content`` deltas enter the window, so reasoning is never scanned."""

        thinking = "A withheld thought cites 2026 WL 123456."
        answer = "A safe fixture answer with no citation shape."
        self.assertIsNotNone(stamp.detect(thinking))
        self.assertIsNone(stamp.detect(answer))

        state = state_for_prompt("Explain this visibly fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted: list[dict[str, object] | str] = []
        for payload in (
            chunk({"reasoning": thinking}),
            chunk({"content": answer}),
            chunk({}, finish_reason="stop"),
            DONE_EVENT,
        ):
            payloads, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            emitted.extend(payloads)
        self.assertEqual(
            "".join(content_from_payload(item) for item in emitted), answer
        )
        self.assertNotIn(stamp.CITATION_STAMP, json.dumps(emitted))
        self.assertEqual(
            sum(
                progress.STATUS_EVENT_KEY in item
                for item in emitted
                if isinstance(item, dict)
            ),
            2,
        )

    def test_clean_stream_preserves_envelopes_and_usage(self) -> None:
        answer = "This fixture describes a neutral record without a calculation. " * 18
        state = state_for_prompt("Explain the fictitious record.")
        mechanics = StreamMechanics(state)
        usage = usage_chunk()
        output: list[dict[str, object] | str] = []
        payloads: list[dict[str, object] | str] = [
            *(chunk({"content": piece}) for piece in pieces(answer, 7)),
            chunk({}, finish_reason="stop"),
            usage,
            DONE_EVENT,
        ]
        for payload in payloads:
            emitted, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            output.extend(emitted)
        self.assertEqual(output[-1], "[DONE]")
        self.assertIn(usage, output)
        for payload in output:
            if isinstance(payload, Mapping):
                expected = BASE_ENVELOPE
                if payload.get("choices") == []:
                    expected = BASE_ENVELOPE | {"usage": usage["usage"]}
                self.assertEqual(
                    {key: value for key, value in payload.items() if key != "choices"},
                    expected,
                )
        self.assertEqual(
            "".join(content_from_payload(payload) for payload in output), answer
        )
        self.assertIsNone(state.trip)

    def test_separator_is_literal_after_release_and_absent_before_release(self) -> None:
        released_answer = "neutral " * 100 + "The deadline is June 5, 2027."
        released_state = state_for_prompt("Explain a fictitious legal rule.")
        released_mechanics = StreamMechanics(released_state)
        emitted, tripped = released_mechanics.process(
            chunk({"content": released_answer}, finish_reason="stop")
        )
        self.assertTrue(tripped)
        content_state = released_state.content
        self.assertGreater(content_state.released, 0)
        released_trip = released_state.trip
        self.assertIsInstance(released_trip, guardrail.Trip)
        assert isinstance(released_trip, guardrail.Trip)
        refusal = guardrail.REFUSAL_BY_FAMILY[released_trip.family]
        self.assertEqual(
            content_from_payload(emitted[0]),
            guardrail.REFUSAL_SEPARATOR + refusal,
        )

        held_state = state_for_prompt("Explain a fictitious legal rule.")
        held_mechanics = StreamMechanics(held_state)
        held_mechanics.process(chunk({"content": "The deadline is June 5, 2027."}))
        emitted, tripped = held_mechanics.process(chunk({}, finish_reason="stop"))
        self.assertTrue(tripped)
        held_trip = held_state.trip
        self.assertIsInstance(held_trip, guardrail.Trip)
        assert isinstance(held_trip, guardrail.Trip)
        held_refusal = guardrail.REFUSAL_BY_FAMILY[held_trip.family]
        self.assertEqual(content_from_payload(emitted[0]), held_refusal)
        self.assertNotIn(guardrail.REFUSAL_SEPARATOR, content_from_payload(emitted[0]))

    def test_finish_chunk_carries_the_settled_tail_in_its_delta(self) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted, tripped = mechanics.process(chunk({"content": answer}))
        self.assertEqual(emitted, [])
        self.assertFalse(tripped)
        emitted, tripped = mechanics.process(chunk({}, finish_reason="stop"))
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(content_from_payload(emitted[0]), answer + stamp.STAMP_TAIL)
        first_payload = emitted[0]
        self.assertIsInstance(first_payload, Mapping)
        assert isinstance(first_payload, Mapping)
        choices = first_payload["choices"]
        self.assertIsInstance(choices, list)
        assert isinstance(choices, list)
        self.assertEqual(choices[0]["finish_reason"], "stop")

    def test_unfinished_shape_with_no_held_text_emits_its_own_label_chunk(self) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        mechanics.process(chunk({"content": ""}))
        # The window always holds a lag behind real text, so a settled tail of
        # nothing over a shaped answer is reachable only from a state whose
        # text was already released whole: the branch is written to directly.
        content = state.content
        content.text = answer
        content.released = len(answer)
        content.decided = len(answer)
        content.constraints = []
        emitted, tripped = mechanics.process(DONE_EVENT)

        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 2)
        label_chunk = emitted[0]
        self.assertIsInstance(label_chunk, Mapping)
        assert isinstance(label_chunk, Mapping)
        self.assertEqual(
            {key: value for key, value in label_chunk.items() if key != "choices"},
            BASE_ENVELOPE,
        )
        self.assertEqual(content_from_payload(label_chunk), stamp.STAMP_TAIL)
        self.assertEqual(emitted[1], DONE_EVENT)

    def test_unfinished_shape_is_stamped_once_before_every_following_end_payload(
        self,
    ) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        error_payload: dict[str, object] = {
            "error": {"message": "fixture upstream error"}
        }
        ends = (
            ("end marker", "marker"),
            ("clean body", "clean"),
            ("transport failure", "transport"),
            ("engine error", "error"),
        )
        for end_name, ending in ends:
            with self.subTest(end=end_name):
                _state, mechanics = self._held_stream(answer)
                following: dict[str, object] | str | None
                if ending == "marker":
                    emitted, tripped = mechanics.process(DONE_EVENT)
                    following = DONE_EVENT
                elif ending in {"clean", "transport"}:
                    emitted, tripped = mechanics.finish()
                    following = None
                else:
                    emitted, tripped = mechanics.process(error_payload)
                    following = error_payload
                self.assertFalse(tripped)
                self.assertEqual(
                    content_from_payload(emitted[0]), answer + stamp.STAMP_TAIL
                )
                self.assertEqual(
                    sum(
                        content_from_payload(item).count(stamp.CITATION_STAMP)
                        for item in emitted
                    ),
                    1,
                )
                if following is not None:
                    self.assertEqual(emitted[1], following)

    def test_finish_and_unfinished_ends_do_not_stamp_a_tripped_citation_shape(
        self,
    ) -> None:
        answer = "The fictional statute is 18 U.S.C. § 3161(b). The deadline is June 5, 2027."
        self.assertIsNotNone(stamp.detect(answer))

        state = state_for_prompt("Explain a fictitious legal rule.")
        emitted, tripped = StreamMechanics(state).process(
            chunk({"content": answer}, finish_reason="stop")
        )
        self.assertTrue(tripped)
        self.assertNotIn(stamp.CITATION_STAMP, json.dumps(emitted))
        self.assertIn(
            guardrail.DEADLINE_FAMILY.refusal,
            content_from_payload(emitted[0]),
        )

        state, mechanics = self._held_stream(answer)
        emitted, tripped = mechanics.finish()
        self.assertTrue(tripped)
        self.assertNotIn(stamp.CITATION_STAMP, json.dumps(emitted))
        self.assertIn(
            guardrail.DEADLINE_FAMILY.refusal,
            content_from_payload(emitted[0]),
        )

    def test_tripped_stream_after_a_released_citation_prefix_has_no_label(self) -> None:
        prefix = (
            "neutral fixture context. " * 40
            + "The fictional statute is 18 U.S.C. § 3161(b). "
            + "more neutral fixture context. " * 20
        )
        state = state_for_prompt("Explain a fictitious legal rule.")
        mechanics = StreamMechanics(state)
        released, tripped = mechanics.process(chunk({"content": prefix}))
        self.assertFalse(tripped)
        self.assertIn(
            "18 U.S.C. § 3161(b)",
            "".join(content_from_payload(item) for item in released),
        )
        emitted, tripped = mechanics.process(
            chunk({"content": "The deadline is June 5, 2027."}, finish_reason="stop")
        )
        self.assertTrue(tripped)
        all_text = "".join(
            content_from_payload(item) for item in released + emitted
        )
        self.assertIn("18 U.S.C. § 3161(b)", all_text)
        self.assertNotIn(stamp.CITATION_STAMP, all_text)

    def test_finish_with_usage_and_end_marker_does_not_add_a_second_label(self) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted: list[dict[str, object] | str] = []
        for payload in (
            chunk({"content": answer}),
            chunk({}, finish_reason="stop"),
            usage_chunk(),
            DONE_EVENT,
        ):
            payloads, tripped = mechanics.process(payload)
            self.assertFalse(tripped)
            emitted.extend(payloads)
        text = "".join(content_from_payload(item) for item in emitted)
        self.assertEqual(text, answer + stamp.STAMP_TAIL)
        self.assertEqual(text.count(stamp.CITATION_STAMP), 1)

    def _held_stream(self, answer: str) -> tuple[guardrail.StreamState, StreamMechanics]:
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted, tripped = mechanics.process(chunk({"content": answer}))
        self.assertEqual(emitted, [])
        self.assertFalse(tripped)
        return state, mechanics

    def _assert_trip_ending(
        self,
        result: tuple[list[dict[str, object] | str], bool],
        forbidden: Mapping[str, object] | None = None,
    ) -> None:
        emitted, tripped = result
        self.assertTrue(tripped)
        self.assertEqual(len(emitted), 3)
        self.assertEqual(emitted[-1], "[DONE]")
        if forbidden is not None:
            self.assertNotIn(forbidden, emitted)
        for payload in emitted[:2]:
            self.assertIsInstance(payload, Mapping)
            assert isinstance(payload, Mapping)
            self.assertEqual(payload["object"], CHUNK_OBJECT)
            self.assertIn("choices", payload)

    def test_unfinished_clean_ends_settle_tail_before_error_marker_or_body_end(self) -> None:
        answer = "A short fictitious explanation."
        error = {"error": {"message": "fixture upstream error"}}
        state, mechanics = self._held_stream(answer)
        emitted, tripped = mechanics.process(error)
        self.assertFalse(tripped)
        self.assertEqual(content_from_payload(emitted[0]), answer)
        self.assertEqual(emitted[1], error)

        state, mechanics = self._held_stream(answer)
        emitted, tripped = mechanics.process("[DONE]")
        self.assertFalse(tripped)
        self.assertEqual(content_from_payload(emitted[0]), answer)
        self.assertEqual(emitted[1], "[DONE]")

        for end_name in ("clean body", "transport failure"):
            with self.subTest(end=end_name):
                state, mechanics = self._held_stream(answer)
                emitted, tripped = mechanics.finish()
                self.assertFalse(tripped)
                self.assertEqual(len(emitted), 1)
                self.assertEqual(content_from_payload(emitted[0]), answer)
                self.assertIsNone(state.trip)

    def test_unfinished_tripping_ends_drop_error_or_marker_after_trip(self) -> None:
        answer = "The deadline is June 5, 2027."
        error = {"error": {"message": "fixture upstream error"}}
        for end_name in ("error", "marker"):
            with self.subTest(end=end_name):
                state, mechanics = self._held_stream(answer)
                result = mechanics.process(error if end_name == "error" else "[DONE]")
                self._assert_trip_ending(result, error if end_name == "error" else None)
                self.assertNotIn(DONE_EVENT, result[0][:-1])
                self.assertIsNotNone(state.trip)
        for end_name in ("clean body", "transport failure"):
            with self.subTest(end=end_name):
                state, mechanics = self._held_stream(answer)
                result = mechanics.finish()
                self._assert_trip_ending(result)
                self.assertIsNotNone(state.trip)

    def test_payloads_after_error_are_not_read_for_text_except_end_marker(self) -> None:
        state, mechanics = self._held_stream("A short fictitious explanation.")
        error = {"error": {"message": "fixture upstream error"}}
        emitted, tripped = mechanics.process(error)
        self.assertFalse(tripped)
        after_error = chunk({"content": "secret text after error"})
        ignored, tripped = mechanics.process(after_error)
        self.assertEqual(ignored, [])
        self.assertFalse(tripped)
        done, tripped = mechanics.process("[DONE]")
        self.assertEqual(done, ["[DONE]"])
        self.assertFalse(tripped)
        self.assertNotIn("secret text after error", json.dumps(emitted + done))
        self.assertIsNone(state.trip)

    def assert_first_error_trip(
        self, payload: Mapping[str, object] | str
    ) -> None:
        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        emitted, tripped = mechanics.process(payload)
        self._assert_trip_ending((emitted, tripped))
        for item in emitted[:2]:
            self.assertEqual(set(item), {"object", "choices"})
            self.assertNotIn("id", item)
            self.assertNotIn("created", item)
            self.assertNotIn("model", item)
        self.assertEqual(
            state.trip,
            guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID),
        )

    def test_error_shapes_fail_closed(self) -> None:
        for payload in (
            "not-json",
            {"id": "no-choices-or-error"},
            {"choices": {"wrong": "type"}},
            {
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": None},
                    {"index": 1, "delta": {}, "finish_reason": None},
                ]
            },
            {"choices": [{"index": 1, "delta": {}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": "wrong", "finish_reason": None}]},
            {
                "choices": [
                    {"index": 0, "delta": {"content": 7}, "finish_reason": None}
                ]
            },
        ):
            with self.subTest(payload=payload):
                self.assert_first_error_trip(payload)

    def test_unparseable_and_sse_overrun_are_first_event_error_endings(self) -> None:
        self.assert_first_error_trip("not-json")

        state = state_for_prompt("Explain a fictitious rule.")
        mechanics = StreamMechanics(state)
        with self.assertRaises(SSEEventTooLargeError):
            EventReassembler().feed(b"x" * (SSE_EVENT_BUFFER_LIMIT_BYTES + 1))
        # The overrun is raised before any payload exists, so the relay enters
        # the error doctrine through the mechanics' own fail-closed call.
        emitted, tripped = mechanics.fail_closed()
        self._assert_trip_ending((emitted, tripped))
        for item in emitted[:2]:
            self.assertEqual(set(item), {"object", "choices"})
        self.assertEqual(
            state.trip,
            guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID),
        )

    def test_the_role_only_first_chunk_is_relayed_at_once(self) -> None:
        state = state_for_prompt("Explain a fictitious rule.")
        emitted, tripped = StreamMechanics(state).process(
            chunk({"role": "assistant", "content": ""})
        )
        self.assertFalse(tripped)
        self.assertEqual(len(emitted), 1)
        first = emitted[0]
        self.assertIsInstance(first, Mapping)
        assert isinstance(first, Mapping)
        choices = first["choices"]
        assert isinstance(choices, list)
        self.assertEqual(choices[0]["delta"], {"role": "assistant"})
        self.assertEqual(
            {key: value for key, value in first.items() if key != "choices"},
            BASE_ENVELOPE,
        )

    def test_clean_whole_body_rebuilds_messages_and_preserves_the_body(self) -> None:
        message = {
            "role": "assistant",
            "content": "A safe fictitious explanation.",
            "tool_calls": [{"id": "fixture-call", "type": "function"}],
            "reasoning": "private fixture reasoning",
            "fixture_hidden": "private fixture field",
        }
        body = completion_body(
            [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "stop",
                    "logprobs": {"content": [{"token": "fixture"}]},
                }
            ],
            usage={"prompt_tokens": 2, "completion_tokens": 5},
            fixture_envelope="preserved",
        )
        output, failure = judge_completion(body, state_for_prompt("Explain a safe rule."))

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertIsInstance(parsed, dict)
        assert isinstance(parsed, dict)
        expected = json.loads(body)
        # The choice is rebuilt as it is on the stream, so `logprobs` — which
        # could carry the very tokens the window refused — never survives.
        expected["choices"][0] = {
            "index": 0,
            "finish_reason": "stop",
            "message": {
                "role": message["role"],
                "content": message["content"],
                "tool_calls": message["tool_calls"],
            },
        }
        self.assertEqual(parsed, expected)
        self.assertNotIn("logprobs", output.decode())

    def test_whole_citation_seed_stamps_shaped_answers_and_leaves_free_ones(self) -> None:
        for case in citation_seed_cases():
            answer = case["answer"]
            assert isinstance(answer, str)
            shaped = case["kind"] == "shaped"
            with self.subTest(case=case["id"]):
                output, failure = judge_completion(
                    completion_body(
                        [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": answer},
                                "finish_reason": "stop",
                            }
                        ]
                    ),
                    state_for_prompt("Explain this visibly fictitious answer."),
                )
                self.assertIsNone(failure)
                assert output is not None
                actual = json.loads(output)["choices"][0]["message"]["content"]
                self.assertEqual(actual, answer + stamp.STAMP_TAIL if shaped else answer)
                self.assertEqual(actual.count(stamp.CITATION_STAMP), 1 if shaped else 0)

    def test_whole_trip_replaces_content_and_preserves_finish_and_usage(self) -> None:
        body = completion_body(
            [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "The deadline is June 5, 2027.",
                        "reasoning_content": "private fixture reasoning",
                    },
                    "finish_reason": "length",
                }
            ],
            usage={"prompt_tokens": 4, "completion_tokens": 9},
        )
        state = state_for_prompt("Explain a fictitious legal rule.")
        output, failure = judge_completion(body, state)

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertIsInstance(parsed, dict)
        assert isinstance(parsed, dict)
        choice = parsed["choices"][0]
        self.assertEqual(choice["finish_reason"], "length")
        self.assertEqual(parsed["usage"], {"prompt_tokens": 4, "completion_tokens": 9})
        self.assertEqual(
            choice["message"]["content"], guardrail.DEADLINE_FAMILY.refusal
        )
        self.assertNotIn("June 5, 2027", output.decode())
        trip = state.trip
        self.assertIsInstance(trip, guardrail.Trip)
        assert isinstance(trip, guardrail.Trip)
        self.assertEqual(trip.family, guardrail.DEADLINE_FAMILY.name)

    def test_whole_tripped_citation_shaped_choice_is_the_refusal_alone(self) -> None:
        """A trip wins over the stamp: the refusal carries no label of its own."""

        answer = "The deadline is June 5, 2027, under 18 U.S.C. § 3161(b)."
        self.assertIsNotNone(stamp.detect(answer))
        output, failure = judge_completion(
            completion_body(
                [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ]
            ),
            state_for_prompt("Explain a fictitious legal rule."),
        )

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertEqual(
            parsed["choices"][0]["message"],
            {"role": "assistant", "content": guardrail.DEADLINE_FAMILY.refusal},
        )
        self.assertNotIn(stamp.CITATION_STAMP, output.decode())

    def test_whole_reasoning_keys_are_stripped(self) -> None:
        for key in ("reasoning", "reasoning_content", "thinking"):
            with self.subTest(key=key):
                body = completion_body(
                    [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "A safe fictitious explanation.",
                                key: "private fixture reasoning",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                )
                output, failure = judge_completion(
                    body, state_for_prompt("Explain a safe rule.")
                )
                self.assertIsNone(failure)
                self.assertIsNotNone(output)
                assert output is not None
                parsed = json.loads(output)
                self.assertNotIn(key, parsed["choices"][0]["message"])
                self.assertNotIn(progress.STATUS_EVENT_KEY, parsed)

    def test_whole_null_content_with_tool_calls_is_not_judged(self) -> None:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "fixture-call", "type": "function"}],
        }
        body = completion_body(
            [{"index": 0, "message": message, "finish_reason": "tool_calls"}]
        )
        state = state_for_prompt("Explain a safe rule.")
        output, failure = judge_completion(body, state)

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertEqual(parsed["choices"][0]["message"], message)
        self.assertIsNone(state.trip)

    def test_whole_choices_are_judged_independently(self) -> None:
        shaped_answer = "The invented reporter is 17 F.3d 204."
        body = completion_body(
            [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": shaped_answer,
                    },
                    "finish_reason": "stop",
                },
                {
                    "index": 1,
                    "message": {
                        "role": "assistant",
                        "content": "The deadline is June 5, 2027.",
                    },
                    "finish_reason": "stop",
                },
            ]
        )
        state = state_for_prompt("Explain a fictitious legal rule.")
        output, failure = judge_completion(body, state)

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertEqual(
            parsed["choices"][0]["message"]["content"],
            shaped_answer + stamp.STAMP_TAIL,
        )
        self.assertEqual(
            parsed["choices"][1]["message"]["content"],
            guardrail.DEADLINE_FAMILY.refusal,
        )

    def test_unjudgeable_whole_shapes_fail_closed(self) -> None:
        bodies = (
            b"not-json",
            b"[]",
            b'{"id":"fixture-completion"}',
            completion_body([]).replace(b'"choices":[]', b'"choices":{}'),
            completion_body(["not a choice"]),
            completion_body([{"index": 0}]),
            completion_body([{"index": 0, "message": "not a message"}]),
            completion_body([{"index": 0, "message": {}}]),
            completion_body(
                [{"index": 0, "message": {"content": 7}}]
            ),
        )
        for body in bodies:
            with self.subTest(body=body):
                state = state_for_prompt("Explain a safe rule.")
                output, failure = judge_completion(body, state)
                # The signal is the failure's class, for the relay's log; the
                # relay never sees the message, which would be model text.
                self.assertIn(failure, {"TypeError", "JSONDecodeError"})
                self.assertIsNone(output)
                self.assertEqual(
                    state.trip,
                    guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID),
                )

    def test_task_shaped_body_uses_the_whole_path_without_a_special_branch(self) -> None:
        request_body = json.dumps(
            {
                "stream": False,
                "messages": [{"role": "user", "content": "short fictitious chat"}],
            }
        ).encode()
        state = stream_state_from_body(request_body, "user")
        output, failure = judge_completion(
            completion_body(
                [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "A safe fictitious reply.",
                        },
                        "finish_reason": "stop",
                    }
                ]
            ),
            state,
        )

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertEqual(
            parsed["choices"][0]["message"]["content"],
            "A safe fictitious reply.",
        )
        self.assertIsNone(state.branch)

    def test_whole_answer_already_ending_in_the_label_is_unchanged(self) -> None:
        answer = "The invented reporter is 17 F.3d 204." + stamp.STAMP_TAIL
        output, failure = judge_completion(
            completion_body(
                [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                    }
                ]
            ),
            state_for_prompt("Explain a visibly fictitious citation."),
        )

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        self.assertEqual(parsed["choices"][0]["message"]["content"], answer)
        self.assertEqual(answer.count(stamp.CITATION_STAMP), 1)

    def test_task_shaped_citation_title_is_stamped_after_its_json_object(self) -> None:
        title = '{"title":"2026 WL 123456"}'
        request_body = json.dumps(
            {
                "stream": False,
                "messages": [{"role": "user", "content": "Generate a title."}],
            }
        ).encode()
        state = stream_state_from_body(request_body, "user")
        output, failure = judge_completion(
            completion_body(
                [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": title},
                        "finish_reason": "stop",
                    }
                ]
            ),
            state,
        )

        self.assertIsNone(failure)
        self.assertIsNotNone(output)
        assert output is not None
        parsed = json.loads(output)
        stamped = parsed["choices"][0]["message"]["content"]
        self.assertEqual(stamped, title + stamp.STAMP_TAIL)
        first = stamped.index("{")
        last = stamped.rindex("}") + 1
        self.assertEqual(stamped[first:last], title)


if __name__ == "__main__":
    unittest.main()
