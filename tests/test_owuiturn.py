"""Contracts for the shared managed-turn recipe over a fake frontend."""

import http.client
import unittest
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

from forms_harness import assert_logs_fix, command_form

from gideon.host import owui, owuifeedbackshapes, owuiturn, stack
from gideon.host.owui import OwuiError, OwuiTimeout, Response
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.stackroots import CI_ROOT, CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem, Timeout

PASSWORD = "fixture-password"
SESSION_TOKEN = "fixture-session-token"
USER_ID = "fixture-user-id"
ASSISTANT_ID = "fixture-assistant-id"
CHAT_ID = "fixture-chat-id"


class FakeClient(owui.Client):
    """Dict-backed frontend client recording requests and sign-in arguments."""

    def __init__(
        self,
        responses: Mapping[tuple[str, str], object] | None = None,
        *,
        token: str | None = None,
    ) -> None:
        super().__init__("http://frontend.example.invalid", token=token)
        self.responses = dict(responses or {})
        self.requests: list[tuple[str, str, object | None]] = []
        self.signin_args: tuple[str, str] | None = None

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        self.requests.append((method, path, body))
        response = self.responses[(method, path)]
        if isinstance(response, BaseException):
            raise response
        assert isinstance(response, Response)
        return response

    def signin(self, email: str, password: str) -> str:
        self.signin_args = (email, password)
        return SESSION_TOKEN


def history(
    *,
    user_id: str = USER_ID,
    assistant_id: str = ASSISTANT_ID,
    assistant: Mapping[str, object] | None = None,
    current_id: str = ASSISTANT_ID,
) -> Response:
    assistant_message = {
        "id": assistant_id,
        "role": "assistant",
        "content": "fixture answer",
        "parentId": user_id,
        "done": True,
    }
    if assistant is not None:
        assistant_message.update(assistant)
    return Response(
        200,
        {
            "chat": {
                "history": {
                    "currentId": current_id,
                    "messages": {
                        user_id: {"id": user_id, "role": "user", "content": "fixture prompt"},
                        assistant_id: assistant_message,
                    },
                }
            }
        },
    )


class SigninTests(unittest.TestCase):
    def test_signin_uses_a_fresh_client_and_returns_its_token(self) -> None:
        clients: list[FakeClient] = []

        def factory(**_: Any) -> FakeClient:
            client = FakeClient()
            clients.append(client)
            return client

        token = owuiturn.signin(factory, "fixture@example.invalid", PASSWORD)

        self.assertEqual(token, SESSION_TOKEN)
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0].signin_args, ("fixture@example.invalid", PASSWORD))


class ListingTests(unittest.TestCase):
    def test_chat_ids_accepts_the_frontend_list_shape(self) -> None:
        client = FakeClient(
            {("GET", owuiturn._CHAT_LIST_PATH): Response(200, [{"id": CHAT_ID}])}
        )

        self.assertEqual(owuiturn.chat_ids(client), frozenset({CHAT_ID}))

    def test_chat_ids_refuses_bad_shapes_and_http_failures(self) -> None:
        cases = (
            Response(200, {}),
            Response(200, ["not a chat"]),
            Response(200, [{"id": ""}]),
            Response(503, None),
            OwuiError("fixture frontend transport failed"),
        )
        for response in cases:
            with self.subTest(response=type(response).__name__):
                client = FakeClient({("GET", owuiturn._CHAT_LIST_PATH): response})
                with self.assertRaises(OwuiError) as raised:
                    owuiturn.chat_ids(client)
                self.assertTrue(raised.exception.fix)
                self.assertNotIn(PASSWORD, str(raised.exception))
                self.assertNotIn(PASSWORD, repr(raised.exception))


