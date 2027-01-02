"""Request size boundaries and the engine's context window protocol."""

import ast
import dataclasses
import json
import sys
import unittest
from pathlib import Path

from gideon.api import contextwindow
from gideon.api.model import address_completion_body
from gideon.host.models import load_models_lock

ROOT = Path(__file__).resolve().parents[1]


def _body(*roles: str) -> bytes:
    messages = [{"role": role, "content": f"private {i}"} for i, role in enumerate(roles)]
    return json.dumps({"model": "fixture", "messages": messages, "stream": True}).encode()


class HistoryCuts(unittest.TestCase):
    def test_note_bytes(self) -> None:
        self.assertEqual(contextwindow.LEFT_OUT_SENTENCE, (
            "This chat is too long for GIDEON to read whole. Its earliest messages were left out of this answer."
        ))
        self.assertEqual(contextwindow.NOTE_OPEN, "> [!NOTE]")
        self.assertEqual(contextwindow.left_out_note(), "> [!NOTE]\n> " + contextwindow.LEFT_OUT_SENTENCE)
        self.assertEqual(contextwindow.NEARING_SENTENCE, (
            "This chat is nearing the length GIDEON can read whole. Its earliest messages will soon be "
            "left out of its answers, so restate what still matters or start a new chat."
        ))
        self.assertEqual(contextwindow.nearing_note(), "> [!NOTE]\n> " + contextwindow.NEARING_SENTENCE)

    def test_droppable_protects_only_the_leading_system_and_last_message(self) -> None:
        for roles, expected in (
            ((), []), (("user",), []), (("system", "user"), []),
            (("user", "assistant", "user"), [0, 1]),
            (("system", "user", "system", "user"), [1, 2]),
            (("system", "assistant"), []),
        ):
            self.assertEqual(contextwindow.droppable(_body(*roles)), expected)

    def test_a_reply_to_continue_keeps_the_question_it_continues(self) -> None:
        for roles, expected in (
            (("system", "user", "assistant"), []),
            (("system", "user", "assistant", "user", "assistant"), [1, 2]),
            (("user", "assistant", "user", "tool", "assistant"), [0, 1]),
        ):
            self.assertEqual(contextwindow.droppable(_body(*roles)), expected)
        body = _body("system", "user", "assistant")
        for cut in (contextwindow.first_cut(body, 20, 10), contextwindow.next_cut(body),
                    contextwindow.halved(body), contextwindow.drop_all(body)):
            self.assertFalse(cut.history_left)
            self.assertEqual(cut.body, body)

    def test_has_messages_reads_only_a_chat_body(self) -> None:
        self.assertTrue(contextwindow.has_messages(_body()))
        for body in (b"bad", b"[]", b"{}", b'{"messages":null}', b'{"messages":{}}'):
            self.assertFalse(contextwindow.has_messages(body))

    def test_no_history_preserves_input_bytes(self) -> None:
        for body in (b'bad', b'[]', b'{}', b'{"messages":null}', b'{"messages":{}}',
                     _body(), _body("user"), _body("system", "assistant")):
            self.assertEqual(contextwindow.droppable(body), [])
            for cut in (contextwindow.first_cut(body, 20, 10), contextwindow.next_cut(body),
                        contextwindow.halved(body), contextwindow.drop_all(body)):
                self.assertFalse(cut.history_left)
                self.assertEqual(cut.body, body)

    def assert_kept(self, body: bytes, cut: contextwindow.Cut, indexes: list[int]) -> None:
        expected = json.loads(body)
        expected["messages"] = [expected["messages"][index] for index in indexes]
        self.assertEqual(cut.body, json.dumps(expected, separators=(",", ":")).encode())
        self.assertTrue(cut.history_left)

    def test_first_cut_fits_exactly_at_the_byte_share_boundary(self) -> None:
        body = _body("system", "user", "user", "user")
        sizes = [len(json.dumps(m, separators=(",", ":")).encode()) for m in json.loads(body)["messages"]]
        count = sum(sizes) * 3
        limit = count - sizes[1] * 3
        self.assert_kept(body, contextwindow.first_cut(body, count, limit), [0, 2, 3])
        self.assert_kept(body, contextwindow.first_cut(body, count, limit - 1), [0, 3])
        self.assertFalse(contextwindow.first_cut(body, count, count).history_left)

    def test_next_cut_removes_one_exchange_including_tool_and_assistant(self) -> None:
        body = _body("system", "user", "assistant", "tool", "assistant", "user", "assistant", "user")
        self.assert_kept(body, contextwindow.next_cut(body), [0, 5, 6, 7])
        self.assert_kept(body, contextwindow.drop_all(body), [0, 7])

    def test_half_uses_only_droppable_bytes_and_rounds_up_to_whole_messages(self) -> None:
        body = _body("user", "user", "user", "user")
        self.assert_kept(body, contextwindow.halved(body), [2, 3])
        parsed = json.loads(body)
        parsed["messages"][0]["content"] *= 30
        parsed["messages"][-1]["content"] *= 100
        uneven = json.dumps(parsed).encode()
        self.assert_kept(uneven, contextwindow.halved(uneven), [1, 2, 3])

    def test_cuts_clear_orphans_but_keep_the_final_message(self) -> None:
        body = _body("system", "user", "assistant", "tool", "user", "assistant")
        self.assert_kept(body, contextwindow.first_cut(body, 100, 99), [0, 4, 5])
        self.assert_kept(body, contextwindow.halved(body), [0, 4, 5])
        self.assert_kept(body, contextwindow.next_cut(body), [0, 4, 5])
        self.assertFalse(contextwindow.next_cut(contextwindow.next_cut(body).body).history_left)

    def test_cut_is_frozen_and_repr_exposes_only_flag_and_length(self) -> None:
        cut = contextwindow.next_cut(_body("user", "user"))
        self.assertEqual(repr(cut), f"Cut(history_left=True, bytes={len(cut.body)})")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cut.body = b"changed"  # type: ignore[misc]


