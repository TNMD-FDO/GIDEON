"""Title task recognition, fixed answers and the shared completion format."""

import ast
import json
import sys
import unittest
from pathlib import Path

from gideon.api import searchquery, titlecall
from gideon.host import querytemplate


def _body(content: object, **fields: object) -> bytes:
    return json.dumps({"messages": [{"role": "user", "content": content}], **fields}).encode()


class TitleCall(unittest.TestCase):
    def test_string_and_stream_flag(self) -> None:
        text = titlecall.TITLE_TELL + "\nFictitious Ferry"
        self.assertTrue(titlecall.is_title_call(_body(text)))
        for stream in (True, False, None, 1, "true"):
            with self.subTest(stream=stream):
                self.assertEqual(titlecall.is_title_call(_body(text, stream=stream)), stream is not True)

    def test_only_first_text_part_of_first_user_message_counts(self) -> None:
        parts = [{"type": "image_url"}, {"type": "text", "text": titlecall.TITLE_TELL}]
        messages = [{"role": "system", "content": "Instructions"}, {"role": "user", "content": parts}]
        self.assertTrue(titlecall.is_title_call(json.dumps({"messages": messages}).encode()))
        parts.insert(1, {"type": "text", "text": "Read this first"})
        self.assertFalse(titlecall.is_title_call(json.dumps({"messages": messages}).encode()))
        messages.append({"role": "user", "content": titlecall.TITLE_TELL})
        self.assertFalse(titlecall.is_title_call(json.dumps({"messages": messages}).encode()))

    def test_other_tasks_and_quoted_opening(self) -> None:
        for text in (
            querytemplate.OPENING,
            "Copy " + titlecall.TITLE_TELL,
            "### Task:\nGenerate 1-3 broad tags categorizing",
            "### Task:\nGenerate a detailed prompt for am image generation task",
            "### Task:\nSuggest 3-5 relevant follow-up questions",
            "### Task:\nAnalyze the chat history to determine the necessity of generating search queries",
            "### Task:\nYou are an autocompletion system",
            "Your task is to reflect the speaker's likely facial expression",
            "You have been provided with a set of responses from various models",
        ):
            with self.subTest(text=text):
                self.assertFalse(titlecall.is_title_call(_body(text)))

    def test_unreadable_or_missing_text(self) -> None:
        for body in (
            b"bad JSON", b"\xff", b"[" * 5000, b"[]", b"{}", b'{"messages":null}',
            _body(None), _body([{"type": "text", "text": 1}]),
        ):
            with self.subTest(body=body[:60]):
                self.assertFalse(titlecall.is_title_call(body))


class AnswerBody(unittest.TestCase):
    def test_empty_title_is_the_only_choice(self) -> None:
        self.assertEqual(titlecall.EMPTY_TITLE_TEXT, "{}")
        self.assertEqual(json.loads(titlecall.answer_body("fixture-model", 123)), {
            "id": "chatcmpl-gideon-title",
            "object": "chat.completion",
            "created": 123,
            "model": "fixture-model",
            "choices": [{
                "message": {"role": "assistant", "content": titlecall.EMPTY_TITLE_TEXT},
                "index": 0,
                "finish_reason": "stop",
            }],
        })

    def test_query_answer_bytes_with_and_without_engine_metadata(self) -> None:
        judged = b'{"id":"fixture","choices":[{"index":1,"message":{"content":"old"}}],"created":12}'
        self.assertEqual(
            searchquery.answer_body(["Ferry"], judged, "fixture-model", 123),
            b'{"id":"fixture","choices":[{"index":0,"message":{"content":"{\\"queries\\":[\\"Ferry\\"]}",'
            b'"role":"assistant"},"finish_reason":"stop"}],"created":12}',
        )
        self.assertEqual(
            searchquery.answer_body([], None, "fixture-model", 123),
            b'{"id":"chatcmpl-gideon-queries","object":"chat.completion","created":123,"model":"fixture-model",'
            b'"choices":[{"message":{"role":"assistant","content":"{\\"queries\\":[]}"},"index":0,'
            b'"finish_reason":"stop"}]}',
        )


class Hygiene(unittest.TestCase):
    def test_imports_only_standard_library_and_searchquery(self) -> None:
        path = Path(titlecall.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    self.assertTrue(
                        item.name.split(".")[0] in sys.stdlib_module_names or item.name == "gideon.api.searchquery"
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                assert node.module is not None
                self.assertTrue(
                    node.module.split(".")[0] in sys.stdlib_module_names
                    or node.module == "gideon.api.searchquery"
                    or (node.module == "gideon.api" and [item.name for item in node.names] == ["searchquery"]),
                    node.module,
                )