class ListedModelTests(unittest.TestCase):
    request = ("GET", "/api/models")
    rendered_dir = Path("/fixture/ci-rendered")
    model = "fixture-model"
    sentinel = "fixture-private-diagnostic"

    def test_listed_model_is_returned_after_one_signed_in_read(self) -> None:
        client = FakeClient(
            {self.request: Response(200, {"data": [{"id": self.model}, {"id": "fixture-other-model"}]})},
            token=SESSION_TOKEN,
        )

        result = owuiturn.require_listed_model(client, self.model, rendered_dir=self.rendered_dir)

        self.assertEqual(result, owuiturn.ListedModel(self.model))
        self.assertEqual(client.requests, [(*self.request, None)])
        self.assertNotIn(SESSION_TOKEN, repr(result))

    def assert_listing_problem(self, result: owuiturn.ListedModel | Problem) -> Problem:
        self.assertIs(type(result), Problem)
        self.assertNotIsInstance(result, Timeout)
        assert isinstance(result, Problem)
        for text in (result.problem, result.fix, repr(result)):
            self.assertNotIn(self.sentinel, text)
            self.assertNotIn(SESSION_TOKEN, text)
        return result

    def test_missing_model_names_the_listing_and_the_sibling_api_logs(self) -> None:
        client = FakeClient(
            {self.request: Response(200, {"data": [{"id": "fixture-other-model", "name": self.sentinel}]})},
            token=SESSION_TOKEN,
        )

        result = self.assert_listing_problem(
            owuiturn.require_listed_model(client, self.model, rendered_dir=self.rendered_dir)
        )

        self.assertEqual(client.requests, [(*self.request, None)])
        self.assertIn(self.request[1], result.problem)
        self.assertIn(self.model, result.problem)
        self.assertIn(stack.logs_fix(self.rendered_dir, API_SERVICE_NAME), result.fix)
        self.assertIn("retry", result.fix)

    def test_failed_or_malformed_listing_names_the_sibling_frontend_logs(self) -> None:
        cases = (
            (Response(503, {"error": self.sentinel}), "HTTP 503"),
            (Response(200, {"data": [{"id": 1, "error": self.sentinel}]}), "invalid response"),
        )
        for response, fragment in cases:
            with self.subTest(fragment=fragment):
                client = FakeClient({self.request: response}, token=SESSION_TOKEN)

                result = self.assert_listing_problem(
                    owuiturn.require_listed_model(client, self.model, rendered_dir=self.rendered_dir)
                )

                self.assertEqual(client.requests, [(*self.request, None)])
                self.assertIn(self.request[1], result.problem)
                self.assertIn(fragment, result.problem)
                self.assertEqual(result.fix, stack.logs_fix(self.rendered_dir, "open-webui"))

    def test_transport_failure_and_client_timeout_return_plain_problems(self) -> None:
        cases = (
            ("connect", OSError(self.sentinel), "request failed"),
            ("getresponse", TimeoutError(self.sentinel), "timed out"),
        )
        for method, error, fragment in cases:
            with self.subTest(method=method):
                client = owui.Client("http://frontend.example.invalid", token=SESSION_TOKEN)
                connection = Mock(spec=http.client.HTTPConnection)
                getattr(connection, method).side_effect = error

                with patch.object(client, "_connection", return_value=connection) as connect:
                    result = self.assert_listing_problem(
                        owuiturn.require_listed_model(client, self.model, rendered_dir=self.rendered_dir)
                    )

                connect.assert_called_once_with()
                self.assertIn(self.request[1], result.problem)
                self.assertIn(fragment, result.problem)
                self.assertEqual(result.fix, stack.logs_fix(self.rendered_dir, "open-webui"))


