"""The query answer keeps only queries supported by the framed message and function words."""

import ast
import json
import sys
import unittest
from pathlib import Path

from gideon.api import searchquery, stamp
from gideon.host import querytemplate

SEARCHQUERY_PATH = Path(__file__).resolve().parent.parent / "gideon/api/searchquery.py"


def _body(content: object) -> bytes:
    return json.dumps({"messages": [{"role": "user", "content": content}]}).encode()


def _render(text: str) -> str:
    return querytemplate.TEMPLATE.replace(querytemplate.MESSAGE_VARIABLE, querytemplate.ROLE_PREFIX + text)


class FramedMessage(unittest.TestCase):
    def test_string_content_of_first_user_message(self) -> None:
        text = "Where is Fictitious Creek?"
        messages = [
            {"role": "system", "content": _render("Fictitious instruction")},
            {"role": "user", "content": _render(text)},
            {"role": "user", "content": _render("Another question")},
        ]
        self.assertEqual(searchquery.framed_message(json.dumps({"messages": messages}).encode()), text)

    def test_first_text_part(self) -> None:
        text = "When does Fictitious Ferry sail?"
        parts = [
            {"type": "image_url"},
            {"type": "text", "text": _render(text)},
            {"type": "text", "text": _render("Another part")},
        ]
        self.assertEqual(searchquery.framed_message(_body(parts)), text)

    def test_typed_markers_stay_in_the_message(self) -> None:
        text = f"Copy this:\n{querytemplate.FRAME_OPEN}\nexample\n{querytemplate.FRAME_CLOSE}\nDone."
        self.assertEqual(searchquery.framed_message(_body(_render(text))), text)

    def test_missing_markers_and_assistant_frame(self) -> None:
        rendered = _render("Fictitious text")
        for content in (
            rendered.replace(querytemplate.FRAME_OPEN, ""),
            rendered.replace(querytemplate.FRAME_CLOSE, ""),
            rendered.replace(querytemplate.ROLE_PREFIX, "ASSISTANT: "),
        ):
            with self.subTest(content=content):
                self.assertIsNone(searchquery.framed_message(_body(content)))

    def test_empty_message(self) -> None:
        self.assertEqual(searchquery.framed_message(_body(_render(""))), "")

    def test_unreadable_body_or_absent_user(self) -> None:
        for body in (
            b"invalid JSON",
            b"[]",
            b"{}",
            b'{"messages":[]}',
            json.dumps({"messages": [{"role": "assistant", "content": _render("Example")}]}).encode(),
        ):
            with self.subTest(body=body):
                self.assertIsNone(searchquery.framed_message(body))


class QueryCall(unittest.TestCase):
    def test_only_json_true_excludes_a_call_with_the_opening(self) -> None:
        body = _body(querytemplate.OPENING)
        self.assertTrue(searchquery.is_query_call(body))
        call = json.loads(body)
        for stream in (True, False, None, 1, "true"):
            with self.subTest(stream=stream):
                call["stream"] = stream
                self.assertEqual(searchquery.is_query_call(json.dumps(call).encode()), stream is not True)

    def test_first_user_text_must_start_with_the_opening(self) -> None:
        parts = [{"type": "image_url"}, {"type": "text", "text": _render("Invented example")}]
        self.assertTrue(searchquery.is_query_call(_body(parts)))
        messages = [
            {"role": "user", "content": "Copy " + querytemplate.OPENING},
            {"role": "user", "content": querytemplate.OPENING},
        ]
        for body in (b"bad JSON", b"[]", _body("Ordinary turn"), json.dumps({"messages": messages}).encode()):
            with self.subTest(body=body):
                self.assertFalse(searchquery.is_query_call(body))


class Words(unittest.TestCase):
    def test_case_accents_and_compatibility_forms(self) -> None:
        self.assertEqual(
            searchquery.words("Ｃafe\u0301 STRAẞE ﬂower Café"),
            ("café", "strasse", "flower", "café"),
        )

    def test_digits_stay_in_words_and_punctuation_separates_them(self) -> None:
        self.assertEqual(searchquery.words("It’s 'A7-B2'... 34_56!"), ("it", "s", "a7", "b2", "34", "56"))

    def test_function_words_are_single_folded_words_without_digits(self) -> None:
        for word in searchquery.FUNCTION_WORDS:
            with self.subTest(word=word):
                self.assertFalse(any(character.isdigit() for character in word))
                self.assertEqual(word, word.casefold())
                self.assertEqual(searchquery.words(word), (word,))


