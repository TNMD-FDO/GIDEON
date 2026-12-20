"""Window-state construction and error bodies."""

import unittest
from http import HTTPStatus

from gideon.turn import notice
from gideon.turn.states import FailureWord, State, TurnFailure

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