class ManagedTurnTests(unittest.TestCase):
    listed_model = owuiturn.ListedModel("fixture-model")

    def test_regeneration_reuses_the_stored_question_and_appends_a_sibling(self) -> None:
        question = {
            "id": USER_ID, "parentId": None, "childrenIds": [ASSISTANT_ID],
            "role": "user", "content": "Fictitious question.", "timestamp": 123,
            "models": [self.listed_model.id],
        }
        answer = {"role": "assistant", "parentId": USER_ID, "content": "Fictitious answer."}
        path = owuifeedbackshapes.chat_path(CHAT_ID)
        words = "Fictitious revision."
        for response, expected in (
            (Response(200, None), None), (Response(200, words), Problem),
            (Response(503, words), Problem), (OwuiTimeout("fixture timeout"), Timeout),
        ):
            messages = {USER_ID: question, ASSISTANT_ID: answer}
            client = FakeClient({
                ("GET", path): Response(200, {"chat": {"history": {"messages": messages}}}),
                ("POST", owuiturn.COMPLETIONS_PATH): response,
            })
            result = owuiturn.managed_regeneration(
                client, listed_model=self.listed_model, chat_id=CHAT_ID, user_id=USER_ID,
                previous_assistant_id=ASSISTANT_ID, assistant_id="new", regeneration_prompt=words,
            )
            self.assertEqual(client.requests, [
                ("GET", path, None),
                ("POST", owuiturn.COMPLETIONS_PATH, {
                    "model": self.listed_model.id, "stream": True, "chat_id": CHAT_ID,
                    "id": "new", "parent_id": None, "regeneration_prompt": words,
                    "user_message": question | {"childrenIds": [ASSISTANT_ID, "new"]},
                    "messages": [
                        {"role": "user", "content": question["content"]},
                        {"role": "assistant", "content": answer["content"]},
                    ],
                }),
            ])
            self.assertEqual(question["childrenIds"], [ASSISTANT_ID])
            if expected is None:
                self.assertIsNone(result)
            else:
                self.assertIsInstance(result, expected)
                self.assertNotIn(words, repr(result))
                self.assertNotIn(question["content"], repr(result))

    def test_bad_regeneration_record_refuses_before_post_without_text(self) -> None:
        path = owuifeedbackshapes.chat_path(CHAT_ID)
        for record in (None, {"role": "user", "content": "Fictitious private question."}):
            client = FakeClient({
                ("GET", path): Response(200, {"chat": {"history": {"messages": {USER_ID: record}}}}),
            })
            problem = owuiturn.managed_regeneration(
                client, listed_model=self.listed_model, chat_id=CHAT_ID, user_id=USER_ID,
                previous_assistant_id=ASSISTANT_ID, assistant_id="new", regeneration_prompt="Fictitious change.",
            )
            assert isinstance(problem, Problem)
            self.assertEqual(problem.fix, owuiturn.logs_fix(owuiturn.PRODUCTION_RENDERED_DIR))
            self.assertNotIn("Fictitious", repr(problem))
            self.assertEqual(client.requests, [("GET", path, None)])

    def test_managed_turn_sends_the_exact_new_chat_body_and_requires_null(self) -> None:
        client = FakeClient({("POST", owuiturn.COMPLETIONS_PATH): Response(200, None)})
        prompt = "fixture prompt"

        problem = owuiturn.managed_turn(
            client,
            listed_model=self.listed_model,
            prompt=prompt,
            user_id=USER_ID,
            assistant_id=ASSISTANT_ID,
            timestamp=123456,
        )

        self.assertIsNone(problem)
        self.assertEqual(
            client.requests,
            [
                (
                    "POST",
                    owuiturn.COMPLETIONS_PATH,
                    {
                        "model": self.listed_model.id,
                        "stream": True,
                        "messages": [{"role": "user", "content": prompt}],
                        "parent_id": None,
                        "user_message": {
                            "id": USER_ID,
                            "role": "user",
                            "content": prompt,
                            "parentId": None,
                            "childrenIds": [ASSISTANT_ID],
                            "timestamp": 123456,
                            "models": [self.listed_model.id],
                        },
                        "id": ASSISTANT_ID,
                    },
                )
            ],
        )
        body = client.requests[0][2]
        self.assertIsInstance(body, dict)
        assert isinstance(body, dict)
        self.assertNotIn("session_id", body)
        self.assertNotIn("background_tasks", body)

    def test_managed_turn_refuses_non_null_http_and_transport_failures(self) -> None:
        cases = (
            (Response(200, {"unexpected": True}), "non-null response body", False),
            (Response(502, None), "HTTP 502", False),
            (OwuiError("fixture frontend transport failed"), "fixture frontend transport failed", False),
            (OwuiTimeout("fixture request bound expired"), "fixture request bound expired", True),
        )
        for response, fragment, timed_out in cases:
            with self.subTest(fragment=fragment):
                client = FakeClient({("POST", owuiturn.COMPLETIONS_PATH): response})
                problem = owuiturn.managed_turn(
                    client,
                    listed_model=self.listed_model,
                    prompt="fixture prompt",
                    user_id=USER_ID,
                    assistant_id=ASSISTANT_ID,
                    timestamp=123456,
                )
                self.assertIsInstance(problem, Problem)
                assert problem is not None
                self.assertEqual(isinstance(problem, Timeout), timed_out)
                self.assertIn(fragment, problem.problem)
                self.assertTrue(problem.fix)
                self.assertNotIn(PASSWORD, problem.problem)
                self.assertNotIn(PASSWORD, repr(problem))

    def test_managed_turn_timeout_log_reads_follow_the_form_and_root(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for stack_name, root, send in (
                    (PRODUCTION_STACK, owuiturn.PRODUCTION_RENDERED_DIR, owuiturn.managed_turn),
                    (CI_STACK, CI_ROOT, partial(owuiturn.managed_turn, rendered_dir=CI_ROOT)),
                ):
                    with self.subTest(stack=stack_name):
                        client = FakeClient({
                            ("POST", owuiturn.COMPLETIONS_PATH): OwuiTimeout("fixture request bound expired"),
                        })
                        problem = send(
                            client, listed_model=self.listed_model, prompt="fixture prompt", user_id=USER_ID,
                            assistant_id=ASSISTANT_ID, timestamp=123456,
                        )
                        self.assertIsInstance(problem, Timeout)
                        assert isinstance(problem, Timeout)
                        self.assertEqual(problem.problem, "fixture request bound expired")
                        assert_logs_fix(self, problem.fix, ("open-webui",), stack_name)
                        assert_logs_fix(self, owuiturn.logs_fix(root), ("open-webui",), stack_name)

    def test_managed_turn_carries_the_optional_feature_mapping(self) -> None:
        client = FakeClient({("POST", owuiturn.COMPLETIONS_PATH): Response(200, None)})

        problem = owuiturn.managed_turn(
            client,
            listed_model=self.listed_model,
            prompt="fixture prompt",
            user_id=USER_ID,
            assistant_id=ASSISTANT_ID,
            timestamp=123456,
            features={"web_search": True},
        )

        self.assertIsNone(problem)
        body = client.requests[0][2]
        self.assertIsInstance(body, dict)
        assert isinstance(body, dict)
        self.assertEqual(
            body,
            {
                "model": self.listed_model.id,
                "stream": True,
                "messages": [{"role": "user", "content": "fixture prompt"}],
                "parent_id": None,
                "user_message": {
                    "id": USER_ID,
                    "role": "user",
                    "content": "fixture prompt",
                    "parentId": None,
                    "childrenIds": [ASSISTANT_ID],
                    "timestamp": 123456,
                    "models": [self.listed_model.id],
                },
                "id": ASSISTANT_ID,
                "features": {"web_search": True},
            },
        )

    def test_managed_turn_sends_the_exact_follow_up_body(self) -> None:
        client = FakeClient({("POST", owuiturn.COMPLETIONS_PATH): Response(200, None)})
        parent_id = "fictitious-previous-assistant"
        previous = [
            {"role": "user", "content": "Fictitious first prompt."},
            {"role": "assistant", "content": "Fictitious stored answer."},
        ]
        prompt = "Fictitious follow-up prompt."
        problem = owuiturn.managed_turn(
            client, listed_model=self.listed_model, prompt=prompt, user_id=USER_ID, assistant_id=ASSISTANT_ID,
            timestamp=123456, chat_id=CHAT_ID, parent_message_id=parent_id, history_messages=previous,
            features={"web_search": True},
        )
        self.assertIsNone(problem)
        self.assertEqual(client.requests, [("POST", owuiturn.COMPLETIONS_PATH, {
            "model": self.listed_model.id,
            "stream": True,
            "chat_id": CHAT_ID,
            "messages": [*previous, {"role": "user", "content": prompt}],
            "parent_id": parent_id,
            "user_message": {
                "id": USER_ID, "role": "user", "content": prompt, "parentId": parent_id,
                "childrenIds": [ASSISTANT_ID], "timestamp": 123456, "models": [self.listed_model.id],
            },
            "id": ASSISTANT_ID,
            "features": {"web_search": True},
        })])
        self.assertEqual(len(previous), 2)

    def test_managed_turn_requires_the_follow_up_ids_together_before_posting(self) -> None:
        for chat_id, parent_id in ((CHAT_ID, None), (None, ASSISTANT_ID)):
            with self.subTest(chat_id=chat_id, parent_id=parent_id):
                client = FakeClient()
                prompt = "Fictitious private prompt."
                with self.assertRaises(ValueError) as raised:
                    owuiturn.managed_turn(
                        client, listed_model=self.listed_model, prompt=prompt, user_id=USER_ID,
                        assistant_id=ASSISTANT_ID, timestamp=123456, chat_id=chat_id, parent_message_id=parent_id,
                    )
                self.assertIn("both chat id and parent message id", str(raised.exception))
                self.assertNotIn(prompt, repr(raised.exception))
                self.assertEqual(client.requests, [])


class FinderTests(unittest.TestCase):
    def client_for(
        self, listed: list[str], records: Mapping[str, object]
    ) -> FakeClient:
        responses: dict[tuple[str, str], object] = {
            ("GET", owuiturn._CHAT_LIST_PATH): Response(
                200, [{"id": chat_id} for chat_id in listed]
            )
        }
        for chat_id, response in records.items():
            responses[("GET", owuifeedbackshapes.chat_path(chat_id))] = response
        return FakeClient(responses)

    def find(
        self,
        client: FakeClient,
        *,
        user_id: str = USER_ID,
        assistant_id: str = ASSISTANT_ID,
    ) -> owuiturn.TurnChat:
        return owuiturn.find_turn_chat(
            client,
            ids_before=frozenset({"fixture-old-chat"}),
            user_id=user_id,
            assistant_id=assistant_id,
        )

    def assert_refusal(self, found: owuiturn.TurnChat, *fragments: str) -> None:
        problem = found.refusal()
        self.assertIs(found.problem, problem)
        for fragment in fragments:
            self.assertIn(fragment, problem.problem)
        self.assertTrue(problem.fix)
        self.assertNotIn(PASSWORD, problem.problem)
        self.assertNotIn(PASSWORD, repr(problem))
        self.assertNotIn(PASSWORD, repr(found))

    def test_one_candidate_carrying_both_ids_is_returned(self) -> None:
        client = self.client_for([CHAT_ID], {CHAT_ID: history()})

        found = self.find(client)

        self.assertEqual(found.chat_id, CHAT_ID)
        self.assertEqual(found.candidates, 1)
        self.assertIsNone(found.problem)
        stored = cast(owuiturn.StoredTurn, found.stored)
        self.assertIsNone(stored.problem)
        self.assertEqual(stored.assistant["id"] if stored.assistant else None, ASSISTANT_ID)
        self.assertEqual(stored.user["id"] if stored.user else None, USER_ID)

    def test_every_candidate_is_read_and_foreign_ids_do_not_match(self) -> None:
        foreign_id = "fixture-foreign-chat"
        client = self.client_for(
            [CHAT_ID, foreign_id],
            {
                CHAT_ID: history(),
                foreign_id: history(
                    user_id="fixture-foreign-user",
                    assistant_id="fixture-foreign-assistant",
                ),
            },
        )

        found = self.find(client)

        self.assertEqual(found.chat_id, CHAT_ID)
        self.assertEqual(found.candidates, 2)
        self.assertEqual(
            [path for _method, path, _body in client.requests],
            [
                owuiturn._CHAT_LIST_PATH,
                owuifeedbackshapes.chat_path(CHAT_ID),
                owuifeedbackshapes.chat_path(foreign_id),
            ],
        )

    def test_not_found_candidate_is_skipped(self) -> None:
        for status, body in ((401, None), (404, {"detail": "other wording"})):
            with self.subTest(status=status):
                client = self.client_for(
                    [CHAT_ID], {CHAT_ID: Response(status, body)}
                )

                found = self.find(client)

                self.assertIsNone(found.chat_id)
                self.assertIsNone(found.stored)
                self.assertEqual(found.candidates, 1)
                self.assert_refusal(found, "1 new chats", "1 of them gone")

    def test_a_candidate_gone_since_the_listing_leaves_the_match_standing(self) -> None:
        # The overlap this ticket exists for: another session deleted the chat
        # it made between our listing and our read, and ours is still found.
        vanished_id = "fixture-foreign-chat"
        client = self.client_for(
            [CHAT_ID, vanished_id],
            {CHAT_ID: history(), vanished_id: Response(401, {"detail": "Not found"})},
        )

        found = self.find(client)

        self.assertEqual(found.chat_id, CHAT_ID)
        self.assertEqual(found.candidates, 2)
        self.assertIsNone(found.problem)

    def test_no_match_refusals_name_counts_fix_and_keep_credentials_out(self) -> None:
        foreign_id = "fixture-foreign-chat"
        cases: tuple[
            tuple[list[str], Mapping[str, object], tuple[str, str]], ...
        ] = (
            ([], {}, ("0 new chats", "0 of them gone")),
            (
                [foreign_id],
                {
                    foreign_id: history(
                        user_id="fixture-foreign-user",
                        assistant_id="fixture-foreign-assistant",
                    )
                },
                ("1 new chats", "0 of them gone"),
            ),
        )
        for listed, records, fragments in cases:
            with self.subTest(listed=listed):
                found = self.find(self.client_for(listed, records))
                self.assert_refusal(found, *fragments)

    def test_two_matching_candidates_are_refused(self) -> None:
        second_id = "fixture-chat-second"
        client = self.client_for(
            [CHAT_ID, second_id],
            {CHAT_ID: history(), second_id: history()},
        )

        found = self.find(client)

        self.assertIsNone(found.chat_id)
        self.assertIsNone(found.stored)
        self.assertEqual(found.candidates, 2)
        self.assert_refusal(found, "2 of 2 new chats")

    def test_non_not_found_candidate_error_is_raised(self) -> None:
        client = self.client_for([CHAT_ID], {CHAT_ID: Response(500, None)})

        with self.assertRaises(OwuiError) as raised:
            self.find(client)

        self.assertIn("HTTP 500", raised.exception.problem)
        self.assertTrue(raised.exception.fix)
        self.assertNotIn(PASSWORD, str(raised.exception))
        self.assertNotIn(PASSWORD, repr(raised.exception))

    def test_two_id_pairs_each_find_their_chat_in_the_same_listing(self) -> None:
        first_chat = "fixture-chat-first"
        second_chat = "fixture-chat-second"
        first_user = "fixture-user-first"
        first_assistant = "fixture-assistant-first"
        second_user = "fixture-user-second"
        second_assistant = "fixture-assistant-second"
        client = self.client_for(
            [first_chat, second_chat],
            {
                first_chat: history(
                    user_id=first_user, assistant_id=first_assistant
                ),
                second_chat: history(
                    user_id=second_user, assistant_id=second_assistant
                ),
            },
        )

        first = self.find(client, user_id=first_user, assistant_id=first_assistant)
        second = self.find(
            client, user_id=second_user, assistant_id=second_assistant
        )

        self.assertEqual(first.chat_id, first_chat)
        self.assertEqual(first.candidates, 2)
        self.assertEqual(second.chat_id, second_chat)
        self.assertEqual(second.candidates, 2)

    def test_a_record_without_the_assistant_id_is_not_the_turns_chat(self) -> None:
        found = self.find(
            self.client_for(
                [CHAT_ID], {CHAT_ID: history(assistant_id="fixture-other-assistant")}
            )
        )

        self.assertIsNone(found.chat_id)
        self.assertIsNone(found.stored)
        self.assert_refusal(found, "1 new chats", "0 of them gone")

    def test_placeholder_shapes_are_returned_through_stored_turn(self) -> None:
        # The placeholder is written when the chat is created, so an errored or
        # unfinished turn still identifies its chat — its StoredTurn says so.
        cases = (
            ("errored", history(assistant={"error": "fixture error"}), "carries an error"),
            ("unfinished", history(assistant={"done": False}), "is unfinished"),
            ("finished", history(), None),
        )
        for name, response, fragment in cases:
            with self.subTest(shape=name):
                found = self.find(self.client_for([CHAT_ID], {CHAT_ID: response}))

                self.assertEqual(found.chat_id, CHAT_ID)
                self.assertIsNone(found.problem)
                stored = cast(owuiturn.StoredTurn, found.stored)
                if fragment is None:
                    self.assertIsNone(stored.problem)
                else:
                    problem = cast(Problem, stored.problem)
                    self.assertIn(fragment, problem.problem)
                    self.assertTrue(problem.fix)
                    self.assertNotIn(PASSWORD, problem.problem)
                    self.assertNotIn(PASSWORD, repr(problem))

    def test_a_turn_chat_without_a_problem_still_answers_a_refusal(self) -> None:
        refusal = owuiturn.TurnChat(None, None, 0, None).refusal()

        self.assertTrue(refusal.problem)
        self.assertTrue(refusal.fix)


class StoredTurnTests(unittest.TestCase):
    def client_for(self, response: object) -> FakeClient:
        return FakeClient({("GET", f"{owuifeedbackshapes.CHAT_ROUTE}{CHAT_ID}"): response})

    def test_read_turn_chat_reads_only_the_named_chat_and_applies_the_stored_rules(self) -> None:
        for response, problem in (
            (history(), None),
            (history(assistant={"error": "fixture error"}), "carries an error"),
            (history(assistant={"done": False}), "is unfinished"),
            (history(assistant_id="fictitious-other-assistant"), "is missing"),
            (history(user_id="fictitious-other-user"), None),
        ):
            with self.subTest(problem=problem):
                client = self.client_for(response)
                found = owuiturn.read_turn_chat(client, CHAT_ID, user_id=USER_ID, assistant_id=ASSISTANT_ID)
                self.assertEqual(client.requests, [("GET", owuifeedbackshapes.chat_path(CHAT_ID), None)])
                self.assertEqual((found.chat_id, found.candidates, found.problem), (CHAT_ID, 1, None))
                assert found.stored is not None
                messages = cast(dict[str, Any], response.body)["chat"]["history"]["messages"]
                self.assertEqual(found.stored.user, messages.get(USER_ID))
                self.assertEqual(found.stored.assistant, messages.get(ASSISTANT_ID))
                if problem is None:
                    self.assertIsNone(found.stored.problem)
                else:
                    assert found.stored.problem is not None
                    self.assertIn(problem, found.stored.problem.problem)
                    self.assertTrue(found.stored.problem.fix)
                self.assertNotIn("fixture prompt", repr(found))
                self.assertNotIn("fixture answer", repr(found))
                self.assertNotIn("fixture error", repr(found))

    def test_read_turn_chat_refuses_a_gone_chat_or_neither_minted_id(self) -> None:
        for response, problem in (
            (Response(401, "Fictitious private response."), "was not found"),
            (Response(404, "Fictitious private response."), "was not found"),
            (history(user_id="fictitious-other-user", assistant_id="fictitious-other-assistant"), "does not hold"),
        ):
            with self.subTest(problem=problem):
                client = self.client_for(response)
                found = owuiturn.read_turn_chat(client, CHAT_ID, user_id=USER_ID, assistant_id=ASSISTANT_ID)
                self.assertEqual((found.chat_id, found.stored, found.candidates), (None, None, 1))
                self.assertIn(problem, found.refusal().problem)
                self.assertEqual(found.refusal().fix, owuiturn._FIND_FIX)
                self.assertNotIn("Fictitious private response.", repr(found))
                self.assertEqual(client.requests, [("GET", owuifeedbackshapes.chat_path(CHAT_ID), None)])

    def test_read_turn_chat_raises_on_a_malformed_record_or_other_http_error(self) -> None:
        for response, fragment in ((Response(200, {}), "invalid response"), (Response(500, None), "HTTP 500")):
            with self.subTest(fragment=fragment):
                with self.assertRaises(OwuiError) as raised:
                    owuiturn.read_turn_chat(self.client_for(response), CHAT_ID, user_id=USER_ID, assistant_id=ASSISTANT_ID)
                self.assertIn(fragment, raised.exception.problem)
                self.assertTrue(raised.exception.fix)

    def test_chat_history_walks_parents_to_the_named_assistant_in_root_order(self) -> None:
        messages: dict[str, dict[str, str | None]] = {
            ASSISTANT_ID: {"role": "assistant", "content": "Fictitious second answer.", "parentId": USER_ID},
            "foreign": {"role": "assistant", "content": "Fictitious other branch.", "parentId": "first-user"},
            "first-user": {"role": "user", "content": "Fictitious first question.", "parentId": None},
            USER_ID: {"role": "user", "content": "Fictitious second question.", "parentId": "first-assistant"},
            "first-assistant": {"role": "assistant", "content": "Fictitious first answer.", "parentId": "first-user"},
        }
        client = self.client_for(Response(200, {"chat": {"history": {"currentId": "foreign", "messages": messages}}}))
        actual = owuiturn.chat_history(client, CHAT_ID, ASSISTANT_ID)
        self.assertEqual(actual, [{"role": messages[key]["role"], "content": messages[key]["content"]}
                                  for key in ("first-user", "first-assistant", USER_ID, ASSISTANT_ID)])
        self.assertEqual(client.requests, [("GET", owuifeedbackshapes.chat_path(CHAT_ID), None)])

    def test_chat_history_refuses_missing_links_cycles_bad_roles_and_bad_content(self) -> None:
        sentinel = "Fictitious private history content."
        user = {"role": "user", "content": sentinel, "parentId": None}
        assistant = {"role": "assistant", "content": sentinel, "parentId": USER_ID}
        for messages, target in (
            ({USER_ID: user}, ASSISTANT_ID),
            ({ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user | {"parentId": ASSISTANT_ID}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user | {"role": "system"}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user | {"content": [sentinel]}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: {"role": "user", "content": sentinel}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user | {"parentId": 42}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user | {"parentId": ""}, ASSISTANT_ID: assistant}, ASSISTANT_ID),
            ({USER_ID: user, ASSISTANT_ID: assistant}, USER_ID),
        ):
            client = self.client_for(Response(200, {"chat": {"history": {"messages": messages}}}))
            with self.assertRaises(OwuiError) as raised:
                owuiturn.chat_history(client, CHAT_ID, target)
            self.assertEqual(
                raised.exception.problem,
                f"Open WebUI returned an invalid response for {owuifeedbackshapes.chat_path(CHAT_ID)}.",
            )
            self.assertTrue(raised.exception.fix)
            self.assertNotIn(sentinel, repr(raised.exception))

    def test_stored_current_uses_current_and_parent_ids(self) -> None:
        stored = owuiturn.stored_current(self.client_for(history()), CHAT_ID)

        self.assertIsNone(stored.problem)
        self.assertEqual(stored.assistant["id"] if stored.assistant else None, ASSISTANT_ID)
        self.assertEqual(stored.user["id"] if stored.user else None, USER_ID)

    def test_stored_current_applies_finished_and_error_rules(self) -> None:
        for response, fragment in (
            (history(assistant={"error": "fixture error"}), "carries an error"),
            (history(assistant={"done": False}), "is unfinished"),
        ):
            with self.subTest(fragment=fragment):
                stored = owuiturn.stored_current(self.client_for(response), CHAT_ID)
                self.assertIsNotNone(stored.problem)
                assert stored.problem is not None
                self.assertIn(fragment, stored.problem.problem)
                self.assertTrue(stored.problem.fix)

    def test_stored_current_refuses_missing_current_or_parent_ids(self) -> None:
        for response in (
            history(current_id=""),
            Response(
                200,
                {
                    "chat": {
                        "history": {
                            "currentId": ASSISTANT_ID,
                            "messages": {
                                ASSISTANT_ID: {"parentId": "", "done": True}
                            },
                        }
                    }
                },
            ),
        ):
            with self.subTest(response=response):
                with self.assertRaises(OwuiError) as raised:
                    owuiturn.stored_current(self.client_for(response), CHAT_ID)
                self.assertTrue(raised.exception.fix)
                self.assertNotIn(PASSWORD, repr(raised.exception))


class DeletionTests(unittest.TestCase):
    def test_delete_chat_returns_none_only_for_confirmed_boolean_true(self) -> None:
        client = FakeClient({("DELETE", f"{owuifeedbackshapes.CHAT_ROUTE}{CHAT_ID}"): Response(200, True)})

        self.assertIsNone(owuiturn.delete_chat(client, CHAT_ID))

    def test_delete_chat_reports_false_http_and_transport_failures_with_fixes(self) -> None:
        cases = (
            (Response(200, False), "confirm chat deletion"),
            (Response(500, None), "HTTP 500"),
            (OwuiError("fixture frontend transport failed"), "fixture frontend transport failed"),
        )
        for response, fragment in cases:
            with self.subTest(fragment=fragment):
                client = FakeClient({("DELETE", f"{owuifeedbackshapes.CHAT_ROUTE}{CHAT_ID}"): response})
                problem = owuiturn.delete_chat(client, CHAT_ID)
                self.assertIsInstance(problem, Problem)
                assert problem is not None
                self.assertIn(fragment, problem.problem)
                self.assertTrue(problem.fix)
                self.assertNotIn(PASSWORD, problem.problem)
                self.assertNotIn(PASSWORD, repr(problem))
