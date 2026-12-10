"""Contracts for the service's model and text admission and upstream addressing."""

import ast
import json
import sys
import unittest
from pathlib import Path

from gideon.api.model import (
    MODEL_NOT_FOUND_ERROR,
    MODEL_NOT_FOUND_STATUS,
    MODEL_OWNER,
    TEXT_ONLY_ERROR,
    TEXT_ONLY_STATUS,
    address_completion_body,
    admits_model,
    admits_text,
    model_listing,
)

MODEL_ID = "fixture-general"
ENGINE_MODEL = "fixture-engine"


class Admission(unittest.TestCase):
    """A caller must name the one service model before any other work."""

    def test_only_the_accepted_string_in_an_object_is_admitted(self) -> None:
        self.assertTrue(admits_model(json.dumps({"model": MODEL_ID}).encode(), MODEL_ID))
        for body in (
            json.dumps({"model": "another-model"}).encode(),
            json.dumps({"model": ENGINE_MODEL}).encode(),
            b"{}", b'{"model":null}', b'{"model":7}',
            b'["fixture-general"]', b"not JSON",
            b"[" * 1000 + b"0" + b"]" * 1000,
        ):
            with self.subTest(body=body[:40]):
                self.assertFalse(admits_model(body, MODEL_ID))

    def test_refusal_is_fixed_and_names_no_caller_value(self) -> None:
        self.assertEqual(MODEL_NOT_FOUND_STATUS, 404)
        self.assertEqual(MODEL_NOT_FOUND_ERROR["error"]["code"], "model_not_found")
        self.assertEqual(MODEL_NOT_FOUND_ERROR["error"]["type"], "invalid_request_error")
        self.assertEqual(MODEL_NOT_FOUND_ERROR["error"]["param"], "model")
        self.assertNotIn("caller-secret", json.dumps(MODEL_NOT_FOUND_ERROR))