class ContextWindow(unittest.TestCase):
    def test_refusal_and_log_sentences(self) -> None:
        self.assertEqual(contextwindow.KIND, "request_too_long")
        self.assertEqual(contextwindow.REFUSAL_STATUS, 413)
        self.assertEqual(contextwindow.REFUSAL_TEXT, "This message is too long. Shorten it, or send only the part you want answered.")
        self.assertEqual(contextwindow.REFUSAL_ERROR, {"error": {
            "message": contextwindow.REFUSAL_TEXT,
            "type": "invalid_request_error",
            "param": None,
            "code": contextwindow.KIND,
        }})
        self.assertEqual(contextwindow.REFUSED_LOG_TEXT, "Request refused because it exceeds the context window.")
        self.assertEqual(contextwindow.HISTORY_LEFT_LOG_TEXT, "Earlier messages were left out to fit the context window.")
        self.assertEqual(contextwindow.NEARING_LOG_TEXT, "The request passed the warning share of the context window.")

    def test_warn_threshold_rounds_down(self) -> None:
        self.assertEqual(contextwindow.warn_threshold(100), 75)
        self.assertEqual(contextwindow.warn_threshold(101), 75)

    def test_gate_includes_the_last_byte(self) -> None:
        floor = contextwindow.UNCOUNTED_FLOOR_BYTES
        self.assertTrue(contextwindow.fits_uncounted(b"x" * floor, None))
        self.assertFalse(contextwindow.fits_uncounted(b"x" * (floor + 1), None))
        window = 10_000 + contextwindow.REPLY_ROOM_TOKENS + contextwindow.COUNT_MARGIN_TOKENS
        body = b"x" * (contextwindow.warn_threshold(contextwindow.budget(window)) - contextwindow.BYTE_MARGIN)
        self.assertTrue(contextwindow.fits_uncounted(body, window))
        self.assertFalse(contextwindow.fits_uncounted(body + b"x", window))

    def test_fits_budget_requires_a_known_window_and_includes_the_last_byte(self) -> None:
        body = b"fixture"
        window = (len(body) + contextwindow.BYTE_MARGIN + contextwindow.REPLY_ROOM_TOKENS
                  + contextwindow.COUNT_MARGIN_TOKENS)
        self.assertFalse(contextwindow.fits_budget(body, None))
        self.assertTrue(contextwindow.fits_budget(body, window))
        self.assertFalse(contextwindow.fits_budget(body + b"x", window))

    def test_floor_fits_every_generator(self) -> None:
        loaded = load_models_lock(ROOT / "models.lock")
        assert loaded.lock is not None, loaded.errors
        windows = []
        for profile in loaded.lock.profiles:
            generator = profile.model("generator")
            if generator is not None:
                window = generator.serve.flags.get("max-model-len")
                assert type(window) is int, profile.name
                windows.append(window)
        self.assertTrue(windows)
        self.assertLessEqual(
            contextwindow.UNCOUNTED_FLOOR_BYTES + contextwindow.BYTE_MARGIN,
            contextwindow.warn_threshold(contextwindow.budget(min(windows))),
        )

    def test_count_addresses_the_completion_and_renames_message_reasoning(self) -> None:
        body = b'{"model":"fixture","stream":true,"messages":[{"content":"question"}]}'
        self.assertEqual(contextwindow.count_body(body, "served"), address_completion_body(body, "served"))
        request = json.loads(body)
        request["messages"].extend([
            {"role": "assistant", "reasoning_content": "thought", "content": "answer"},
            {"reasoning_content": None, "extra": True},
            {"reasoning": "existing"},
        ])
        counted = contextwindow.count_body(json.dumps(request).encode(), "served")
        self.assertEqual(json.loads(counted), {
            "model": "served", "stream": True, "messages": [
                {"content": "question"},
                {"role": "assistant", "reasoning": "thought", "content": "answer"},
                {"reasoning": None, "extra": True},
                {"reasoning": "existing"},
            ],
        })

    def test_window_refusal_requires_both_status_and_parameter(self) -> None:
        for param in ("input_tokens", "input_text"):
            content = json.dumps({"error": {"param": param}}).encode()
            self.assertTrue(contextwindow.is_window_refusal(400, content))
            self.assertFalse(contextwindow.is_window_refusal(413, content))
        for content in (
            b'{"error":{"param":"messages","message":"input_tokens"}}',
            b'{"error":{"param":["input_text"]}}', b'{"param":"input_tokens"}',
            b'{"error":null}', b'[]', b'bad json',
        ):
            self.assertFalse(contextwindow.is_window_refusal(400, content))

    def test_imports_are_standard_library_and_error_builder(self) -> None:
        source = ROOT / "gideon/api/contextwindow.py"
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1 and node.module == "errors":
                    continue
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], sys.stdlib_module_names)