class KeptQueries(unittest.TestCase):
    def test_one_unstated_word_drops_the_whole_query(self) -> None:
        text = '{"queries":["FICTITIOUS ferry","Fictitious ferry Moonbrook","ferry?"]}'
        self.assertEqual(
            searchquery.kept_queries(text, "When does Fictitious Ferry sail?"),
            ["FICTITIOUS ferry", "ferry?"],
        )

    def test_function_words_alone_supply_a_query(self) -> None:
        self.assertEqual(searchquery.kept_queries('{"queries":["Who is it?"]}', "Fictitious Ferry"), ["Who is it?"])

    def test_wordless_and_non_string_items_leave_their_neighbours(self) -> None:
        text = '{"queries":["ferry","",123,"?!...","creek"]}'
        self.assertEqual(searchquery.kept_queries(text, "Ferry Creek"), ["ferry", "creek"])

    def test_a_query_holding_a_brace_is_dropped(self) -> None:
        # A raw brace would move the slice itself, so the braces arrive as escapes.
        text = '{"queries":["\\u007bferry\\u007d","ferry creek\\u007d","creek"]}'
        kept = searchquery.kept_queries(text, "Ferry {Creek}")
        self.assertEqual(kept, ["creek"])
        answer = json.loads(searchquery.answer_body(kept, None, "fixture-model", 0))
        content = answer["choices"][0]["message"]["content"]
        self.assertEqual(json.loads(content[content.rfind("{"):content.rfind("}") + 1]), {"queries": kept})

    def test_unreadable_or_absent_list(self) -> None:
        for text in ('{"queries":"ferry"}', "ferry", '{"queries":["ferry",]}', '{"queries":["ferry"]'):
            with self.subTest(text=text):
                self.assertEqual(searchquery.kept_queries(text, "ferry"), [])

    def test_only_the_last_object_supplies_queries(self) -> None:
        text = '{"queries":["creek"]} then {"queries":["ferry"]}'
        self.assertEqual(searchquery.kept_queries(text, "Ferry Creek"), ["ferry"])

    def test_citation_stamp_after_the_object_is_ignored(self) -> None:
        text = '{"queries":["ferry"]}\n' + stamp.CITATION_STAMP
        self.assertEqual(searchquery.kept_queries(text, "Ferry Creek"), ["ferry"])


class CompletionText(unittest.TestCase):
    def test_only_string_content_of_the_first_choice_supplies_text(self) -> None:
        second = {"message": {"content": "Another choice"}}
        for content in ("Fictitious text", None, 123, ["Fictitious part"]):
            with self.subTest(content=content):
                body = json.dumps({"choices": [{"message": {"content": content}}, second]}).encode()
                self.assertEqual(searchquery.completion_text(body), content if isinstance(content, str) else "")
        for body in (b"invalid", b"{}", b'{"choices":[]}', b'{"choices":[null]}', b'{"choices":[{}]}'):
            with self.subTest(body=body):
                self.assertEqual(searchquery.completion_text(body), "")


class AnswerBody(unittest.TestCase):
    def test_judged_body_keeps_metadata_and_only_the_checked_choice(self) -> None:
        message = {"role": "assistant", "content": "Old text", "name": "Fictitious"}
        first = {"index": 0, "finish_reason": "length", "message": message}
        engine = {
            "id": "invented-id", "model": "invented-model", "created": 123, "usage": {"total_tokens": 42},
            "choices": [first, {"index": 1, "message": {"content": "Another choice"}}],
        }
        body = searchquery.answer_body(["Ferry", "Creek"], json.dumps(engine).encode(), "fallback", 456)
        first["finish_reason"] = "stop"
        message["content"] = '{"queries":["Ferry","Creek"]}'
        self.assertEqual(json.loads(body), {**engine, "choices": [first]})

    def test_missing_or_unusable_completion_gets_the_service_answer(self) -> None:
        for judged in (None, b"unreadable", b"[]", b'{"choices":[]}', b'{"choices":[{"message":null}]}'):
            with self.subTest(judged=judged):
                body = searchquery.answer_body(["Ferry"], judged, "invented-model", 456)
                self.assertEqual(json.loads(body), {
                    "id": "chatcmpl-gideon-queries",
                    "object": "chat.completion",
                    "created": 456,
                    "model": "invented-model",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"queries":["Ferry"]}'},
                    }],
                })

    def test_empty_list_replaces_the_engine_text(self) -> None:
        judged = b'{"choices":[{"message":{"content":"Unchecked text"}}]}'
        body = json.loads(searchquery.answer_body([], judged, "invented-model", 456))
        self.assertEqual(body["choices"][0]["message"]["content"], '{"queries":[]}')


class Hygiene(unittest.TestCase):
    def test_module_imports_only_standard_library_and_querytemplate(self) -> None:
        tree = ast.parse(SEARCHQUERY_PATH.read_text(encoding="utf-8"), filename=str(SEARCHQUERY_PATH))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertTrue(
                        alias.name.split(".")[0] in sys.stdlib_module_names
                        or alias.name == "gideon.host.querytemplate"
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                assert node.module is not None
                self.assertTrue(
                    node.module.split(".")[0] in sys.stdlib_module_names
                    or node.module == "gideon.host.querytemplate"
                    or (node.module == "gideon.host" and [item.name for item in node.names] == ["querytemplate"]),
                    f"searchquery.py imports an unsupported module: {node.module}",
                )