class TextAdmission(unittest.TestCase):
    """General admits text and exact text parts in every message."""

    def test_text_and_missing_message_lists_are_admitted(self) -> None:
        cases = {
            "string content": {"messages": [{"content": "Fictitious prompt."}]},
            "null content": {"messages": [{"content": None}]},
            "absent content": {"messages": [{"role": "assistant"}]},
            "empty content list": {"messages": [{"content": []}]},
            "text parts": {"messages": [{"content": [
                {"type": "text", "text": "Fictitious first part."},
                {"type": "text", "text": "Fictitious second part."},
            ]}]},
            "several messages": {"messages": [
                {"role": "system", "content": "Fictitious instruction."},
                {"role": "user", "content": [{"type": "text", "text": "Fictitious prompt."}]},
                {"role": "assistant", "content": None},
            ]},
            "absent messages": {"model": MODEL_ID},
            "messages is not a list": {"messages": False},
            "body is not an object": ["Fictitious prompt."],
            "string reasoning and null reasoning content": {"messages": [
                {"reasoning": "Fictitious reasoning.", "reasoning_content": None},
            ]},
            "null reasoning and string reasoning content": {"messages": [
                {"reasoning": None, "reasoning_content": "Fictitious reasoning."},
            ]},
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                self.assertTrue(admits_text(json.dumps(body).encode()))

    def test_non_text_is_refused_in_any_message(self) -> None:
        text_part = {"type": "text", "text": "Fictitious caption."}
        plain_message = {"content": "Fictitious prompt."}
        parts = {
            "image part": {"type": "image_url", "image_url": {"url": "http://media.invalid/a.png"}},
            "video part": {"type": "video_url", "video_url": {"url": "http://media.invalid/a.mp4"}},
            "audio URL part": {"type": "audio_url", "audio_url": {"url": "http://media.invalid/a.wav"}},
            "input audio part": {"type": "input_audio", "input_audio": {"data": "", "format": "wav"}},
            "unknown part type": {"type": "fictitious_media", "fictitious_media": {}},
            "text-shaped part of another type": {**text_part, "type": "image_url"},
            "missing type": {"text": text_part["text"]},
            "non-string type": {**text_part, "type": 7},
            "non-string text": {**text_part, "text": 7},
            "text with uuid": {**text_part, "uuid": "fictitious-id"},
            "text with image URL key": {**text_part, "image_url": None},
            "text with arbitrary key": {**text_part, "fictitious_extra": None},
            "string part": "Fictitious bare part.",
            "numeric part": 7,
            "list part": [text_part],
        }
        messages = {
            **{name: {"content": [part]} for name, part in parts.items()},
            "object content": {"content": text_part},
            "numeric content": {"content": 7},
            "boolean content": {"content": True},
            "non-object message": "Fictitious bare message.",
            "object reasoning": {**plain_message, "reasoning": text_part},
            "list reasoning": {**plain_message, "reasoning": [text_part]},
            "object reasoning content": {**plain_message, "reasoning_content": text_part},
            "list reasoning content": {**plain_message, "reasoning_content": [text_part]},
        }
        for name, message in messages.items():
            for preceding in ([], [plain_message]):
                with self.subTest(case=name, message_index=len(preceding)):
                    body = json.dumps({"messages": [*preceding, message]}).encode()
                    self.assertFalse(admits_text(body))

    def test_refusal_is_fixed_and_names_no_caller_value(self) -> None:
        error = TEXT_ONLY_ERROR["error"]
        self.assertEqual(TEXT_ONLY_STATUS, 400)
        self.assertEqual(set(error), {"message", "type", "param", "code"})
        self.assertEqual(error["type"], "invalid_request_error")
        self.assertEqual(error["param"], "messages")
        self.assertEqual(error["code"], "unsupported_content")
        self.assertIsInstance(error["message"], str)
        self.assertNotIn("fictitious-caller-value", json.dumps(TEXT_ONLY_ERROR))


class Addressing(unittest.TestCase):
    """Only the upstream model changes after admission and instruction."""

    def test_key_order_and_compact_form(self) -> None:
        body = b'{ "temperature": 0.4, "model": "fixture-general", "messages": [] }'
        self.assertEqual(
            address_completion_body(body, ENGINE_MODEL),
            b'{"temperature":0.4,"model":"fixture-engine","messages":[]}',
        )

    def test_unreadable_body_stands(self) -> None:
        self.assertEqual(address_completion_body(b"not JSON", ENGINE_MODEL), b"not JSON")


class Listing(unittest.TestCase):
    """The service publishes one entry only when the engine lists its name."""

    def test_engine_entry_is_reduced_to_the_service_entry(self) -> None:
        body = json.dumps({"object": "list", "data": [
            {"id": "other", "created": 12},
            {"id": ENGINE_MODEL, "created": 42, "owned_by": "engine-secret", "extra": "secret"},
        ]}).encode()
        self.assertEqual(json.loads(model_listing(body, ENGINE_MODEL, MODEL_ID) or b""), {
            "object": "list", "data": [{
                "id": MODEL_ID, "object": "model", "created": 42, "owned_by": MODEL_OWNER,
            }],
        })
        self.assertNotIn(ENGINE_MODEL.encode(), model_listing(body, ENGINE_MODEL, MODEL_ID) or b"")

    def test_missing_created_uses_zero(self) -> None:
        for created in (None, "42", True):
            with self.subTest(created=created):
                body = json.dumps({"data": [{"id": ENGINE_MODEL, "created": created}]}).encode()
                listing = model_listing(body, ENGINE_MODEL, MODEL_ID)
                self.assertIsNotNone(listing)
                self.assertEqual(json.loads(listing or b"")["data"][0]["created"], 0)

    def test_unreadable_or_missing_engine_is_unavailable(self) -> None:
        for body in (b"not JSON", b"[]", b"{}", b'{"data":{}}', b'{"data":[]}',
                     b'{"data":[{"id":"other"}]}',
                     b"[" * 1000 + b"0" + b"]" * 1000):
            with self.subTest(body=body[:40]):
                self.assertIsNone(model_listing(body, ENGINE_MODEL, MODEL_ID))


class ImportBoundary(unittest.TestCase):
    """The pure model rule uses the standard library and its error builder."""

    def test_imports_are_standard_library(self) -> None:
        source = Path(__file__).resolve().parents[1] / "gideon/api/model.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.level == 1
                and node.module == "errors"
                and len(node.names) == 1
                and node.names[0].name == "error_body"
                and node.names[0].asname is None
            ):
                continue
            names = (
                [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                self.assertTrue(
                    (not isinstance(node, ast.ImportFrom) or node.level == 0)
                    and name.split(".")[0] in sys.stdlib_module_names,
                    f"model.py imports disallowed module {name}; the rule stays a pure parse plus the service error builder",
                )
