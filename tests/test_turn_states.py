"""Failure construction, diagnostic causes, and error bodies."""

import ast
import json
import unittest
from http import HTTPStatus
from pathlib import Path

from gideon.turn import notice
from gideon.turn.states import (
    CREDENTIAL_EMPTY,
    FailureWord,
    State,
    TurnFailure,
    store_failure,
)

_WINDOW_FAILURES: dict[State, tuple[FailureWord | None, int]] = {
    State.MESSAGE_OUTSIDE_WINDOW: (None, 3_210),
    State.PAIR_OUTSIDE_WINDOW: ("rerank", 5_432),
}


def sample_failure(state: State) -> TurnFailure:
    """Build a failure with sample values for tests that exercise every state."""

    sample = _WINDOW_FAILURES.get(state)
    if sample is None:
        return TurnFailure(state)
    word, bound_words = sample
    return TurnFailure(state, word, bound_words=bound_words)


class TurnStates(unittest.TestCase):
    def test_every_state_keeps_its_code_status_and_diagnostic_detail(self) -> None:
        failed_turn = "The answer could not be completed. Try again in a minute."
        busy = "Too many questions are running at once. Try again in a minute."
        sign_in = "The sign-in could not be confirmed. Sign in again."
        form_too_long = (
            f"The requested change is too long. Shorten it to {notice.FORM_REQUEST_LIMIT} characters, "
            "or send it as a new message."
        )
        expected = {
            "invalid_request": (
                HTTPStatus.BAD_REQUEST, "This request could not be read. Start a new chat.",
                "The turn request is invalid.",
            ),
            "form_request_too_long": (
                HTTPStatus.BAD_REQUEST, form_too_long, form_too_long,
            ),
            "eval_only_field": (
                HTTPStatus.FORBIDDEN, "This field is reserved for evaluation.",
                "This field is reserved for evaluation.",
            ),
            "caller_not_admitted": (
                HTTPStatus.FORBIDDEN, sign_in,
                "The caller is not admitted to this turn.",
            ),
            "session_not_verified": (
                HTTPStatus.UNAUTHORIZED, sign_in,
                "The session could not be verified.",
            ),
            "frontend_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The frontend is unavailable.",
            ),
            "kb_access_denied": (
                HTTPStatus.FORBIDDEN, "Access to a matter attached to this chat is denied. Ask your CSA.",
                "Knowledge-base access was denied.",
            ),
            "override_not_allowed": (
                HTTPStatus.BAD_REQUEST, "The override is not allowed.",
                "The override is not allowed.",
            ),
            "override_invalid": (
                HTTPStatus.BAD_REQUEST, "The override value is invalid.",
                "The override value is invalid.",
            ),
            "stage_not_built": (
                HTTPStatus.NOT_IMPLEMENTED, "The requested turn stage is unavailable.",
                "The requested turn stage is unavailable.",
            ),
            "no_live_generation": (
                HTTPStatus.SERVICE_UNAVAILABLE, "Search is unavailable right now. Try again later.",
                "Legal's search is unavailable right now. Try again later.",
            ),
            "ambiguous_generation": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The collection has multiple live generations.",
            ),
            "generation_not_readable": (
                HTTPStatus.CONFLICT, "The named generation cannot be read.",
                "The named generation cannot be read.",
            ),
            "record_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The generation record is unavailable.",
            ),
            "record_reply_invalid": (
                HTTPStatus.BAD_GATEWAY, failed_turn,
                "The record returned an invalid reply.",
            ),
            "lockfile_outside_release": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The generation's corpus lockfile is outside the release.",
            ),
            "extraction_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "Exact-object extraction is unavailable.",
            ),
            "extraction_failed": (
                HTTPStatus.INTERNAL_SERVER_ERROR, failed_turn,
                "Exact-object extraction failed.",
            ),
            "embedder_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The embedder is unavailable.",
            ),
            "embedder_outside_space": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The embedder is outside the retrieval space.",
            ),
            "message_outside_window": (
                HTTPStatus.BAD_REQUEST, "This message is too long to search. Keep it under about 3,210 words, or name the case.",
                "The message exceeds the embedder window.",
            ),
            "store_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The retrieval store is unavailable.",
            ),
            "store_reply_invalid": (
                HTTPStatus.BAD_GATEWAY, failed_turn,
                "The retrieval store returned an invalid reply.",
            ),
            "retrieval_timeout": (
                HTTPStatus.GATEWAY_TIMEOUT, busy,
                "The retrieval deadline expired.",
            ),
            "reranker_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The reranker is unavailable.",
            ),
            "reranker_reply_invalid": (
                HTTPStatus.BAD_GATEWAY, failed_turn,
                "The reranker returned an invalid reply.",
            ),
            "rerank_queue_timeout": (
                HTTPStatus.SERVICE_UNAVAILABLE, busy,
                "The rerank queue deadline expired.",
            ),
            "pair_outside_window": (
                HTTPStatus.BAD_REQUEST, "This message is too long to search. Keep it under about 5,432 words, or name the case.",
                "The pair exceeds the reranker window.",
            ),
            "generator_unavailable": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The generator is unavailable.",
            ),
            "generator_outside_release": (
                HTTPStatus.SERVICE_UNAVAILABLE, failed_turn,
                "The generator is outside the release.",
            ),
            "generator_reply_invalid": (
                HTTPStatus.BAD_GATEWAY, failed_turn,
                "The generator returned an invalid reply.",
            ),
            "generation_empty": (
                HTTPStatus.BAD_GATEWAY, failed_turn,
                "The generator returned no answer text.",
            ),
            "internal_error": (
                HTTPStatus.INTERNAL_SERVER_ERROR, failed_turn,
                "The turn could not be completed.",
            ),
        }
        self.assertEqual(set(expected), {state.value for state in State})
        for state in State:
            with self.subTest(state=state):
                status, message, detail = expected[state.value]
                failure = sample_failure(state)
                self.assertEqual(failure.status, status)
                self.assertEqual(failure.detail, detail)
                self.assertEqual(failure.to_body(), {"error": {
                    "code": state.value,
                    "message": message,
                    "param": failure.word,
                    "type": "invalid_request_error" if status < HTTPStatus.INTERNAL_SERVER_ERROR else "server_error",
                }})

    def test_file_request_and_attachment_stage_keep_their_failure_words(self) -> None:
        self.assertEqual(TurnFailure(State.INVALID_REQUEST, "file_ids").to_body()["error"]["param"], "file_ids")
        self.assertEqual(TurnFailure(State.RECORD_UNAVAILABLE, "attachments").word, "attachments")
        self.assertEqual(TurnFailure(State.RECORD_UNAVAILABLE, "ready_count").word, "ready_count")

    def test_only_store_failures_keep_a_cause(self) -> None:
        for state in State:
            with self.subTest(state=state):
                sample = sample_failure(state)
                failure = TurnFailure(state, sample.word, bound_words=sample.bound_words, cause=CREDENTIAL_EMPTY)
                self.assertEqual(failure.cause, CREDENTIAL_EMPTY if state == State.STORE_UNAVAILABLE else None)

    def test_store_cause_requires_the_fixed_ascii_shape(self) -> None:
        for cause in (CREDENTIAL_EMPTY, "Fixture_Error2", "503"):
            with self.subTest(cause=cause):
                self.assertEqual(TurnFailure(State.STORE_UNAVAILABLE, "dense", cause=cause).cause, cause)
        for invalid_cause in (None, "", "http://store.example.invalid", "Fictitious store error", "fixture.error",
                              "fixture/error", "fixture:error", "fixture\n", "é", "５"):
            with self.subTest(cause=invalid_cause):
                self.assertIsNone(TurnFailure(State.STORE_UNAVAILABLE, "dense", cause=invalid_cause).cause)

    def test_store_failure_builder_keeps_one_fact_and_leaves_the_body_identical(self) -> None:
        self.assertEqual(CREDENTIAL_EMPTY, "credential_empty")
        error = OSError("Fictitious file error")
        status = HTTPStatus.SERVICE_UNAVAILABLE
        baseline = TurnFailure(State.STORE_UNAVAILABLE, "dense")
        for failure, cause in (
            (store_failure("dense", credential_empty=True), CREDENTIAL_EMPTY),
            (store_failure("dense", error=error), type(error).__name__),
            (store_failure("dense", status_code=status), str(status)),
        ):
            with self.subTest(cause=cause):
                self.assertEqual((failure.state, failure.word, failure.status), (baseline.state, baseline.word, baseline.status))
                self.assertEqual(failure.cause, cause)
                self.assertEqual(json.dumps(failure.to_body()).encode(), json.dumps(baseline.to_body()).encode())
                self.assertEqual(repr(failure), repr(baseline))

    def test_store_failure_builder_refuses_none_or_multiple_facts(self) -> None:
        error = OSError("Fictitious file error")
        status = HTTPStatus.SERVICE_UNAVAILABLE
        for empty, caught, code in (
            (False, None, None), (True, error, None), (True, None, status),
            (False, error, status), (True, error, status),
        ):
            with self.subTest(empty=empty, caught=caught, code=code), self.assertRaises(ValueError):
                store_failure("dense", credential_empty=empty, error=caught, status_code=code)

    def test_store_failures_use_the_builder_and_rebuilt_failures_keep_the_cause(self) -> None:
        turn = Path(__file__).resolve().parent.parent / "gideon" / "turn"
        seen = {"STORE_UNAVAILABLE": 0, "state": 0}
        for path in sorted(turn.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                match node.func:
                    case ast.Name(id="TurnFailure") | ast.Attribute(attr="TurnFailure"):
                        pass
                    case _:
                        continue
                state = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "state"), None)
                if not isinstance(state, ast.Attribute):
                    continue
                if state.attr in seen:
                    seen[state.attr] += 1
                with self.subTest(module=path.relative_to(turn), line=node.lineno):
                    if state.attr == "STORE_UNAVAILABLE":
                        self.assertEqual(path, turn / "states.py", "Build store failures with store_failure.")
                    elif state.attr == "state":
                        cause = next((kw.value for kw in node.keywords if kw.arg == "cause"), None)
                        self.assertTrue(
                            isinstance(cause, ast.Attribute) and cause.attr == "cause"
                            and ast.dump(cause.value) == ast.dump(state.value),
                            "Pass the same failure's cause when rebuilding it.",
                        )
        # The builder's one construction and the amendment search's re-raise, so the walk cannot pass by reading nothing.
        self.assertEqual(seen["STORE_UNAVAILABLE"], 1)
        self.assertGreaterEqual(seen["state"], 1)

    def test_carry_failures_keep_their_words(self) -> None:
        cases: tuple[tuple[State, FailureWord], ...] = (
            (State.INVALID_REQUEST, "parent_message_id"), (State.OVERRIDE_INVALID, "carry.last_answer"),
            (State.RECORD_UNAVAILABLE, "carry"), (State.RECORD_REPLY_INVALID, "carry"),
            (State.RETRIEVAL_TIMEOUT, "carry"),
        )
        for state, word in cases:
            failure = TurnFailure(state, word)
            self.assertEqual(failure.word, word)
            self.assertEqual(failure.to_body()["error"]["param"], word)

    def test_form_request_too_long_names_the_field_and_uses_the_fixed_notice(self) -> None:
        failure = TurnFailure(State.FORM_REQUEST_TOO_LONG, "form_request")
        self.assertEqual(failure.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(failure.to_body(), {"error": {
            "message": notice.FORM_REQUEST_TOO_LONG,
            "type": "invalid_request_error",
            "param": "form_request",
            "code": "form_request_too_long",
        }})

    def test_window_states_require_a_bound(self) -> None:
        for state in _WINDOW_FAILURES:
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, state.value):
                TurnFailure(state)

    def test_other_states_refuse_a_bound(self) -> None:
        for state in State:
            if state in _WINDOW_FAILURES:
                continue
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, state.value):
                TurnFailure(state, bound_words=3_210)

    def test_window_bodies_use_the_bound_and_keep_the_status_code_and_param(self) -> None:
        for state, (word, bound_words) in _WINDOW_FAILURES.items():
            with self.subTest(state=state):
                failure = sample_failure(state)
                self.assertEqual(failure.bound_words, bound_words)
                self.assertEqual(failure.status, HTTPStatus.BAD_REQUEST)
                self.assertEqual(failure.to_body(), {"error": {
                    "message": notice.message_too_long(bound_words),
                    "type": "invalid_request_error",
                    "param": word,
                    "code": state.value,
                }})
